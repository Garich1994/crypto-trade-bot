"""Самопроверка: прогон analyze на BTCUSDT и ETHUSDT (таймфрейм 1h).

Проверяет, что все индикаторы посчитались и сообщение сформировалось.
Зелёные галочки = всё ок. Запуск:  python selftest.py
"""
from __future__ import annotations

import asyncio
import math
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone

# На Windows консоль по умолчанию cp1252 и не печатает кириллицу — переключаем в UTF-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

# Изоляция самопроверки (до импорта модулей проекта): без .env (боевые секреты не
# читаются), своя временная БД, тестовый владелец и тестовые лимиты Safety Engine.
# Всё — только в окружении этого процесса; боевая база и .env не затрагиваются.
_SELFTEST_TMP = tempfile.mkdtemp(prefix="cp_selftest_")
os.environ["CRYPTOPILOT_NO_DOTENV"] = "1"
os.environ["CRYPTOPILOT_DB_PATH"] = os.path.join(_SELFTEST_TMP, "core.db")
SELFTEST_OWNER = 900001
os.environ["OWNER_TELEGRAM_IDS"] = str(SELFTEST_OWNER)
os.environ.pop("ADMIN_TELEGRAM_IDS", None)
os.environ.update({
    "SAFETY_MAX_DAILY_LOSS_USDT": "300",
    "SAFETY_MAX_POSITION_USDT": "5000",
    "SAFETY_MAX_OPEN_POSITIONS": "5",
    "SAFETY_MAX_DATA_AGE_SEC": "120",
    "SAFETY_EXCHANGE_EQUITY_USDT": "10000",
})
os.environ.setdefault("BOT_TOKEN", "123456:SELFTEST-not-a-real-token")

from agents.alerts_agent import (
    add_alert,
    evaluate_condition,
    list_alerts,
    remove_alert,
    run_check,
)
from agents.alerts_agent import set_db_path as set_alerts_db
from agents.backtest_agent import BacktestError, backtest
import agents.autopush_agent.autopush as autopush
from agents.autopush_agent import evaluate_push
import agents.broker_agent.broker as broker
from agents.budget_agent import calc_position
from agents.chart_agent import CHART_LABELS, render_analysis, render_backtest
import agents.coordinator_agent.pipeline as coord_pipeline
from agents.coordinator_agent import (
    build_brief,
    due_subscriptions,
    get_autobrief,
    set_autobrief,
)
from agents.coordinator_agent import set_db_path as set_brief_db
from agents.data_agent import DataAgentError, get_klines, get_klines_history
from agents.entry_agent import EntryError, score_entry
from agents.exit_agent import ExitError, plan_exit
from agents.journal_agent import (
    add_trade,
    close_trade,
    open_trades,
    set_db_path,
    stats,
)
import miniapp.server as miniapp_server
from core import data_policy
import agents.best_setups as best_setups
from agents.market_index import compute as mi_compute
from agents.news_agent import get_crypto_news, get_news_for_symbol, news_status
import agents.news_agent.news as news_mod
from agents.scanner_agent import score_setup
from agents.paper_agent import (
    close_position,
    get_balance,
    open_position,
    portfolio,
    reset as paper_reset,
    run_limit_check,
    run_paper_check,
)
from agents.paper_agent import set_db_path as set_paper_db
from agents.risk_agent import check_risk
from agents.scanner_agent import scan
from agents.skeptic_agent import analyze_idea
from agents.ta_agent import analyze
from agents.whale_agent import LIQUIDATIONS_NOTE, analyze_whales
from bot.formatting import (
    DISCLAIMER,
    DISCLAIMER_BACKTEST,
    format_alert_fired,
    format_analysis,
    format_backtest,
    format_brief,
    format_entry,
    format_exit,
    format_journal,
    format_news,
    format_open_trades,
    format_paper_closed,
    format_paper_opened,
    format_paper_portfolio,
    format_push,
    format_risk,
    format_scan,
    format_size,
    format_skeptic,
    format_whales,
)

OK = "\033[92m[OK]\033[0m"
FAIL = "\033[91m[X]\033[0m"

# Числовые поля, которые обязаны посчитаться (конечное число).
REQUIRED_NUMBERS = ("price", "rsi", "atr", "atr_pct")
# Текстовые поля состояния, которые обязаны быть непустыми.
REQUIRED_TEXTS = ("trend", "rsi_state", "macd_state", "volatility_state", "volume_state")
# Вложенные блоки индикаторов.
REQUIRED_NESTED = {
    "ema": ("ema20", "ema50", "ema200"),
    "bollinger": ("upper", "middle", "lower"),
}
# Запрещённые слова в пользовательском тексте (нейтральность).
FORBIDDEN_WORDS = ("покупай", "продавай", "сигнал", "входи")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def _check_result(result: dict, errors: list[str]) -> None:
    tag = f"{result.get('symbol')}/{result.get('timeframe')}"

    for key in REQUIRED_NUMBERS:
        if not _is_number(result.get(key)):
            errors.append(f"{tag}: поле '{key}' не посчиталось ({result.get(key)!r})")

    for key in REQUIRED_TEXTS:
        if not str(result.get(key, "")).strip():
            errors.append(f"{tag}: поле '{key}' пустое")

    for block, subkeys in REQUIRED_NESTED.items():
        data = result.get(block, {})
        for sub in subkeys:
            if not _is_number(data.get(sub)):
                errors.append(f"{tag}: {block}.{sub} не посчиталось")

    # Уровни S/R могут быть None (не нашлись в окне) — это допустимо,
    # но ключи должны присутствовать.
    for key in ("support", "resistance", "funding_rate", "change_24h"):
        if key not in result:
            errors.append(f"{tag}: нет ключа '{key}'")


def _check_message(result: dict, errors: list[str]) -> str:
    tag = f"{result.get('symbol')}/{result.get('timeframe')}"
    message = format_analysis(result)

    if not message.strip():
        errors.append(f"{tag}: сообщение не сформировалось")
    if DISCLAIMER not in message:
        errors.append(f"{tag}: в сообщении нет дисклеймера")

    low = message.lower()
    for word in FORBIDDEN_WORDS:
        if word in low:
            errors.append(f"{tag}: в тексте запрещённое слово «{word}»")
    return message


async def _check_backtest(errors: list[str]) -> None:
    """Прогон бэктеста на BTCUSDT 1h с реалистичными уровнями из истории."""
    symbol, timeframe = "BTCUSDT", "1h"
    print(f"\n— Проверяю бэктест {symbol} ({timeframe}) …")

    # Уровни берём из самой истории, чтобы вход гарантированно касался цены.
    try:
        candles = await get_klines_history(symbol, timeframe, 5000)
    except DataAgentError as exc:
        errors.append(f"backtest {symbol}: история недоступна — {exc}")
        print(f"  {FAIL} не удалось получить историю: {exc}")
        return

    lows = [float(c[3]) for c in candles]
    highs = [float(c[2]) for c in candles]
    lo, hi = min(lows), max(highs)
    span = hi - lo
    entry = (lo + hi) / 2            # середина диапазона — её цена проходит
    stop = entry - span * 0.1
    take = entry + span * 0.1

    try:
        result = await backtest(symbol, timeframe, "long", entry, stop, take)
    except (BacktestError, DataAgentError) as exc:
        errors.append(f"backtest {symbol}: {exc}")
        print(f"  {FAIL} {exc}")
        return

    before = len(errors)
    if not (isinstance(result.get("trades"), int) and result["trades"] > 0):
        errors.append(f"backtest {symbol}: trades не > 0 ({result.get('trades')!r})")
    wr = result.get("win_rate")
    if not (_is_number(wr) and 0.0 <= wr <= 1.0):
        errors.append(f"backtest {symbol}: win_rate вне [0,1] ({wr!r})")
    if not _is_number(result.get("expectancy")):
        errors.append(f"backtest {symbol}: expectancy не число ({result.get('expectancy')!r})")

    message = format_backtest(result)
    if not message.strip():
        errors.append(f"backtest {symbol}: сообщение не сформировалось")
    if DISCLAIMER_BACKTEST not in message:
        errors.append(f"backtest {symbol}: нет дисклеймера")
    low = message.lower()
    for word in FORBIDDEN_WORDS:
        if word in low:
            errors.append(f"backtest {symbol}: запрещённое слово «{word}»")

    if len(errors) == before:
        print(f"  {OK} бэктест посчитан, сообщение сформировано")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_forbidden(message: str, tag: str, errors: list[str]) -> None:
    low = message.lower()
    for word in FORBIDDEN_WORDS:
        if word in low:
            errors.append(f"{tag}: запрещённое слово «{word}»")


async def _check_scan(errors: list[str]) -> None:
    """Скан по топ-5 парам: должен вернуть список (возможно пустой)."""
    print("\n— Проверяю скан (топ-5, 1h) …")
    try:
        findings = await scan(timeframe="1h", top_n=5)
    except DataAgentError as exc:
        errors.append(f"scan: данные недоступны — {exc}")
        print(f"  {FAIL} {exc}")
        return

    before = len(errors)
    if not isinstance(findings, list):
        errors.append(f"scan: ожидался список, получено {type(findings).__name__}")
    else:
        for f in findings:
            if not isinstance(f.get("patterns"), list) or not f["patterns"]:
                errors.append(f"scan: находка без паттернов ({f.get('symbol')})")

    message = format_scan(findings, "1h", top=10)
    if not message.strip():
        errors.append("scan: сообщение не сформировалось")
    _check_forbidden(message, "scan", errors)

    if len(errors) == before:
        print(f"  {OK} скан вернул список ({len(findings)} находок), сообщение ок")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


async def _check_news(errors: list[str]) -> None:
    """Новости: при отключённых Source Policy лентах — ни одного сетевого запроса, пустой результат, понятный статус."""
    print("\n— Проверяю новости (Source Policy) …")
    before = len(errors)
    st = news_status()
    calls: list[str] = []

    async def no_fetch(url, source):              # любая попытка запроса отключённой ленты — ошибка
        calls.append(url)
        return None

    saved = news_mod._fetch_raw
    news_mod._fetch_raw = no_fetch
    try:
        items = await get_crypto_news(limit=5)
        sym_items = await get_news_for_symbol("BTCUSDT", limit=5)
    except Exception as exc:  # noqa: BLE001 — агент не должен падать
        errors.append(f"news: упал с ошибкой — {exc!r}")
        print(f"  {FAIL} упал: {exc!r}")
        return
    finally:
        news_mod._fetch_raw = saved

    if not isinstance(items, list) or not isinstance(sym_items, list):
        errors.append("news: ожидался список")
    if not st["enabled"]:
        if items or sym_items or calls:
            errors.append("news: лента отключена Source Policy, но материалы запрошены или возвращены")
        if not st["message"] or not st["links"]:
            errors.append("news: нет статуса или официальных ссылок для отключённой ленты")
    message = format_news(items, st)
    if not message.strip():
        errors.append("news: сообщение не сформировалось")
    _check_forbidden(message, "news", errors)

    if len(errors) == before:
        state = "отключены Source Policy, запросов нет" if not st["enabled"] else f"{len(items)} шт."
        print(f"  {OK} новости: {state}")


async def _check_entry(errors: list[str]) -> None:
    """Скоринг входа: score в [0,100], непустые factors, нет запрещённых слов."""
    print("\n— Проверяю скоринг входа BTCUSDT long (1h) …")
    try:
        result = await score_entry("BTCUSDT", "1h", "long")
    except (EntryError, DataAgentError) as exc:
        errors.append(f"entry: {exc}")
        print(f"  {FAIL} {exc}")
        return

    before = len(errors)
    score = result.get("score")
    if not (isinstance(score, int) and 0 <= score <= 100):
        errors.append(f"entry: score вне [0,100] ({score!r})")
    if not result.get("factors"):
        errors.append("entry: factors пустые")
    if not str(result.get("summary", "")).strip():
        errors.append("entry: summary пустой")

    message = format_entry(result)
    if not message.strip():
        errors.append("entry: сообщение не сформировалось")
    _check_forbidden(message, "entry", errors)

    if len(errors) == before:
        print(f"  {OK} score={score}, факторов {len(result['factors'])}, текст ок")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


async def _check_exit(errors: list[str]) -> None:
    """План выхода: для лонга stop < entry < take1 < take2, нет запрещённых слов."""
    print("\n— Проверяю план выхода BTCUSDT long (1h) …")
    try:
        raw = await get_klines("BTCUSDT", "1h", limit=5)
        entry = float(raw[-1][4])  # реалистичный вход = последняя цена
        result = await plan_exit("BTCUSDT", "1h", "long", entry)
    except (ExitError, DataAgentError) as exc:
        errors.append(f"exit: {exc}")
        print(f"  {FAIL} {exc}")
        return

    before = len(errors)
    stop, e, t1, t2 = result["stop"], result["entry"], result["take1"], result["take2"]
    if not (stop < e < t1 < t2):
        errors.append(
            f"exit: нарушен порядок уровней (stop={stop}, entry={e}, t1={t1}, t2={t2})"
        )
    for key in ("rr1", "rr2"):
        if not _is_number(result.get(key)):
            errors.append(f"exit: {key} не число ({result.get(key)!r})")

    # Пресеты ×1.0 / ×1.5 / ×2.0 ATR должны давать РАЗНЫЕ стопы (не схлопываться).
    try:
        stops = [
            (await plan_exit("BTCUSDT", "1h", "long", entry, m))["stop"]
            for m in (1.0, 1.5, 2.0)
        ]
        if len({round(s, 2) for s in stops}) != 3:
            errors.append(f"exit: пресеты ×1/×1.5/×2 дают одинаковые стопы ({stops})")
        if not (stops[0] > stops[1] > stops[2]):
            errors.append(f"exit: стопы не монотонны по множителю ({stops})")
    except (ExitError, DataAgentError) as exc:
        errors.append(f"exit: пресеты не посчитались — {exc}")

    message = format_exit(result)
    if not message.strip():
        errors.append("exit: сообщение не сформировалось")
    _check_forbidden(message, "exit", errors)

    if len(errors) == before:
        print(f"  {OK} уровни корректны: stop < entry < take1 < take2, текст ок")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_size(errors: list[str]) -> None:
    """Размер позиции: risk_usdt==100, qty≈0.125 для (10000,1,80300,79500)."""
    print("\n— Проверяю размер позиции (10000, 1%, 80300/79500) …")
    result = calc_position(10000, 1, 80300, 79500)

    before = len(errors)
    if abs(result["risk_usdt"] - 100.0) > 1e-6:
        errors.append(f"size: risk_usdt != 100 ({result['risk_usdt']!r})")
    if abs(result["qty"] - 0.125) > 1e-6:
        errors.append(f"size: qty != 0.125 ({result['qty']!r})")

    message = format_size(result)
    if not message.strip():
        errors.append("size: сообщение не сформировалось")
    _check_forbidden(message, "size", errors)

    if len(errors) == before:
        print(f"  {OK} risk_usdt={result['risk_usdt']:.2f}, qty={result['qty']}, текст ок")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_risk(errors: list[str]) -> None:
    """Риск-лимиты: risk_pct=5 должен дать предупреждение (не 'в пределах лимитов')."""
    print("\n— Проверяю риск-лимиты (10000, 5%, 2 сделки) …")
    result = check_risk(10000, 5, 2)

    before = len(errors)
    if result["per_trade_ok"]:
        errors.append("risk: risk_pct=5 ошибочно признан в норме (ожидалось предупреждение)")
    if result["verdict"] == "В пределах лимитов.":
        errors.append("risk: при risk_pct=5 вердикт не должен быть 'в пределах лимитов'")
    if not str(result.get("advice", "")).strip():
        errors.append("risk: пустой совет")

    message = format_risk(result)
    if not message.strip():
        errors.append("risk: сообщение не сформировалось")
    _check_forbidden(message, "risk", errors)

    if len(errors) == before:
        print(f"  {OK} предупреждение есть: «{result['verdict']}», текст ок")
        print("  ----- превью ответа -----")
        for line in message.splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_journal(errors: list[str]) -> None:
    """Журнал на временной БД: 2 сделки (прибыль+убыток), stats сходится."""
    print("\n— Проверяю журнал сделок (временная БД) …")
    tmp_dir = tempfile.mkdtemp(prefix="journal_selftest_")
    uid, other = 111, 222
    before = len(errors)
    try:
        set_db_path(f"{tmp_dir}/journal.db")

        # Прибыльная: long 100→110 при стопе 90 (qty 1): pnl=+10, R=+1.
        t1 = add_trade(uid, "BTCUSDT", "long", 100, 90, 120, 1)
        # Убыточная: long 100→95 при стопе 90 (qty 1): pnl=-5, R=-0.5.
        t2 = add_trade(uid, "ETHUSDT", "long", 100, 90, 120, 1)

        if len(open_trades(uid)) != 2:
            errors.append("journal: ожидалось 2 открытые сделки")

        r1 = close_trade(uid, t1, 110)
        r2 = close_trade(uid, t2, 95)
        if abs(r1["pnl_usdt"] - 10.0) > 1e-9 or abs(r1["pnl_r"] - 1.0) > 1e-9:
            errors.append(f"journal: PnL сделки 1 неверен ({r1})")
        if abs(r2["pnl_usdt"] + 5.0) > 1e-9 or abs(r2["pnl_r"] + 0.5) > 1e-9:
            errors.append(f"journal: PnL сделки 2 неверен ({r2})")

        st = stats(uid)
        if st["total"] != 2:
            errors.append(f"journal: total != 2 ({st['total']})")
        if abs(st["win_rate"] - 0.5) > 1e-9:
            errors.append(f"journal: win_rate != 50% ({st['win_rate']})")
        # Ручная сверка суммарного PnL: +10 + (-5) = +5.
        if abs(st["total_pnl_usdt"] - 5.0) > 1e-9:
            errors.append(f"journal: total_pnl_usdt != 5 ({st['total_pnl_usdt']})")

        # Изоляция: у другого пользователя этих сделок нет.
        if stats(other)["total"] != 0:
            errors.append("journal: нарушена изоляция пользователей")
        try:
            close_trade(other, t1, 110)
            errors.append("journal: чужую сделку удалось закрыть")
        except Exception:
            pass  # ожидаемо: чужая сделка «не найдена»

        message = format_journal(st)
        _check_forbidden(message, "journal", errors)
        _check_forbidden(format_open_trades(open_trades(uid)), "opentrades", errors)

        if len(errors) == before:
            print(f"  {OK} total=2, win_rate=50%, PnL=+5 USDT, изоляция работает")
            print("  ----- превью ответа -----")
            for line in message.splitlines():
                print(f"  {line}")
            print("  --------------------------")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _check_alerts(errors: list[str]) -> None:
    """Сторож на мок-данных: срабатывание при пересечении, отмена, изоляция."""
    print("\n— Проверяю Сторож (мок-данные, временная БД) …")
    tmp_dir = tempfile.mkdtemp(prefix="alerts_selftest_")
    uid, other = 111, 222
    before = len(errors)

    # Подменяем источник метрик — без обращения к сети.
    price_box = {"price": 80000.0, "change24h": 2.0}

    async def fake_fetch(symbol, need_klines):
        return dict(price_box)

    try:
        set_alerts_db(f"{tmp_dir}/alerts.db")

        a = add_alert(uid, "BTCUSDT", "price_above", 81000)
        if len(list_alerts(uid)) != 1:
            errors.append("alerts: подписка не создалась")

        # Чистая проверка условия: порог не пересечён.
        fired, _ = evaluate_condition("price_above", 81000, {"price": 80000})
        if fired:
            errors.append("alerts: сработало без пересечения порога")
        fired, actual = evaluate_condition("price_above", 81000, {"price": 81042})
        if not fired or actual != 81042:
            errors.append("alerts: не сработало при пересечении порога")

        # run_check без пересечения — событий нет, подписка активна.
        events = await run_check(fetcher=fake_fetch)
        if events:
            errors.append("alerts: run_check сработал без пересечения")
        if len(list_alerts(uid)) != 1:
            errors.append("alerts: подписка пропала раньше времени")

        # Цена пересекла порог — ровно одно событие, подписка гасится.
        price_box["price"] = 81042.0
        events = await run_check(fetcher=fake_fetch)
        if len(events) != 1 or events[0]["symbol"] != "BTCUSDT":
            errors.append(f"alerts: ожидалось 1 событие, получено {events}")
        if list_alerts(uid):
            errors.append("alerts: подписка не погашена после срабатывания")

        # Изоляция: чужую подписку нельзя отменить.
        b = add_alert(uid, "ETHUSDT", "rsi_below", 30)
        try:
            remove_alert(other, b["id"])
            errors.append("alerts: чужую подписку удалось отменить")
        except Exception:
            pass
        if len(list_alerts(other)) != 0:
            errors.append("alerts: нарушена изоляция пользователей")
        remove_alert(uid, b["id"])
        if list_alerts(uid):
            errors.append("alerts: /unwatch не удалил подписку")

        if events:
            _check_forbidden(format_alert_fired(events[0]), "alerts", errors)

        if len(errors) == before:
            print(f"  {OK} подписка/срабатывание/отмена/изоляция — ок")
            if events:
                print("  ----- превью уведомления -----")
                print("  " + format_alert_fired(events[0]))
                print("  -------------------------------")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _check_paper(errors: list[str]) -> None:
    """Виртуальный портфель на мок-ценах: PnL, шорт, reset, изоляция, автозакрытие."""
    print("\n— Проверяю виртуальный портфель (мок-цены, временная БД) …")
    tmp_dir = tempfile.mkdtemp(prefix="paper_selftest_")
    uid, other = 111, 222
    before = len(errors)
    try:
        set_paper_db(f"{tmp_dir}/paper.db")

        if abs(get_balance(uid) - 10000.0) > 1e-9:
            errors.append("paper: стартовый баланс не 10 000")

        # Лонг: вход 80000, qty 0.01 -> номинал 800, баланс 9200.
        p = open_position(uid, "BTCUSDT", "long", 0.01, 80000)
        if abs(get_balance(uid) - 9200.0) > 1e-9:
            errors.append(f"paper: покупка не уменьшила баланс ({get_balance(uid)})")
        # Выход 81000 -> PnL +10. Номинал 800 возвращается + PnL: 9200+810=10010
        # (чистый эффект круга = PnL, т.е. 10000 + 10).
        r = close_position(uid, p["id"], 81000)
        if abs(r["pnl_usdt"] - 10.0) > 1e-9:
            errors.append(f"paper: PnL лонга != +10 ({r['pnl_usdt']})")
        if abs(get_balance(uid) - 10010.0) > 1e-9:
            errors.append(f"paper: баланс после лонга != 10010 ({get_balance(uid)})")

        # Шорт зеркально: вход 80000, выход 79000, qty 0.01 -> PnL +10.
        ps = open_position(uid, "BTCUSDT", "short", 0.01, 80000)
        rs = close_position(uid, ps["id"], 79000)
        if abs(rs["pnl_usdt"] - 10.0) > 1e-9:
            errors.append(f"paper: PnL шорта != +10 ({rs['pnl_usdt']})")

        # Превышение баланса -> ошибка (плечо 1x).
        try:
            open_position(uid, "BTCUSDT", "long", 1, 80000)  # номинал 80000 > баланса
            errors.append("paper: позволил позицию больше баланса")
        except Exception:
            pass

        # Автозакрытие по стопу через run_paper_check (мок-цена).
        pa = open_position(uid, "ETHUSDT", "long", 0.01, 2000, stop=1900, take=2200)

        async def fake_price(symbol):
            return 1850.0  # ниже стопа 1900

        events = await run_paper_check(fetcher=fake_price)
        if not any(e["id"] == pa["id"] and e["reason"] == "stop" for e in events):
            errors.append("paper: позиция не закрылась по стопу в run_paper_check")

        # reset -> 10 000, без позиций.
        bal = paper_reset(uid)
        if abs(bal - 10000.0) > 1e-9 or portfolio(uid)["positions"]:
            errors.append("paper: reset не вернул портфель к 10 000 без позиций")

        # Изоляция: у другого пользователя свой старт, чужую позицию не закрыть.
        if abs(get_balance(other) - 10000.0) > 1e-9:
            errors.append("paper: изоляция баланса нарушена")
        p2 = open_position(other, "BTCUSDT", "long", 0.01, 80000)
        try:
            close_position(uid, p2["id"], 81000)
            errors.append("paper: удалось закрыть чужую позицию")
        except Exception:
            pass

        # Нет запрещённых слов в текстах.
        _check_forbidden(format_paper_portfolio(portfolio(other)), "paper", errors)
        _check_forbidden(format_paper_opened(p2), "paper", errors)
        _check_forbidden(format_paper_closed(r), "paper", errors)

        if len(errors) == before:
            print(f"  {OK} лонг +10, шорт +10, лимит 1x, автостоп, reset, изоляция — ок")
            print("  ----- превью ответа -----")
            for line in format_paper_closed(r).splitlines():
                print(f"  {line}")
            print("  --------------------------")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _check_whales(errors: list[str]) -> None:
    """Киты на мок-aggTrades: порог, флаг m, топ-3, давление; честная заглушка."""
    print("\n— Проверяю Whale Tracker (мок-aggTrades) …")
    now = 1_000_000_000_000
    trades = [
        {"p": "80000", "q": "0.1", "T": now, "m": False},          # мелкая (8k) — отсечь порогом
        {"p": "80000", "q": "5", "T": now, "m": False},            # кит-покупка 400k
        {"p": "80000", "q": "4", "T": now, "m": True},             # кит-продажа 320k
        {"p": "80000", "q": "10", "T": now, "m": False},           # кит-покупка 800k (крупнейшая)
        {"p": "80000", "q": "5", "T": now - 20 * 60_000, "m": False},  # 400k, но вне окна 15м
    ]
    result = analyze_whales(trades, "BTCUSDT", now_ms=now)

    before = len(errors)
    if result["whale_count"] != 3:
        errors.append(f"whales: whale_count != 3 ({result['whale_count']})")
    if abs(result["buy_notional"] - 1_200_000) > 1e-6:
        errors.append(f"whales: buy_notional != 1.2M ({result['buy_notional']})")
    if abs(result["sell_notional"] - 320_000) > 1e-6:
        errors.append(f"whales: sell_notional != 320k ({result['sell_notional']})")
    if result["pressure"] != "покупки":
        errors.append(f"whales: давление != покупки ({result['pressure']})")
    top = result["top"]
    if len(top) != 3 or abs(top[0]["notional"] - 800_000) > 1e-6:
        errors.append(f"whales: топ-3 неверно отсортирован ({[t['notional'] for t in top]})")
    if not any(t["side"] == "sell" for t in top):
        errors.append("whales: флаг m не разделил buy/sell")

    # Честная заглушка ликвидаций.
    if "451" not in LIQUIDATIONS_NOTE or "недоступны" not in LIQUIDATIONS_NOTE.lower():
        errors.append("whales: заглушка /liquidations не честная")

    _check_forbidden(format_whales(result), "whales", errors)
    _check_forbidden(LIQUIDATIONS_NOTE, "liquidations", errors)

    if len(errors) == before:
        print(f"  {OK} порог/флаг m/топ-3/давление ок; заглушка ликвидаций честная")
        print("  ----- превью ответа -----")
        for line in format_whales(result).splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_skeptic(errors: list[str]) -> None:
    """Скептик на мок-данных: идеальная 5/5, перекупленность и тесный стоп — FAIL."""
    print("\n— Проверяю Скептика (мок-данные) …")
    before = len(errors)

    def _status(result, name):
        for c in result["checks"]:
            if c["name"] == name:
                return c["status"]
        return None

    base = {
        "price": 80000.0, "rsi": 55.0, "atr": 1000.0, "ema200": 75000.0,
        "volume_ratio": 1.2, "support": 78000.0, "resistance": 85000.0,
    }

    # Идеальная идея -> 5/5.
    ideal = analyze_idea("long", 80000, 78500, 83000, dict(base))
    if ideal["passed"] != 5 or ideal["total"] != 5:
        errors.append(f"skeptic: идеальная идея != 5/5 ({ideal['passed']}/{ideal['total']})")
    _check_forbidden(format_skeptic({**ideal, "symbol": "BTCUSDT"}), "skeptic", errors)

    # Лонг в перекупленности -> FAIL по RSI.
    over = dict(base); over["rsi"] = 80.0
    r_over = analyze_idea("long", 80000, 78500, 83000, over)
    if _status(r_over, "RSI против направления") != "FAIL":
        errors.append("skeptic: перекупленность не дала FAIL по RSI")

    # Тесный стоп (0.5×ATR) -> FAIL по волатильности.
    r_tight = analyze_idea("long", 80000, 79500, 83000, dict(base))
    if _status(r_tight, "Стоп vs волатильность") != "FAIL":
        errors.append("skeptic: тесный стоп не дал FAIL по ATR")

    if len(errors) == before:
        print(f"  {OK} идеальная 5/5, перекупленность и тесный стоп — FAIL")
        print("  ----- превью ответа -----")
        for line in format_skeptic({**ideal, "symbol": "BTCUSDT"}).splitlines():
            print(f"  {line}")
        print("  --------------------------")


async def _check_coordinator(errors: list[str]) -> None:
    """Координатор end-to-end на мок-функциях: FAIL-идеи отсеиваются, dict валиден."""
    print("\n— Проверяю Координатор (мок-цепочка) …")
    before = len(errors)

    async def fake_scan(tf, n):
        return [
            {"symbol": "AAAUSDT", "patterns": ["x"], "change_24h": 9.0},
            {"symbol": "BBBUSDT", "patterns": ["y"], "change_24h": 6.0},
        ]

    async def fake_analyze(symbol, tf):
        return {
            "price": 80000.0,
            "ema": {"ema200": 75000.0},
            "change_24h": 5.0,
            "trend": "восходящий",
            "rsi": 80.0 if symbol == "AAAUSDT" else 55.0,
        }

    async def fake_score(symbol, tf, side):
        return {"score": 40 if symbol == "AAAUSDT" else 60, "factors": [], "summary": ""}

    async def fake_exit(symbol, tf, side, price):
        return {"stop": 78500.0, "take1": 83000.0, "take2": 85000.0, "rr1": 2.0, "rr2": 3.0}

    async def fake_skeptic(symbol, side, entry, stop, take):
        rsi_fail = symbol == "AAAUSDT"
        checks = [
            {"name": "RSI против направления",
             "status": "FAIL" if rsi_fail else "PASS", "detail": "RSI проверка"},
            {"name": "Стоп vs волатильность", "status": "PASS", "detail": "стоп ок"},
            {"name": "Уровни против", "status": "PASS", "detail": "уровни ок"},
            {"name": "Участие объёма", "status": "PASS", "detail": "объём ок"},
            {"name": "Тренд против", "status": "PASS", "detail": "тренд ок"},
        ]
        passed = sum(1 for c in checks if c["status"] == "PASS")
        weak = [c["detail"] for c in checks if c["status"] == "FAIL"]
        return {"checks": checks, "passed": passed, "total": len(checks), "weak_points": weak}

    async def fake_news(n):
        return [{"title": "Заголовок", "source": "CoinDesk", "time": None, "url": "u"}]

    saved = {
        name: getattr(coord_pipeline, name)
        for name in ("scan", "analyze", "score_entry", "plan_exit", "skeptic", "get_crypto_news")
    }
    coord_pipeline.scan = fake_scan
    coord_pipeline.analyze = fake_analyze
    coord_pipeline.score_entry = fake_score
    coord_pipeline.plan_exit = fake_exit
    coord_pipeline.skeptic = fake_skeptic
    coord_pipeline.get_crypto_news = fake_news
    try:
        brief = await build_brief(top=5)
    finally:
        for name, fn in saved.items():
            setattr(coord_pipeline, name, fn)

    if not isinstance(brief, dict):
        errors.append("coordinator: build_brief вернул не dict")
    else:
        for key in ("generated_at", "market_summary", "news", "ideas", "filtered_out"):
            if key not in brief:
                errors.append(f"coordinator: нет ключа '{key}'")
        idea_syms = [i["symbol"] for i in brief.get("ideas", [])]
        filt_syms = [f["symbol"] for f in brief.get("filtered_out", [])]
        if "BBBUSDT" not in idea_syms:
            errors.append("coordinator: годная идея не попала в ideas")
        if "AAAUSDT" not in filt_syms or "AAAUSDT" in idea_syms:
            errors.append("coordinator: FAIL-идея не отсеяна риск-гейтом")
        for i in brief.get("ideas", []):
            for f in ("symbol", "side", "score", "entry", "stop", "take1", "take2"):
                if f not in i:
                    errors.append(f"coordinator: в идее нет поля '{f}'")

        text = format_brief(brief, auto=True)
        if "Автодайджест" not in text:
            errors.append("coordinator: в автодайджесте нет честной шапки")
        _check_forbidden(text, "coordinator", errors)

    # Подписки на автодайджест (временная БД).
    tmp_dir = tempfile.mkdtemp(prefix="brief_selftest_")
    try:
        set_brief_db(f"{tmp_dir}/brief.db")
        uid = 111
        set_autobrief(uid, True, 4)
        sub = get_autobrief(uid)
        if not sub or not sub["active"] or abs(sub["interval_h"] - 4) > 1e-9:
            errors.append("coordinator: подписка не создалась")
        if uid not in due_subscriptions():
            errors.append("coordinator: новая подписка не считается due")
        set_autobrief(uid, False)
        if uid in due_subscriptions():
            errors.append("coordinator: выключенная подписка осталась due")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} цепочка end-to-end, FAIL отсеян, dict валиден, подписка ок")
        print("  ----- превью ответа -----")
        for line in format_brief(brief, auto=True).splitlines():
            print(f"  {line}")
        print("  --------------------------")


def _check_charts(errors: list[str]) -> None:
    """Графики на мок-свечах: PNG создаётся, размер > 0, подписи нейтральны."""
    print("\n— Проверяю графики (мок-свечи) …")
    before = len(errors)

    # Синтетические свечи в формате Binance klines.
    rows = []
    base = 80000.0
    for i in range(120):
        o = base + i * 10
        c = o + (50 if i % 2 == 0 else -40)
        h = max(o, c) + 30
        low = min(o, c) - 30
        vol = 100 + (i % 10) * 5
        t = 1_000_000_000_000 + i * 3_600_000
        rows.append([t, o, h, low, c, vol, t + 3_600_000, 0, 0, 0, 0, 0])

    # Нет запрещённых слов в статических подписях.
    for label in CHART_LABELS:
        for word in FORBIDDEN_WORDS:
            if word in label.lower():
                errors.append(f"charts: запрещённое слово «{word}» в подписи «{label}»")

    paths = []
    try:
        p1 = render_analysis("BTCUSDT", "1h", rows)
        paths.append(p1)
        if not (os.path.isfile(p1) and os.path.getsize(p1) > 0):
            errors.append("charts: plot_analysis не создал непустой PNG")

        p2 = render_backtest("BTCUSDT", "1h", rows, 80500, 79800, [81500, 82200])
        paths.append(p2)
        if not (os.path.isfile(p2) and os.path.getsize(p2) > 0):
            errors.append("charts: plot_backtest не создал непустой PNG")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"charts: рендер упал — {exc!r}")
    finally:
        for p in paths:
            try:
                os.remove(p)
            except OSError:
                pass

    if len(errors) == before:
        print(f"  {OK} оба PNG созданы (размер > 0), подписи нейтральны")


def _signed_init_data(uid: int) -> str:
    """initData, подписанный так же, как Telegram (токен — из окружения процесса)."""
    import hashlib
    import hmac as _hmac
    import json as _json
    import time as _t
    from urllib.parse import urlencode
    from core.config import require_bot_token
    fields = {"auth_date": str(int(_t.time())), "query_id": "AAEselftest",
              "user": _json.dumps({"id": uid, "first_name": "Selftest"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = _hmac.new(b"WebAppData", require_bot_token().encode(), hashlib.sha256).digest()
    fields["hash"] = _hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


async def _login(client, uid: int) -> str:
    """Вход через /api/auth/webapp; cookie сессии остаётся в клиенте."""
    r = await client.post("/api/auth/webapp", json={"init_data": _signed_init_data(uid)},
                          headers={"X-CP-Request": "1"})
    d = await r.json()
    if r.status != 200 or not d.get("token"):
        raise RuntimeError(f"вход не удался: {r.status} {d}")
    return d["token"]


async def _check_miniapp(errors: list[str]) -> None:
    """Mini App: сервер стартует, все /api/* отвечают 200 с валидным JSON (мок-данные)."""
    print("\n— Проверяю Mini App (сервер + /api/*) …")
    from aiohttp.test_utils import TestClient, TestServer

    before = len(errors)

    async def fake_ticker(symbol):
        return {"lastPrice": "80000", "priceChangePercent": "3.5"}

    async def fake_klines(symbol, tf, limit=30):
        return [[i, 80000 + i, 80100 + i, 79900 + i, 80000 + i, 100, i, 0, 0, 0, 0, 0]
                for i in range(limit)]

    async def fake_brief(top=3):
        return {
            "generated_at": "2026-01-01T00:00:00+00:00",
            "timeframe": "1h", "market_summary": "наблюдается 1 ситуаций",
            "news": [], "ideas": [{
                "symbol": "BTCUSDT", "side": "long", "score": 60,
                "entry": 80000, "stop": 78500, "take1": 83000, "take2": 85000,
                "skeptic_passed": 5, "skeptic_total": 5, "weak_points": [],
            }], "filtered_out": [],
        }

    async def fake_whales(symbol):
        return {"symbol": symbol, "pressure": "смешанное", "whale_count": 0, "top": []}

    def fake_stats(user_id):
        return {"total": 1, "wins": 1, "win_rate": 1.0, "avg_r": 1.0,
                "expectancy": 1.0, "total_pnl_usdt": 10.0, "best_r": 1.0, "worst_r": 1.0}

    def fake_portfolio(user_id):
        return {"balance": 10000.0, "positions": []}

    saved = {
        "get_ticker_24h": miniapp_server.get_ticker_24h,
        "get_klines": miniapp_server.get_klines,
        "build_brief": miniapp_server.build_brief,
        "get_whales": miniapp_server.get_whales,
        "journal_stats": miniapp_server.journal_stats,
        "paper_portfolio": miniapp_server.paper_portfolio,
    }
    miniapp_server.get_ticker_24h = fake_ticker
    miniapp_server.get_klines = fake_klines
    miniapp_server.build_brief = fake_brief
    miniapp_server.get_whales = fake_whales
    miniapp_server.journal_stats = fake_stats
    miniapp_server.paper_portfolio = fake_portfolio

    client = None
    try:
        client = TestClient(TestServer(miniapp_server.create_app()))
        await client.start_server()

        r = await client.get("/")
        if r.status != 200:
            errors.append(f"miniapp: / вернул {r.status}")

        # Личные данные без входа — 401, чужой id — 403 (изоляция пользователей).
        for ep in ("/api/journal/1", "/api/paper/1", "/api/me/paper"):
            if (await client.get(ep)).status != 401:
                errors.append(f"miniapp: {ep} без входа не вернул 401")
        await _login(client, 2)
        if (await client.get("/api/paper/1")).status != 403:
            errors.append("miniapp: чужой /api/paper/1 не вернул 403")
        await _login(client, 1)

        endpoints = ["/api/market", "/api/brief", "/api/whales",
                     "/api/journal/1", "/api/paper/1", "/api/me", "/api/me/paper",
                     "/api/me/journal"]
        for ep in endpoints:
            resp = await client.get(ep)
            if resp.status != 200:
                errors.append(f"miniapp: {ep} вернул {resp.status}")
                continue
            try:
                data = await resp.json()
            except Exception:
                errors.append(f"miniapp: {ep} вернул не JSON")
                continue
            if not isinstance(data, dict) or not data.get("ok"):
                errors.append(f"miniapp: {ep} ok!=true ({data})")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"miniapp: сервер упал — {exc!r}")
    finally:
        if client is not None:
            await client.close()
        for name, fn in saved.items():
            setattr(miniapp_server, name, fn)

    if len(errors) == before:
        print(f"  {OK} сервер стартует, все /api/* отвечают 200 валидным JSON")


async def _check_deploy(errors: list[str]) -> None:
    """Деплой: /healthz отвечает 200 {ok:true}; файлы Docker/Caddy валидны."""
    print("\n— Проверяю деплой (healthz + Docker/Caddy) …")
    from aiohttp.test_utils import TestClient, TestServer

    before = len(errors)
    root = os.path.dirname(os.path.abspath(__file__))

    # 1) /healthz 200 {ok:true}.
    client = None
    try:
        client = TestClient(TestServer(miniapp_server.create_app()))
        await client.start_server()
        resp = await client.get("/healthz")
        if resp.status != 200:
            errors.append(f"deploy: /healthz вернул {resp.status}")
        else:
            data = await resp.json()
            if not (isinstance(data, dict) and data.get("ok") is True):
                errors.append(f"deploy: /healthz ok!=true ({data})")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"deploy: healthz упал — {exc!r}")
    finally:
        if client is not None:
            await client.close()

    # 2) Наличие и базовая валидность деплой-файлов.
    def _read(name):
        p = os.path.join(root, name)
        if not os.path.isfile(p):
            errors.append(f"deploy: нет файла {name}")
            return ""
        with open(p, encoding="utf-8") as fh:
            return fh.read()

    dockerfile = _read("Dockerfile")
    if "python:3.11-slim" not in dockerfile or "bot.main" not in dockerfile:
        errors.append("deploy: Dockerfile без python:3.11-slim или запуска bot.main")

    compose = _read("docker-compose.yml")
    for marker in ("services:", "bot:", "caddy:", "build:", "image: caddy",
                   "./data:/app/data", "env_file"):
        if marker not in compose:
            errors.append(f"deploy: docker-compose.yml без '{marker}'")

    caddy = _read("Caddyfile")
    if "reverse_proxy bot:8080" not in caddy or "{$DOMAIN}" not in caddy:
        errors.append("deploy: Caddyfile без reverse_proxy bot:8080 или {$DOMAIN}")

    env_example = _read(".env.example")
    if "BOT_TOKEN=" not in env_example or "DOMAIN=" not in env_example:
        errors.append("deploy: .env.example без BOT_TOKEN/DOMAIN")

    if not os.path.isfile(os.path.join(root, "DEPLOY.md")):
        errors.append("deploy: нет DEPLOY.md")

    # 3) docker compose config, если docker установлен (иначе структурная проверка выше).
    docker = shutil.which("docker")
    compose_checked = "структурно (docker не найден)"
    if docker:
        import subprocess
        try:
            res = subprocess.run(
                [docker, "compose", "-f", os.path.join(root, "docker-compose.yml"), "config"],
                capture_output=True, text=True, timeout=60,
            )
            if res.returncode != 0:
                errors.append(f"deploy: docker compose config невалиден: {res.stderr.strip()[:200]}")
            else:
                compose_checked = "docker compose config OK"
        except Exception as exc:  # noqa: BLE001
            compose_checked = f"docker недоступен ({exc!r})"

    if len(errors) == before:
        print(f"  {OK} /healthz=200 {{ok:true}}; деплой-файлы валидны; compose — {compose_checked}")


async def _fresh_quote(symbol):
    """Котировка для Safety Engine без сети: (цена, время сейчас)."""
    import time as _t
    return 80000.0, _t.time()


def _use_db(path: str) -> None:
    """Одна временная БД для брокера, paper и core (safety/audit)."""
    from core.db import CORE_DB
    broker.set_db_path(path)
    set_paper_db(path)
    CORE_DB.set_path(path)
    from agents.safety_agent import engine as _se
    _se._user_locks.clear()


async def _check_broker(errors: list[str]) -> None:
    """Брокер на моках: paper через Safety Engine, права владельца, live-гейты, killswitch."""
    print("\n— Проверяю Брокер (моки биржи) …")
    import hashlib
    import hmac as _hmac
    from agents.safety_agent import engine as se

    before = len(errors)
    tmp_dir = tempfile.mkdtemp(prefix="broker_selftest_")
    uid = 111
    owner = SELFTEST_OWNER

    # Снимем возможные env от прошлых прогонов.
    for k in ("BROKER_MODE", "BINANCE_API_KEY", "BINANCE_API_SECRET",
              "BROKER_MAX_DAILY_LOSS_USDT"):
        os.environ.pop(k, None)

    saved_price = broker.get_reference_price
    saved_fetcher = se._default_fetcher

    async def fake_ticker(symbol):
        return 80000.0

    try:
        _use_db(f"{tmp_dir}/broker.db")
        broker.get_reference_price = fake_ticker
        se._default_fetcher = _fresh_quote

        # 0) Обычный пользователь не управляет брокером и killswitch.
        for fn, what in ((lambda: broker.set_mode("testnet", actor_id=uid), "set_mode"),
                         (lambda: broker.engage_killswitch(actor_id=uid), "killswitch")):
            try:
                fn()
                errors.append(f"broker: пользователь выполнил {what} (должен быть отказ)")
            except broker.BrokerPermissionError:
                pass
        if broker.is_killed() or broker.current_mode() != "paper":
            errors.append("broker: состояние изменилось после отказа в правах")

        # 1) paper: ордер идёт через Safety Engine (цена сервера, комиссия), баланс падает.
        broker.set_mode("paper", actor_id=owner)
        res = await broker.place_order(uid, "BTCUSDT", "buy", 0.01, 79000, 82000)
        if res["status"] != "executed" or res["mode"] != "paper":
            errors.append(f"broker: paper-ордер не исполнился ({res})")
        if abs(get_balance(uid) - (10000.0 - 800.0 - 0.8)) > 1e-6:
            errors.append(f"broker: paper-баланс не уменьшился ({get_balance(uid)})")
        # paper без стопа — Safety Engine блокирует (риск не ограничен).
        res_nostop = await broker.place_order(uid, "BTCUSDT", "buy", 0.02)
        if res_nostop.get("code") != se.STOP_REQUIRED:
            errors.append(f"broker: paper без стопа не заблокирован ({res_nostop})")

        # 2) Подпись testnet без сети: HMAC SHA256 совпадает с эталоном.
        sig = broker._sign("symbol=BTCUSDT&side=BUY&type=MARKET&quantity=0.01", "secret123")
        expected = _hmac.new(b"secret123",
                             b"symbol=BTCUSDT&side=BUY&type=MARKET&quantity=0.01",
                             hashlib.sha256).hexdigest()
        if sig != expected:
            errors.append("broker: подпись HMAC неверна")

        # 3) live недоступен без BROKER_MODE=live (даже владельцу командой).
        if broker.current_mode() == "live":
            errors.append("broker: live активен без BROKER_MODE=live")
        try:
            broker.set_mode("live", actor_id=owner)
            errors.append("broker: set_mode('live') не отклонён")
        except Exception:
            pass

        # 4) live (фейковые ключи, без сети): обычному пользователю — отказ; владельцу —
        #    только needs_confirmation (ордер не создаётся без тапа).
        os.environ["BROKER_MODE"] = "live"
        os.environ["BINANCE_API_KEY"] = "k"
        os.environ["BINANCE_API_SECRET"] = "s"
        try:
            await broker.place_order(uid, "BTCUSDT", "buy", 0.01, 79000, 82000)
            errors.append("broker: live-ордер от обычного пользователя не отклонён")
        except broker.BrokerPermissionError:
            pass
        res_live = await broker.place_order(owner, "BTCUSDT", "buy", 0.01, 79000, 82000)
        if res_live["status"] != "needs_confirmation":
            errors.append(f"broker: live-ордер ушёл без подтверждения ({res_live})")

        # live без стопа → BLOCK.
        res_ns = await broker.place_order(owner, "BTCUSDT", "buy", 0.01)
        if res_ns["status"] != "blocked" or "стоп" not in res_ns.get("reason", "").lower():
            errors.append(f"broker: live без стопа не заблокирован ({res_ns})")

        # 5) killswitch (только владелец) блокирует всё, включая paper.
        broker.engage_killswitch(actor_id=owner)
        res_ks = await broker.place_order(owner, "BTCUSDT", "buy", 0.01, 79000, 82000)
        if res_ks["status"] != "blocked" or res_ks.get("code") != se.KILLSWITCH:
            errors.append(f"broker: killswitch не заблокировал live ({res_ks})")
        os.environ.pop("BROKER_MODE", None)
        broker.set_mode("paper", actor_id=owner)
        res_paper2 = await broker.place_order(uid, "BTCUSDT", "buy", 0.011, 79000, 82000)
        if res_paper2.get("code") != se.KILLSWITCH:
            errors.append(f"broker: paper не заблокирован аварийной остановкой ({res_paper2})")
    finally:
        broker.get_reference_price = saved_price
        se._default_fetcher = saved_fetcher
        for k in ("BROKER_MODE", "BINANCE_API_KEY", "BINANCE_API_SECRET"):
            os.environ.pop(k, None)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} права владельца, paper через Safety Engine, подпись верна, "
              "live без тапа/стопа не уходит, killswitch блокирует всё")


async def _check_limit_orders(errors: list[str]) -> None:
    """Лимитные ордера: paper исполняется при касании, отмена; live-гейты и валидация."""
    print("\n— Проверяю лимитные ордера (моки) …")
    before = len(errors)
    tmp_dir = tempfile.mkdtemp(prefix="limit_selftest_")
    uid = 111

    for k in ("BROKER_MODE", "BINANCE_API_KEY", "BINANCE_API_SECRET"):
        os.environ.pop(k, None)
    saved_price = broker.get_reference_price
    saved_validate = broker._validate_lot

    async def fake_ticker(symbol):
        return 80000.0

    async def fake_validate(mode, symbol, qty):  # без сети
        return None

    async def price_at(val):
        async def f(symbol):
            return val
        return f

    try:
        _use_db(f"{tmp_dir}/limit.db")
        broker.get_reference_price = fake_ticker
        broker._validate_lot = fake_validate
        broker.set_mode("paper", actor_id=SELFTEST_OWNER)

        # Позитив: лимитная покупка ниже рынка.
        res = await broker.place_limit_order(uid, "BTCUSDT", "buy", 0.01, 78000, 76000, 82000)
        if res["status"] != "placed":
            errors.append(f"limit: ордер не выставлен ({res})")
        oid = res.get("orderId")

        # Цена выше лимита — не исполняется.
        ev = await run_limit_check(fetcher=await price_at(79000.0))
        if ev:
            errors.append("limit: ордер исполнился выше лимитной цены")

        # Цена коснулась лимита — исполняется, появляется позиция, баланс падает.
        ev = await run_limit_check(fetcher=await price_at(77000.0))
        if not any(e["orderId"] == oid for e in ev):
            errors.append("limit: ордер не исполнился при касании")
        if not portfolio(uid)["positions"]:
            errors.append("limit: после исполнения нет позиции")
        if get_balance(uid) >= 10000.0:
            errors.append("limit: баланс не изменился после исполнения")

        # Отмена до исполнения.
        res2 = await broker.place_limit_order(uid, "BTCUSDT", "buy", 0.01, 70000, 68000)
        await broker.cancel_order(uid, res2["orderId"])
        ev2 = await run_limit_check(fetcher=await price_at(69000.0))
        if any(e["orderId"] == res2["orderId"] for e in ev2):
            errors.append("limit: отменённый ордер всё равно исполнился")

        # Негатив: невалидные цена/кол-во.
        for bad in [(0, 78000), (0.01, 0)]:
            try:
                await broker.place_limit_order(uid, "BTCUSDT", "buy", bad[0], bad[1], 1)
                errors.append(f"limit: принят невалидный ордер {bad}")
            except Exception:
                pass

        # Негатив live: без стопа → BLOCK; без тапа → needs_confirmation (не выставлен).
        os.environ["BROKER_MODE"] = "live"
        os.environ["BINANCE_API_KEY"] = "k"
        os.environ["BINANCE_API_SECRET"] = "s"
        try:
            await broker.place_limit_order(uid, "BTCUSDT", "buy", 0.01, 78000, 76000, 82000)
            errors.append("limit live: ордер обычного пользователя не отклонён")
        except broker.BrokerPermissionError:
            pass
        owner = SELFTEST_OWNER
        res_ns = await broker.place_limit_order(owner, "BTCUSDT", "buy", 0.01, 78000)
        if res_ns["status"] != "blocked" or "стоп" not in res_ns.get("reason", "").lower():
            errors.append(f"limit live: без стопа не заблокирован ({res_ns})")
        res_live = await broker.place_limit_order(owner, "BTCUSDT", "buy", 0.01, 78000, 76000, 82000)
        if res_live["status"] != "needs_confirmation":
            errors.append(f"limit live: ордер выставлен без подтверждения ({res_live})")
    finally:
        broker.get_reference_price = saved_price
        broker._validate_lot = saved_validate
        for k in ("BROKER_MODE", "BINANCE_API_KEY", "BINANCE_API_SECRET"):
            os.environ.pop(k, None)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} paper: касание исполняет, отмена работает; live без стопа/тапа не уходит")


def _check_market_index_math(errors: list[str]) -> None:
    """Индекс рынка: compute даёт value 0–100 и три компонента."""
    print("\n— Проверяю индекс рынка (формула) …")
    before = len(errors)
    metrics = [
        {"price": 110, "ema50": 100, "rsi": 60, "vol_24h": 150, "avg_vol_20": 100},
        {"price": 90, "ema50": 100, "rsi": 45, "vol_24h": 80, "avg_vol_20": 100},
        {"price": 120, "ema50": 100, "rsi": 70, "vol_24h": 200, "avg_vol_20": 100},
    ]
    res = mi_compute(metrics)
    if not (isinstance(res["value"], int) and 0 <= res["value"] <= 100):
        errors.append(f"market_index: value вне [0,100] ({res['value']})")
    comp = res.get("components", {})
    for key in ("breadth", "momentum", "volume"):
        if key not in comp:
            errors.append(f"market_index: нет компонента '{key}'")
    if not str(res.get("label", "")).strip():
        errors.append("market_index: нет метки режима")
    if len(errors) == before:
        print(f"  {OK} value={res['value']} ({res['label']}); компоненты {comp}")


def _check_scan_scoring(errors: list[str]) -> None:
    """Скоринг сетапа: score находки равен сумме factors."""
    print("\n— Проверяю скоринг сканера …")
    before = len(errors)
    m = {"side": "long", "price": 100, "ema20": 99, "ema50": 97, "ema200": 90,
         "vol_ratio": 1.6, "rsi": 55, "atr": 2.0, "support": 96,
         "resistance": 108, "structure": "bull flag"}
    score, factors = score_setup(m)
    if score != sum(f["points"] for f in factors):
        errors.append(f"scan: score ({score}) != сумме factors")
    if not (0 <= score <= 100):
        errors.append(f"scan: score вне [0,100] ({score})")
    for f in factors:
        if f["points"] > f["max"]:
            errors.append(f"scan: фактор {f['name']} превысил максимум")
    if len(errors) == before:
        print(f"  {OK} score={score} = сумме factors ({[f['points'] for f in factors]})")


async def _check_new_apis(errors: list[str]) -> None:
    """Кэш: /api/market_index и /api/scan — warming до расчёта, затем мгновенно (<1с) с updated_at."""
    print("\n— Проверяю кэш /api/market_index и /api/scan …")
    import time as _t
    from aiohttp.test_utils import TestClient, TestServer
    before = len(errors)

    async def fake_index(top_n=30):
        return {"value": 60, "label": "Уверенность",
                "components": {"breadth": 24.0, "momentum": 18.0, "volume": 18.0},
                "updated_at": "2026-01-01T00:00:00+00:00", "pairs": 30}

    async def fake_scan(timeframe="1h", *a, **k):
        # scan_all: вся вселенная (здесь — мок из одной пары)
        return [{"symbol": "BTCUSDT", "side": "long", "score": 70,
                 "factors": [{"name": "Тренд", "points": 30, "max": 30}],
                 "patterns": ["x"], "structure": "bull flag", "breakout": True,
                 "change_24h": 3.0, "price": 80000, "rsi": 55, "vol_ratio": 1.6}]

    async def fake_brief(top=3):
        return {"generated_at": "2026-01-01T00:00:00+00:00", "timeframe": "1h",
                "market_summary": "наблюдается 1 ситуаций", "scanned": 1,
                "news": [], "ideas": [], "filtered_out": []}

    saved = (miniapp_server.market_index, miniapp_server.scan_all,
             miniapp_server.build_brief, miniapp_server.AUTO_REFRESH)
    saved_cache = (dict(miniapp_server._INDEX_CACHE), dict(miniapp_server._SCAN_CACHE),
                   dict(miniapp_server._BRIEF_CACHE))
    miniapp_server.market_index = fake_index
    miniapp_server.scan_all = fake_scan
    miniapp_server.build_brief = fake_brief
    miniapp_server.AUTO_REFRESH = False
    miniapp_server._INDEX_CACHE.update({"data": None, "updated_at": None})
    miniapp_server._SCAN_CACHE.update({"data": None, "updated_at": None})
    miniapp_server._BRIEF_CACHE.update({"data": None, "updated_at": None})

    client = None
    try:
        client = TestClient(TestServer(miniapp_server.create_app()))
        await client.start_server()

        # 1) До расчёта — warming.
        w = await (await client.get("/api/market_index")).json()
        if not (w.get("ok") and w.get("warming")):
            errors.append(f"api: market_index нет warming до расчёта ({w})")
        ws = await (await client.get("/api/scan")).json()
        if not (ws.get("ok") and ws.get("warming")):
            errors.append("api: scan нет warming до расчёта")
        wb = await (await client.get("/api/brief")).json()
        if not (wb.get("ok") and wb.get("warming")):
            errors.append("api: brief нет warming до расчёта")

        # 2) Фоновый расчёт.
        await miniapp_server.refresh_now()

        # 3) После — мгновенная отдача кэша с updated_at, замер времени.
        t0 = _t.monotonic()
        r = await client.get("/api/market_index")
        dt = _t.monotonic() - t0
        d = await r.json()
        if r.status != 200 or not d.get("ok") or "index" not in d:
            errors.append(f"api: market_index не отдал кэш ({d})")
        else:
            if not (0 <= d["index"]["value"] <= 100):
                errors.append("api: market_index value вне [0,100]")
            if not d.get("updated_at"):
                errors.append("api: market_index без updated_at")
            if any(k not in d["index"]["components"] for k in ("breadth", "momentum", "volume")):
                errors.append("api: market_index без трёх компонентов")
        if dt > 1.0:
            errors.append(f"api: market_index дольше 1с ({dt:.2f}s)")

        t1 = _t.monotonic()
        r2 = await client.get("/api/scan")
        dt2 = _t.monotonic() - t1
        d2 = await r2.json()
        if r2.status != 200 or not d2.get("ok") or "findings" not in d2:
            errors.append(f"api: scan не отдал кэш ({d2})")
        if not d2.get("updated_at"):
            errors.append("api: scan без updated_at")
        if dt2 > 1.0:
            errors.append(f"api: scan дольше 1с ({dt2:.2f}s)")

        t2 = _t.monotonic()
        r3 = await client.get("/api/brief")
        dt3 = _t.monotonic() - t2
        d3 = await r3.json()
        if r3.status != 200 or not d3.get("ok") or "brief" not in d3:
            errors.append(f"api: brief не отдал кэш ({d3})")
        if not d3.get("updated_at"):
            errors.append("api: brief без updated_at")
        if dt3 > 1.0:
            errors.append(f"api: brief дольше 1с ({dt3:.2f}s)")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"api: сервер упал — {exc!r}")
    finally:
        if client is not None:
            await client.close()
        (miniapp_server.market_index, miniapp_server.scan_all,
         miniapp_server.build_brief, miniapp_server.AUTO_REFRESH) = saved
        miniapp_server._INDEX_CACHE.update(saved_cache[0])
        miniapp_server._SCAN_CACHE.update(saved_cache[1])
        miniapp_server._BRIEF_CACHE.update(saved_cache[2])
    if len(errors) == before:
        print(f"  {OK} warming до расчёта; после — кэш <1с с updated_at (index/scan/brief)")


async def _check_detail_apis(errors: list[str]) -> None:
    """Новые эндпоинты (entry/exit/budget/risk/skeptic/alerts/klines) — 200 и <2с."""
    print("\n— Проверяю детальные /api/* (entry/exit/budget/risk/skeptic/alerts/klines) …")
    import time as _t
    from aiohttp.test_utils import TestClient, TestServer
    before = len(errors)

    async def f_entry(symbol, tf, side):
        return {"score": 60, "factors": [{"label": "RSI 55 — нейтрально", "points": 0}],
                "summary": "нейтрально", "symbol": symbol, "side": side}

    async def f_exit(symbol, tf, side, entry, mult=1.5):
        risk = entry * 0.02 * (mult / 1.5)  # уровни зависят от множителя ATR
        return {"entry": entry, "stop": entry - risk, "take1": entry + risk * 1.5,
                "take2": entry + risk * 2.0, "rr1": 1.5, "rr2": 2.0, "atr_mult": mult,
                "atr": 100.0, "risk": risk, "side": side, "symbol": symbol}

    def f_calc(bal, risk, entry, stop):
        return {"risk_usdt": bal * risk / 100, "qty": 0.1,
                "position_usdt": entry * 0.1, "leverage": 1.0}

    async def f_skeptic(symbol, side, entry, stop, take):
        checks = [{"name": n, "status": "PASS", "detail": "ok"} for n in
                  ("RSI против направления", "Стоп vs волатильность", "Уровни против",
                   "Участие объёма", "Тренд против")]
        return {"checks": checks, "passed": 5, "total": 5, "weak_points": [],
                "summary": "слабых мест нет"}

    def f_alerts(uid):
        return [{"id": 1, "symbol": "BTCUSDT", "condition_type": "price_above",
                 "threshold": 81000}]

    async def f_klines(symbol, tf, limit=60):
        return [[i, 100, 101, 99, 100, 10, i, 0, 0, 0, 0, 0] for i in range(limit)]

    async def f_ticker(symbol):
        return {"lastPrice": "80000", "priceChangePercent": "1.0"}

    async def f_ta(symbol, tf="1h"):
        return {"symbol": symbol, "timeframe": tf, "price": 80000.0,
                "trend": "восходящий", "ema": {"ema20": 79, "ema50": 78, "ema200": 70},
                "rsi": 55.0, "rsi_state": "нейтрально", "atr": 100.0, "atr_pct": 1.2,
                "volatility_state": "умеренная", "volume_state": "средний",
                "support": 78000.0, "resistance": 85000.0}

    async def f_news_sym(symbol, limit=6):
        return [{"title": "BTC news", "source": "CoinDesk",
                 "time": "2026-01-01T00:00:00+00:00", "url": "https://x/1"}]

    async def f_news_all(limit=6):
        return [{"title": "Market", "source": "Cointelegraph",
                 "time": "2026-01-01T00:00:00+00:00", "url": "https://x/2"}]

    async def f_tm(symbol, tf, side, entry, stop, target):
        return {"mc": {"target_first_pct": 30.0, "stop_first_pct": 45.0,
                       "neither_pct": 25.0, "green_pct": 48.0, "median_close": entry,
                       "p5_close": entry * 0.95, "p95_close": entry * 1.05, "avg_r": -0.1,
                       "rr": 1.5, "verdict": "Склоняется к стопу: ...", "notes": [],
                       "replays": 10000, "seed": 19, "horizon_bars": 288, "days": 60,
                       "fees_note": "Комиссии и проскальзывание НЕ учтены."},
                "history": {"ok": True, "trades": 10, "wins": 6, "losses": 4,
                            "neither": 0, "avg_R": 0.3, "candles_analyzed": 5000},
                "seed": 19}

    def f_open(uid, symbol, side, qty, price, stop=None, take=None):
        return {"id": 1, "symbol": symbol, "side": side, "qty": qty,
                "entry_price": price, "stop": stop, "take": take, "status": "open"}

    saved = {n: getattr(miniapp_server, n) for n in
             ("score_entry", "plan_exit", "calc_position", "skeptic",
              "list_alerts", "get_klines", "get_ticker_24h", "analyze",
              "get_news_for_symbol", "get_crypto_news", "time_machine",
              "open_position", "AUTO_REFRESH")}
    miniapp_server.score_entry = f_entry
    miniapp_server.plan_exit = f_exit
    miniapp_server.calc_position = f_calc
    miniapp_server.skeptic = f_skeptic
    miniapp_server.list_alerts = f_alerts
    miniapp_server.get_klines = f_klines
    miniapp_server.get_ticker_24h = f_ticker
    miniapp_server.analyze = f_ta
    miniapp_server.get_news_for_symbol = f_news_sym
    miniapp_server.get_crypto_news = f_news_all
    miniapp_server.time_machine = f_tm
    miniapp_server.open_position = f_open
    miniapp_server.AUTO_REFRESH = False

    client = None
    try:
        client = TestClient(TestServer(miniapp_server.create_app()))
        await client.start_server()
        await _login(client, 1)
        eps = [
            "/api/entry?symbol=BTCUSDT&side=long",
            "/api/exit?symbol=BTCUSDT&side=long&entry=80000",
            "/api/exit?symbol=BTCUSDT&side=long&entry=80000&mult=1.0",
            "/api/ta?symbol=BTCUSDT&tf=4h",
            "/api/budget?balance=10000&risk=1&entry=80000&stop=78000",
            "/api/risk?symbol=BTCUSDT&side=long&entry=80000",
            "/api/skeptic?symbol=BTCUSDT&side=long&entry=80000",
            "/api/alerts/1",
            "/api/klines?symbol=BTCUSDT&tf=1h",
            "/api/config",
            "/api/timemachine?symbol=BTCUSDT&side=long&tf=1h&entry=80000&stop=78000&target=83000",
        ]
        for ep in eps:
            t0 = _t.monotonic()
            r = await client.get(ep)
            dt = _t.monotonic() - t0
            d = await r.json()
            if r.status != 200 or not d.get("ok"):
                errors.append(f"api {ep}: не 200/ok ({d})")
            if dt > 2.0:
                errors.append(f"api {ep}: дольше 2с ({dt:.2f}s)")

        # Новости: при отключённых лентах — 451 policy_disabled, без материалов, со ссылками на официальные сайты.
        if not news_status()["enabled"]:
            for ep in ("/api/news?symbol=BTCUSDT", "/api/news"):
                r = await client.get(ep)
                d = await r.json()
                if r.status != 451 or not d.get("policy_disabled") or d.get("news") or not d.get("links"):
                    errors.append(f"api {ep}: ожидался 451 policy_disabled без материалов ({r.status})")

        # Пресет выхода реально меняет уровни (mult 1.0 != 1.5).
        e15 = (await (await client.get(
            "/api/exit?symbol=BTCUSDT&side=long&entry=80000&mult=1.5")).json())["exit"]
        e10 = (await (await client.get(
            "/api/exit?symbol=BTCUSDT&side=long&entry=80000&mult=1.0")).json())["exit"]
        if abs(e15["stop"] - e10["stop"]) < 1e-9:
            errors.append("api: пресет выхода (mult) не меняет стоп")

        # Машина времени: Монте-Карло + история, доли в [0,100].
        tm = (await (await client.get(
            "/api/timemachine?symbol=BTCUSDT&side=long&tf=1h&entry=80000&stop=78000&target=83000"
        )).json()).get("timemachine", {})
        mc = tm.get("mc", {})
        if not (0 <= mc.get("target_first_pct", -1) <= 100) or "verdict" not in mc:
            errors.append("api: timemachine mc без корректных долей/вердикта")

        # Билет (paper): только от имени вошедшего, через Safety Engine, с CSRF-заголовком.
        from agents.safety_agent import engine as _se
        saved_fetcher = _se._default_fetcher
        _se._default_fetcher = _fresh_quote
        try:
            ticket = {"symbol": "BTCUSDT", "side": "long", "qty": 0.01,
                      "entry": 80000, "stop": 78000, "take": 83000}
            no_csrf = await client.post("/api/me/paper/open", json=ticket)
            if no_csrf.status != 403:
                errors.append(f"api: билет без CSRF-заголовка не отклонён ({no_csrf.status})")
            pr = await client.post("/api/me/paper/open", json=ticket,
                                   headers={"X-CP-Request": "1"})
            pd = await pr.json()
            if pr.status != 200 or not pd.get("ok") or "position" not in pd:
                errors.append(f"api: me/paper/open не создал позицию ({pd})")
            # Старый адрес — только свой id.
            pr2 = await client.post("/api/paper/2/open", json=ticket,
                                    headers={"X-CP-Request": "1"})
            if pr2.status != 403:
                errors.append(f"api: билет на чужой id не отклонён ({pr2.status})")
            # Без обязательных полей — честная ошибка, не падение.
            bad = await (await client.post("/api/me/paper/open", json={"symbol": "BTCUSDT"},
                                           headers={"X-CP-Request": "1"})).json()
            if bad.get("ok"):
                errors.append("api: paper/open принял билет без qty/entry")
        finally:
            _se._default_fetcher = saved_fetcher
    except Exception as exc:  # noqa: BLE001
        errors.append(f"api detail: сервер упал — {exc!r}")
    finally:
        if client is not None:
            await client.close()
        for n, v in saved.items():
            setattr(miniapp_server, n, v)
    if len(errors) == before:
        print(f"  {OK} детальные /api/* (+ta/config/mult) 200 и <2с; пресет выхода меняет уровни")


async def _check_best_setups(errors: list[str]) -> None:
    """Топ-идеи: фильтр (≥70 + скептик 5/5 + риск-гейт PASS) и /api/best (кэш, пустой)."""
    print("\n— Проверяю Топ-идеи (best_setups + /api/best) …")
    import time as _t
    from aiohttp.test_utils import TestClient, TestServer
    before = len(errors)

    async def f_scan(tf, n):
        return [{"symbol": "AAAUSDT", "price": 100.0, "rsi": 55, "structure": "breakout"},
                {"symbol": "BBBUSDT", "price": 50.0, "rsi": 40, "structure": "bull flag"},
                {"symbol": "CCCUSDT", "price": 200.0, "rsi": 65, "structure": None}]

    async def f_score(sym, tf, side):
        s = {"AAAUSDT": 75, "BBBUSDT": 50, "CCCUSDT": 80}[sym]
        return {"score": s if side == "long" else 20, "factors": [], "summary": ""}

    async def f_exit(sym, tf, side, price):
        return {"entry": price, "stop": price * 0.98, "take1": price * 1.03,
                "take2": price * 1.05, "rr1": 1.6, "rr2": 2.5, "atr_mult": 1.5}

    async def f_skeptic(sym, side, entry, stop, take):
        full = sym != "CCCUSDT"
        checks = [{"name": n, "status": "PASS"} for n in
                  ("RSI против направления", "Стоп vs волатильность", "Уровни против",
                   "Участие объёма", "Тренд против")]
        if not full:
            checks[0]["status"] = "FAIL"
        passed = sum(1 for c in checks if c["status"] == "PASS")
        return {"checks": checks, "passed": passed, "total": 5, "weak_points": [],
                "summary": "ok"}

    saved = (best_setups.scan, best_setups.score_entry, best_setups.plan_exit,
             best_setups.skeptic, best_setups.AUTO_REFRESH)
    saved_cache = dict(best_setups._CACHE)
    best_setups.scan = f_scan
    best_setups.score_entry = f_score
    best_setups.plan_exit = f_exit
    best_setups.skeptic = f_skeptic
    best_setups.AUTO_REFRESH = False

    client = None
    try:
        data = await best_setups.compute_best()
        pairs = [i["pair"] for i in data["ideas"]]
        if pairs != ["AAAUSDT"]:
            errors.append(f"best: фильтр пропустил не то ({pairs})")
        if data["ideas"] and data["ideas"][0]["risk_gate"] != "PASS":
            errors.append("best: риск-гейт не PASS у прошедшей идеи")

        best_setups._CACHE.update({"data": None, "updated_at": None})
        client = TestClient(TestServer(miniapp_server.create_app()))
        await client.start_server()

        w = await (await client.get("/api/best")).json()
        if not (w.get("ok") and w.get("warming")):
            errors.append(f"best: нет warming до расчёта ({w})")

        await best_setups.refresh_now()
        t0 = _t.monotonic()
        r = await client.get("/api/best")
        dt = _t.monotonic() - t0
        d = await r.json()
        if r.status != 200 or not d.get("ok") or "ideas" not in d:
            errors.append(f"best: /api/best не отдал кэш ({d})")
        if not d.get("updated_at"):
            errors.append("best: /api/best без updated_at")
        if dt > 2.0:
            errors.append(f"best: /api/best дольше 2с ({dt:.2f}s)")
        for it in d.get("ideas", []):
            if it["score"] < 70 or it["risk_gate"] != "PASS":
                errors.append("best: в /api/best идея ниже порога/без PASS")

        # Пустой список -> честный текст, а не выдумки.
        best_setups._CACHE.update({"data": {"ideas": [], "scanned": 3, "passed": 0,
                                            "updated_at": "2026-01-01T00:00:00+00:00"}})
        de = await (await client.get("/api/best")).json()
        if de.get("ideas") != [] or not de.get("empty_text"):
            errors.append(f"best: пустой список без честного текста ({de})")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"best: упал — {exc!r}")
    finally:
        if client is not None:
            await client.close()
        (best_setups.scan, best_setups.score_entry, best_setups.plan_exit,
         best_setups.skeptic, best_setups.AUTO_REFRESH) = saved
        best_setups._CACHE.update(saved_cache)

    if len(errors) == before:
        print(f"  {OK} фильтр (≥70 + скептик 5/5 + риск-гейт PASS); /api/best warming→кэш <2с; пустой — честный текст")


async def _check_timemachine(errors: list[str]) -> None:
    """Машина времени (Монте-Карло): доли ~100%, вердикт, повторяемость при seed — офлайн."""
    print("\n— Проверяю Машину времени (Монте-Карло, синтетика без сети) …")
    import math
    import agents.backtest_agent.engine as eng
    before = len(errors)

    base = 1_700_000_000_000
    bars = []
    for i in range(3000):
        mid = 100 + 3 * math.sin(i / 20.0)
        bars.append([base + i * 300_000, mid, mid + 1.2, mid - 1.2, mid, 10.0,
                     base + i * 300_000 + 299_999, 0, 0, 0, 0, 0])

    async def f_range(symbol, interval, total, concurrency=10):
        return bars[-total:] if total < len(bars) else bars

    async def f_hist(symbol, interval, total, batch=1000):
        return bars[-min(total, len(bars)):]

    saved = (eng.get_klines_range, eng.get_klines_history)
    eng.get_klines_range = f_range
    eng.get_klines_history = f_hist
    try:
        tm = await eng.time_machine("BTCUSDT", "1h", "long", 100.0, 98.0, 103.0)
        mc = tm["mc"]
        tot = mc["target_first_pct"] + mc["stop_first_pct"] + mc["neither_pct"]
        if abs(tot - 100.0) > 0.5:
            errors.append(f"timemachine: доли не сходятся к 100 ({tot})")
        for k in ("target_first_pct", "stop_first_pct", "neither_pct", "green_pct",
                  "median_close", "verdict", "seed", "fees_note"):
            if k not in mc:
                errors.append(f"timemachine: нет поля {k}")
        if "учтены" not in mc.get("fees_note", ""):
            errors.append("timemachine: нет оговорки про комиссии/проскальзывание")
        # «Зелёные» не включают пути, выбитые стопом: green ≤ тейк + ни-то-ни-другое.
        if mc["green_pct"] > mc["target_first_pct"] + mc["neither_pct"] + 0.15:
            errors.append("timemachine: green_pct учитывает пути, выбитые стопом")
        # Средний R: тейк = +R:R (здесь 1.5), стоп = -1 → R в [-1, 1.5].
        if not (-1.0 - 1e-9 <= mc.get("avg_r", 0) <= 1.5 + 1e-9):
            errors.append(f"timemachine: avg_r вне [-1, R:R] ({mc.get('avg_r')})")
        if not (tm.get("history") or {}).get("ok"):
            errors.append("timemachine: история (replay) не посчиталась")
        # Повторяемость: тот же seed → те же числа.
        tm2 = await eng.time_machine("BTCUSDT", "1h", "long", 100.0, 98.0, 103.0)
        if tm2["mc"]["target_first_pct"] != mc["target_first_pct"] \
                or tm2["mc"]["median_close"] != mc["median_close"]:
            errors.append("timemachine: результат не повторяется при одном seed")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"timemachine: упал — {exc!r}")
    finally:
        eng.get_klines_range, eng.get_klines_history = saved
    if len(errors) == before:
        print(f"  {OK} Монте-Карло: доли ~100%, вердикт, комиссии оговорены, повторяемость")


def _check_index_html(errors: list[str]) -> None:
    """index.html: конвейер — 3 раздела + сетап ①–⑧, Lightweight Charts, WS, честность."""
    print("\n— Проверяю index.html (конвейер: 3 раздела + сетап ①–⑧) …")
    before = len(errors)
    root = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(root, "miniapp", "index.html"), encoding="utf-8") as fh:
        html = fh.read()

    # Четыре экрана: Сканер (главная), Сетап, Портфель, Алерты.
    screens = html.count('class="screen')
    if screens != 4:
        errors.append(f"index.html: экранов {screens}, ожидалось 4 (сканер/сетап/портфель/алерты)")
    for sid in ('id="s-scanner"', 'id="s-setup"', 'id="s-portfolio"', 'id="s-alerts"'):
        if sid not in html:
            errors.append(f"index.html: нет экрана {sid}")
    # Навигация ровно из трёх пунктов.
    if html.count('class="nav-item') != 3:
        errors.append("index.html: в сайдбаре должно быть ровно 3 пункта навигации")
    # Убранные отдельные разделы не должны быть экранами.
    for gone in ('id="s-best"', 'id="s-overview"', 'id="s-ta"', 'id="s-coordinator"',
                 'id="s-whale"', 'id="s-budget"', 'id="s-risk"'):
        if gone in html:
            errors.append(f"index.html: лишний экран остался — {gone}")
    # Восемь шагов конвейера.
    for st in ('step-chart', 'step-news', 'step-entry', 'step-exit',
               'step-tm', 'step-budget', 'step-risk', 'step-ticket'):
        if st not in html:
            errors.append(f"index.html: нет шага сетапа {st}")
    for mark in ('①', '④', '⑧'):
        if mark not in html:
            errors.append(f"index.html: нет маркера шага {mark}")
    # График — локальный Lightweight Charts, не встроенный виджет TradingView.
    if "vendor/lightweight-charts" not in html:
        errors.append("index.html: не подключён локальный Lightweight Charts")
    if "LightweightCharts" not in html:
        errors.append("index.html: нет вызова LightweightCharts")
    # Реальное время — WebSocket Binance.
    if "wss://stream.binance.com" not in html:
        errors.append("index.html: нет WebSocket Binance для живых данных")
    # Из США stream.binance.com отдаёт 451 — первым должен идти market-data mirror.
    if "wss://data-stream.binance.vision" not in html:
        errors.append("index.html: нет WS-зеркала data-stream.binance.vision (США)")
    # Source Policy: браузер подключается к Binance WS только если показ разрешён (/api/config → market_data).
    if "if(!CFG.market_display)" not in html.replace(" ", "") or "policy-banner" not in html:
        errors.append("index.html: WebSocket Binance не закрыт условием CFG.market_display (Source Policy)")
    if "кэш (без live)" not in html:
        errors.append("index.html: нет честной метки «кэш (без live)» при недоступном WS")
    # Клик по строке сканера ведёт в сетап; билет открывается только по подтверждению.
    if "openSetup(" not in html:
        errors.append("index.html: клик по строке сканера не открывает сетап")
    if "confirmTicket(" not in html or "/open" not in html:
        errors.append("index.html: нет подтверждения билета (paper)")

    forbidden_nums = ["67,428", "67428", "2,654", "164.82", "164,82",
                      "67,000", "67000", "66,912", "65,873", "62,418"]
    for num in forbidden_nums:
        if num in html:
            errors.append(f"index.html: захардкоженное число из мокапа «{num}»")

    if "Не финансовый совет. Наблюдения, не рекомендации" not in html:
        errors.append("index.html: нет футер-дисклеймера")
    if "Скоринг — совпадение с формальными правилами" not in html:
        errors.append("index.html: нет оговорки про скоринг (качество, не вероятность)")
    if len(errors) == before:
        print(f"  {OK} 3 раздела + сетап ①–⑧, Lightweight Charts, WebSocket, честность на месте")


async def _check_paper_limit_no_network(errors: list[str]) -> None:
    """Регресс: paper-лимитки выставляются/исполняются БЕЗ обращения к exchangeInfo."""
    print("\n— Проверяю paper-лимитки без сети (регресс LOT_SIZE) …")
    before = len(errors)
    tmp_dir = tempfile.mkdtemp(prefix="papernet_selftest_")
    uid = 111
    for k in ("BROKER_MODE", "BINANCE_API_KEY", "BINANCE_API_SECRET"):
        os.environ.pop(k, None)

    saved_ticker = broker.get_reference_price
    saved_lot = broker._get_lot_size
    saved_validate = broker._validate_lot

    async def boom(*a, **k):
        raise AssertionError("СЕТЕВОЙ ВЫЗОВ exchangeInfo В PAPER!")

    async def fake_ticker(symbol):
        return 80000.0

    async def price_at(val):
        async def f(symbol):
            return val
        return f

    try:
        _use_db(f"{tmp_dir}/pn.db")
        broker.get_reference_price = fake_ticker
        from agents.safety_agent import engine as _se
        _saved_fetcher = _se._default_fetcher
        _se._default_fetcher = _fresh_quote
        # Любой заход в exchangeInfo/LOT_SIZE в paper → провал теста.
        broker._get_lot_size = boom
        broker._validate_lot = boom
        broker.set_mode("paper", actor_id=SELFTEST_OWNER)

        # buylimit paper — должен выставиться без сети.
        rb = await broker.place_limit_order(uid, "BTCUSDT", "buy", 0.01, 78000, 76000, 82000)
        if rb["status"] != "placed":
            errors.append(f"paper buylimit не выставлен ({rb})")

        # открыть лонг (маркет), чтобы было что продать selllimit'ом.
        await broker.place_order(uid, "BTCUSDT", "buy", 0.02, 79000, 82000)
        # selllimit paper — тоже без сети.
        rs = await broker.place_limit_order(uid, "BTCUSDT", "sell", 0.01, 85000, 86000, 84000)
        if rs["status"] != "placed":
            errors.append(f"paper selllimit не выставлен ({rs})")

        # исполнение по касанию (цена ≤ лимита buy 78000).
        ev = await run_limit_check(fetcher=await price_at(77000.0))
        if not any(e["orderId"] == rb["orderId"] for e in ev):
            errors.append("paper buylimit не исполнился по касанию")
        if not portfolio(uid)["positions"]:
            errors.append("paper: после исполнения нет позиции")
    except AssertionError as exc:
        errors.append(f"paper: {exc}")
    finally:
        try:
            _se._default_fetcher = _saved_fetcher
        except NameError:
            pass
        broker.get_reference_price = saved_ticker
        broker._get_lot_size = saved_lot
        broker._validate_lot = saved_validate
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} buylimit/selllimit в paper без сети; исполнение по касанию работает")


def _check_autopush(errors: list[str]) -> None:
    """Автопуш: сильная идея пушится; score<75/риск-гейт FAIL/дубль/тихий час — нет."""
    print("\n— Проверяю автопуш наблюдений …")
    before = len(errors)
    tmp_dir = tempfile.mkdtemp(prefix="push_selftest_")
    uid = 111
    # 15:00 UTC = 10:00 NY (не тихий час); 08:00 UTC = 03:00 NY (тихий час).
    day = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc)
    night = datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)

    brief = {
        "ideas": [
            {"symbol": "BTCUSDT", "side": "long", "setup_score": 82,
             "setup_factors": [{"name": "Тренд", "points": 30},
                               {"name": "Объём", "points": 25},
                               {"name": "RSI-зона", "points": 20}],
             "entry": 67400, "stop": 65258, "take1": 70618, "take2": 72264,
             "skeptic_passed": 5, "skeptic_total": 5, "weak_points": []},
            {"symbol": "ETHUSDT", "side": "long", "setup_score": 50,  # score < 75
             "setup_factors": [], "entry": 2600, "stop": 2500, "take1": 2800,
             "take2": 2900, "skeptic_passed": 5, "skeptic_total": 5, "weak_points": []},
            {"symbol": "SOLUSDT", "side": "long", "setup_score": 90,  # скептик FAIL
             "setup_factors": [], "entry": 160, "stop": 150, "take1": 175,
             "take2": 180, "skeptic_passed": 3, "skeptic_total": 5, "weak_points": ["a", "b"]},
        ],
        "filtered_out": [{"symbol": "XRPUSDT", "reason": "риск-гейт: стоп/RSI"}],
    }
    try:
        autopush.set_db_path(f"{tmp_dir}/push.db")

        # Позитив + негативы (score<75, скептик FAIL, риск-гейт FAIL) днём.
        pushes = evaluate_push(brief, uid, day)
        syms = [p["symbol"] for p in pushes]
        if syms != ["BTCUSDT"]:
            errors.append(f"autopush: ожидался пуш только BTCUSDT, получено {syms}")
        if "ETHUSDT" in syms:
            errors.append("autopush: пуш при score<75")
        if "SOLUSDT" in syms:
            errors.append("autopush: пуш при скептик FAIL")
        if "XRPUSDT" in syms:
            errors.append("autopush: пуш при риск-гейт FAIL (из filtered_out)")

        # Негатив: дубль пара+сторона в окне 12ч — второго пуша нет.
        again = evaluate_push(brief, uid, day)
        if any(p["symbol"] == "BTCUSDT" for p in again):
            errors.append("autopush: дубль пары в окне 12ч не отфильтрован")

        # Негатив: тихий час (03:00 NY) — пушей нет (другой пользователь, чтобы не мешал дубль).
        if evaluate_push(brief, 222, night):
            errors.append("autopush: пуш в тихий час 00:00–07:00 NY")

        # Текст пуша нейтральный, без запрещённых слов.
        msg = format_push(brief["ideas"][0])
        _check_forbidden(msg, "autopush", errors)
        if "Наблюдение, не рекомендация" not in msg or "Баллы правил 82/100" not in msg:
            errors.append("autopush: формат пуша неполный")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} сильная идея пушится; score<75/скептик FAIL/риск-гейт/дубль/тихий час — нет")
        print("  ----- превью пуша -----")
        for line in format_push(brief["ideas"][0]).splitlines():
            print(f"  {line}")
        print("  -----------------------")


async def _check_autopush_source(errors: list[str]) -> None:
    """Автопуш из кэша best_setups: score≥75 пушится, 72 — нет, дубль блок, warming — пропуск."""
    print("\n— Проверяю источник автопуша (best_setups) …")
    before = len(errors)
    tmp_dir = tempfile.mkdtemp(prefix="pushsrc_selftest_")
    uid, uid2 = 111, 333
    day = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc)  # 10:00 NY, не тихий час
    saved_cache = dict(best_setups._CACHE)

    def _idea(pair, score):
        return {"pair": pair, "side": "long", "score": score,
                "factors": [{"label": "RSI 55 — нейтрально", "points": 10}],
                "entry": 67400, "stop": 65258, "take1": 70618, "take2": 72264,
                "rr1": 1.5, "rr2": 2.0, "skeptic": {"passed": 5, "total": 5, "verdict": "ok"},
                "risk_gate": "PASS", "rsi": 55, "pattern": "breakout"}

    cache_data = {"ideas": [_idea("BTCUSDT", 80), _idea("ETHUSDT", 72)],
                  "scanned": 2, "passed": 1,
                  "updated_at": "2026-01-15T14:59:00+00:00"}
    try:
        autopush.set_db_path(f"{tmp_dir}/push.db")
        autopush.set_autopush(uid, active=True, interval_h=1)

        # score 80 пушится, 72 (ниже 75) — нет.
        events = await autopush.run_push_cycle(now=day, cache=cache_data)
        syms = [e["idea"]["symbol"] for e in events]
        if syms != ["BTCUSDT"]:
            errors.append(f"autopush-src: ожидался пуш только BTCUSDT, получено {syms}")

        # Дубль пара+сторона в окне 12ч — второго пуша нет.
        again = await autopush.run_push_cycle(now=day, cache=cache_data)
        if any(e["idea"]["symbol"] == "BTCUSDT" for e in again):
            errors.append("autopush-src: дубль пары в окне 12ч не отфильтрован")

        # Текст пуша из идеи best_setups собирается корректно (формат не тронут).
        if events:
            msg = format_push(events[0]["idea"])
            _check_forbidden(msg, "autopush-src", errors)
            if "Баллы правил 80/100" not in msg:
                errors.append(f"autopush-src: формат пуша неполный ({msg!r})")

        # Warming: кэш пуст — цикл пропускается, подписчик остаётся due (не помечен).
        autopush.set_autopush(uid2, active=True, interval_h=1)
        best_setups._CACHE.update({"data": None, "updated_at": None})
        warm = await autopush.run_push_cycle(now=day)   # читает пустой глобальный кэш
        if warm:
            errors.append(f"autopush-src: на warming были пуши ({warm})")
        if uid2 not in autopush.due_subscriptions(day):
            errors.append("autopush-src: на warming подписчик ошибочно помечен (не остался due)")

        # source_status отражает источник и время пересчёта.
        best_setups._CACHE.update({"data": cache_data, "updated_at": cache_data["updated_at"]})
        st = autopush.source_status()
        if st["source"] != "best_setups" or not st["updated_at"] or st["count"] != 2:
            errors.append(f"autopush-src: source_status неполный ({st})")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"autopush-src: упал — {exc!r}")
    finally:
        best_setups._CACHE.update(saved_cache)
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if len(errors) == before:
        print(f"  {OK} из best_setups: score≥75 пуш, 72 нет, дубль блок, warming пропуск, status ок")


async def _run() -> int:
    pairs = [("BTCUSDT", "1h"), ("ETHUSDT", "1h")]
    errors: list[str] = []
    # В тестах фоновый пересчёт кэша не нужен (управляем вручную).
    miniapp_server.AUTO_REFRESH = False
    best_setups.AUTO_REFRESH = False

    for symbol, timeframe in pairs:
        print(f"\n— Проверяю {symbol} ({timeframe}) …")
        try:
            result = await analyze(symbol, timeframe)
        except DataAgentError as exc:
            errors.append(f"{symbol}/{timeframe}: данные недоступны — {exc}")
            print(f"  {FAIL} не удалось получить данные: {exc}")
            continue

        before = len(errors)
        _check_result(result, errors)
        message = _check_message(result, errors)

        if len(errors) == before:
            print(f"  {OK} индикаторы посчитаны, сообщение сформировано")
            print("  ----- превью ответа -----")
            for line in message.splitlines():
                print(f"  {line}")
            print("  --------------------------")

    await _check_backtest(errors)
    await _check_scan(errors)
    await _check_news(errors)
    await _check_entry(errors)
    await _check_exit(errors)
    _check_size(errors)
    _check_risk(errors)
    _check_journal(errors)
    await _check_alerts(errors)
    await _check_paper(errors)
    _check_whales(errors)
    _check_skeptic(errors)
    await _check_coordinator(errors)
    _check_charts(errors)
    await _check_miniapp(errors)
    await _check_deploy(errors)
    await _check_broker(errors)
    await _check_limit_orders(errors)
    await _check_paper_limit_no_network(errors)
    _check_market_index_math(errors)
    _check_scan_scoring(errors)
    await _check_new_apis(errors)
    await _check_detail_apis(errors)
    await _check_best_setups(errors)
    await _check_timemachine(errors)
    _check_index_html(errors)
    _check_autopush(errors)
    await _check_autopush_source(errors)

    print()
    if errors:
        print(f"{FAIL} Проверки НЕ пройдены ({len(errors)}):")
        for err in errors:
            print(f"   - {err}")
        return 1

    print(f"{OK} Все проверки зелёные.")
    return 0


#: Selftest — диагностика оператора (вывод только в консоль, пользователям ничего не показывается).
#: Чтобы проверить старую функциональность, временно разрешаются все виды использования, но ТОЛЬКО через
#: публичное зеркало data-api.binance.vision и только спот (основной API и фьючерсы не запрашиваются).
_SELFTEST_POLICY = data_policy.Policy(
    source="binance", status="approved", permissions=frozenset(data_policy.PURPOSES),
    hosts=("https://data-api.binance.vision",), basis="selftest: диагностика оператора", reviewed="selftest")


def _check_source_policy() -> list[str]:
    """Боевая политика (вне подмены selftest): показ и эталон Binance запрещены, исследование разрешено."""
    errs = []
    if data_policy.display_allowed():
        errs.append("Source Policy: показ данных Binance разрешён, а решение владельца — запрещён")
    if data_policy.reference_allowed():
        errs.append("Source Policy: эталонная цена Binance разрешена, а решение владельца — запрещена")
    if not data_policy.allowed("binance", "research", host="https://data-api.binance.vision"):
        errs.append("Source Policy: исследование через data-api.binance.vision должно быть разрешено")
    if data_policy.allowed("binance", "research", host="https://api.binance.com"):
        errs.append("Source Policy: основной api.binance.com не должен быть разрешён")
    for src in ("coindesk", "cointelegraph"):
        if data_policy.news_allowed(src):
            errs.append(f"Source Policy: новостная лента {src} включена без подтверждённых прав")
    print(("✅" if not errs else "❌") + " Source Policy: показ и эталон отключены, исследование — только data-api, "
          "новостные ленты отключены")
    return errs


def main() -> None:
    policy_errors = _check_source_policy()
    # Живые запросы selftest — диагностика оператора (Source Policy: diagnostic): результаты видит только
    # оператор в терминале, не хранятся и не показываются пользователям.
    from market_data import source_policy
    try:
        with data_policy.override(_SELFTEST_POLICY), source_policy.purpose("diagnostic"):
            code = asyncio.run(_run())
    except KeyboardInterrupt:
        code = 1
    if policy_errors:
        for err in policy_errors:
            print(f"   - {err}")
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
