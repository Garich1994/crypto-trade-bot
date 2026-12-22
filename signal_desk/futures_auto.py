"""Автоторговля агентов на виртуальных фьючерсах (демосчёт). Заявки брокеру не отправляются.

Источник — сохранённые сценарии монет, LONG и SHORT: 5M, 15M, 4H и 1D — разбор после каждой закрытой свечи по данным
фьючерсного контура (signal_desk.fast_scan: Kraken, резерв Alpaca). Какие монеты торгуются — в настройках: все монеты
обхода (Топ-N Kraken по обороту, signal_desk.kraken_universe; по умолчанию) или выбранные из 10 основных. По данным
резерва (котировка или разбор не из основного источника) новые сделки не открываются. Таймфреймы — в настройках.
Пока обход таймфрейма не закончен, его сценарии ждут. Затем сценарии проверяются в порядке качества: меньший спред,
больший оборот Kraken за 24 часа, лучший R:R после комиссий — свободные места достаются лучшим, а не первым по списку.
Ключ сценария — монета+ТФ+направление+время закрытия свечи (last_close_ms). Один сценарий исполняется не более
одного раза за свечу, поэтому после стопа повторный вход по той же свече невозможен. Сценарий старше окна свежести
(5M — 7 мин, 15M — 21 мин: разбор приходит через 1–4 мин после закрытия свечи; 4H — 4 ч, 1D — 24 ч) не исполняется. R:R после комиссий фьючерсного профиля ниже MIN_NET_RR не открывается.
Стоп берётся из сценария, цель — по выбранному R:R (1:2 или 1:3) от фактической цены входа. Стоп шире предела своего
ТФ не открывается: цель 1:3 при широком стопе нереалистична. Размер — маржа ($ или % депозита) или фиксированный риск:
объём = риск / ширина стопа, тогда стоп — ровно −1R в долларах (плюс комиссии). Объём не больше лимита позиции
Risk Manager; если лимит меньше, риск сделки уменьшается и это пишется в журнал. Плечо из настроек — максимальное:
если ликвидация ближе 1,5 расстояния до стопа, плечо снижается до безопасного. Открытая сделка получает карточку
решения (decision_card); карточки отправляются владельцу в Telegram, если это включено, по одной на сценарий,
с шапкой «лимитная заявка» или «позиция открыта». Затем по каждой такой карточке — короткие уведомления о судьбе
заявки и сделки (исполнена, истекла или отменена, закрыта по цели, стопу и т. д.), каждое один раз.
Одна активная позиция на монету. Лимиты Risk Manager проверяет симулятор при открытии, закрытие никогда не блокируется.
Статистика хранится отдельно: позиции с source='agent', журнал попыток — futures_auto_log.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from collections import Counter

from signal_desk import decision_card as DC
from signal_desk import futures as F
from signal_desk import kraken_universe as KU
from signal_desk import risk as RK

log = logging.getLogger(__name__)
SOURCE = "agent"
TFS = ("5m", "15m", "4h", "1d")       # порядок — порядок проверки: короткий сценарий живёт меньше
DEFAULT_TFS = TFS[1:]                 # 5M включается в настройках
HOUR_MS = 3_600_000
# Свежесть сценария: сценарий актуален, пока его свеча — последняя закрытая на своём ТФ.
TF_MS = {"5m": 5 * 60_000, "15m": 15 * 60_000, "1h": HOUR_MS, "4h": 4 * HOUR_MS, "1d": 24 * HOUR_MS}
#: окно свежести: 15M — 21 мин (0,35 ч), иначе скан, пришедший через 1–3 мин после закрытия, ложно считался устаревшим
FRESH_MS = {**TF_MS, "5m": 7 * 60_000, "15m": 21 * 60_000}   # 5M — 7 мин: последние монеты обхода тоже успевают
RETRY_PREFIX = "временный отказ, повтор позже: "   # начало записи журнала о временном отказе
MAX_SPREAD_TO_STOP = 0.25          # спред больше четверти расстояния до стопа — сделка не открывается
LIMIT_CANDLES = 4                  # лимитная заявка живёт не дольше 4 свечей сценария (5M — 20 мин) и таймаута настроек
MIN_NET_RR = 1.0                   # R:R после комиссий фьючерсного профиля ниже этого — не открываем
SETUP_SIDE = {"LONG SETUP": "long", "SHORT SETUP": "short"}
KEY_ON = "futures_auto"
KEY_LEV, KEY_MODE, KEY_SIZE, KEY_ENTRY = ("futures_auto_leverage", "futures_auto_size_mode",
                                          "futures_auto_size", "futures_auto_entry")
KEY_TFS = "futures_auto_tfs"
KEY_RR, KEY_STOP_MAX = "futures_auto_rr", "futures_auto_stop_max"
KEY_TG = "futures_auto_tg"
KEY_COINS = "futures_auto_coins"
KEY_UNIVERSE = "futures_auto_universe"
UNIVERSES = ("top", "list")   # все монеты обхода Kraken или выбранные из 10 основных
MARKS_KEEP_MS = 7 * 24 * HOUR_MS   # отметки «сценарий обработан» старше недели не нужны: сценарий живёт не дольше суток
LIQ_GAP = 1.5             # ликвидация не ближе 1,5 расстояния до стопа, иначе плечо снижается
TG_WINDOW_MS = 15 * 60_000  # карточка уходит в Telegram только в первые 15 минут: без пачки старых после сбоя
CARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS futures_cards (
    scenario TEXT PRIMARY KEY, position_id TEXT NOT NULL, created_at_ms INTEGER NOT NULL, card TEXT NOT NULL,
    tg_at_ms INTEGER);
"""
CARD_COLS = ("fill_tg_ms", "end_tg_ms")   # когда ушли уведомления «заявка исполнена» и «заявка отменена / закрыто"
RR_CHOICES = (2, 3)
SIZE_MODES = ("usd", "pct", "risk_usd", "risk_pct")
RISK_MODES = ("risk_usd", "risk_pct")
PLACES_5M = 3                      # мест за 5M из общего числа позиций (решение владельца, 22.12.2026)
STOP_MAX_DEFAULT = {"5m": 1.2, "15m": 2.2, "4h": 3.0, "1d": 5.0}   # предел ширины стопа, % цены входа
STOP_MAX_CEIL = 20.0
MAX_RISK_PCT = RK.DAILY_LOSS_USD / F.START_CAPITAL_USD * 100   # риск сделки не больше дневного лимита убытка
KEY_MIG = "fut_auto_key_v2"         # метка миграции на ключ по свече: до неё текущие сценарии помечаются обработанными
DEFAULTS = {"leverage": 1, "size_mode": "usd", "size": 10.0, "entry": "market", "rr": 3}
LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS futures_auto_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at_ms INTEGER NOT NULL, scenario TEXT NOT NULL,
    symbol TEXT NOT NULL, tf TEXT NOT NULL, side TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL,
    strategy TEXT);
"""


def _ensure(j) -> None:
    with j._lock:  # noqa: SLF001
        db = j._db()  # noqa: SLF001
        db.executescript(LOG_SCHEMA)
        have = {r[1] for r in db.execute("PRAGMA table_info(futures_auto_log)").fetchall()}
        if "strategy" not in have:
            db.execute("ALTER TABLE futures_auto_log ADD COLUMN strategy TEXT")
        db.commit()


def settings(j) -> dict:
    """Текущие настройки агентов. Неверное значение в журнале заменяется значением по умолчанию."""
    def get(key: str, default):
        s = j.get_setting(key)
        return s["value"] if s else default

    lev = get(KEY_LEV, str(DEFAULTS["leverage"]))
    mode = get(KEY_MODE, DEFAULTS["size_mode"])
    entry = get(KEY_ENTRY, DEFAULTS["entry"])
    try:
        tfs = [t for t in TFS if t in json.loads(get(KEY_TFS, json.dumps(DEFAULT_TFS)))]
    except (TypeError, ValueError):
        log.warning("настройка таймфреймов автоторговли повреждена — взяты значения по умолчанию")
        tfs = list(DEFAULT_TFS)
    try:
        size = float(get(KEY_SIZE, str(DEFAULTS["size"])))
    except ValueError:
        size = DEFAULTS["size"]
    rr = get(KEY_RR, str(DEFAULTS["rr"]))
    try:
        coins = [s for s in F.SYMBOLS if s in json.loads(get(KEY_COINS, json.dumps(F.BASE_SYMBOLS)))] or list(F.BASE_SYMBOLS)
    except (TypeError, ValueError):
        log.warning("настройка монет автоторговли повреждена — взяты монеты по умолчанию")
        coins = list(F.BASE_SYMBOLS)
    uni = get(KEY_UNIVERSE, UNIVERSES[0])
    stop_max = dict(STOP_MAX_DEFAULT)
    try:
        stored = json.loads(get(KEY_STOP_MAX, "{}"))
        for t in TFS:
            v = stored.get(t)
            if isinstance(v, (int, float)) and 0 < v <= STOP_MAX_CEIL:
                stop_max[t] = float(v)
    except (TypeError, ValueError, AttributeError):
        log.warning("настройка предела ширины стопа повреждена — взяты значения по умолчанию")
    mode = mode if mode in SIZE_MODES else DEFAULTS["size_mode"]
    if size <= 0 or _size_error(mode, size):
        log.warning("размер сделки агентов %s %s вне допустимого — взят размер по умолчанию", mode, size)
        mode, size = DEFAULTS["size_mode"], DEFAULTS["size"]
    max_open = RK.futures_max_open(j)
    return {"enabled": get(KEY_ON, "off") == "on",
            "leverage": int(lev) if lev.isdigit() and int(lev) in F.LEVERAGES else DEFAULTS["leverage"],
            "size_mode": mode, "size": size,
            "entry": entry if entry in ("market", "limit") else DEFAULTS["entry"],
            "rr": int(rr) if rr.isdigit() and int(rr) in RR_CHOICES else DEFAULTS["rr"],
            "stop_max": stop_max, "max_risk_usd": RK.DAILY_LOSS_USD, "max_risk_pct": MAX_RISK_PCT,
            "tg": get(KEY_TG, "off") == "on", "leverages": list(F.LEVERAGES),
            "tfs": tfs, "all_tfs": list(TFS), "coins": coins, "symbols": list(F.SYMBOLS),
            "universe": uni if uni in UNIVERSES else UNIVERSES[0], "universe_size": KU.size(),
            "max_open": max_open, "places": places(tfs, max_open), "max_open_ceil": RK.FUTURES_MAX_OPEN_CEIL,
            "max_position_usd": RK.MAX_POSITION_USD, "daily_loss_usd": RK.DAILY_LOSS_USD}


def places(tfs: list, max_open: int) -> dict | None:
    """Раздел общего числа позиций: {"5m": мест за 5M, "other": мест за остальными ТФ}. Без него длинные позиции
    15M и 4H занимают всё, и 5M не торгует. Общий предел держит Risk Manager. None — 5M выключен или он один."""
    if "5m" not in tfs or len(tfs) == 1:
        return None
    own = min(PLACES_5M, max_open - 1)
    return {"5m": own, "other": max_open - own}


def _pool(tf: str | None) -> str:
    """Чьи места занимает сделка; ручная (без таймфрейма) — вместе с 15M, 4H и 1D."""
    return "5m" if tf == "5m" else "other"


def trade_symbols(j, cfg: dict) -> list[str]:
    """Монеты, которыми торгуют агенты: весь обход Kraken или выбранные из основных."""
    return KU.symbols(j) if cfg["universe"] == "top" else cfg["coins"]


def _size_error(mode: str, size: float) -> str | None:
    """Текст ошибки, если размер не подходит режиму; None — подходит."""
    if not size > 0:
        return "размер: больше 0"
    if mode == "pct" and size > 100:
        return "процент от депозита: от 0 до 100"
    if mode == "risk_usd" and size > RK.DAILY_LOSS_USD:
        return f"риск на сделку: не больше дневного лимита убытка ${RK.DAILY_LOSS_USD:g}"
    if mode == "risk_pct" and size > MAX_RISK_PCT:
        return f"риск на сделку: не больше {MAX_RISK_PCT:g}% депозита (дневной лимит убытка ${RK.DAILY_LOSS_USD:g})"
    return None


def set_settings(j, *, enabled: bool | None = None, leverage=None, size_mode: str | None = None,
                 size=None, entry: str | None = None, tfs: list | None = None, rr=None,
                 stop_max: dict | None = None, tg: bool | None = None, coins: list | None = None,
                 universe: str | None = None, max_open=None,
                 by: str = "") -> dict:
    if enabled is not None and not isinstance(enabled, bool):
        raise F.FuturesError("переключатель автоторговли: true или false")
    if tg is not None and not isinstance(tg, bool):
        raise F.FuturesError("отправка в Telegram: true или false")
    if leverage is not None:
        leverage = int(F._num(leverage, "плечо"))  # noqa: SLF001
        if leverage not in F.LEVERAGES:
            raise F.FuturesError("плечо: " + ", ".join(f"{x}x" for x in F.LEVERAGES))
    if size_mode is not None and size_mode not in SIZE_MODES:
        raise F.FuturesError("размер сделки: usd (маржа $), pct (маржа, % депозита), risk_usd (риск $) "
                             "или risk_pct (риск, % депозита)")
    if size is not None:
        size = float(F._num(size, "размер"))  # noqa: SLF001
    if size is not None or size_mode is not None:
        cur = settings(j)
        err = _size_error(size_mode or cur["size_mode"], cur["size"] if size is None else size)
        if err:
            raise F.FuturesError(err)
    if rr is not None:
        rr = int(F._num(rr, "R:R"))  # noqa: SLF001
        if rr not in RR_CHOICES:
            raise F.FuturesError("R:R: 1:2 или 1:3")
    if stop_max is not None:
        if not isinstance(stop_max, dict) or set(stop_max) - set(TFS):
            raise F.FuturesError("предел ширины стопа: по таймфреймам " + ", ".join(t.upper() for t in TFS))
        stop_max = {t: float(F._num(v, "предел ширины стопа")) for t, v in stop_max.items()}  # noqa: SLF001
        if any(not 0 < v <= STOP_MAX_CEIL for v in stop_max.values()):
            raise F.FuturesError(f"предел ширины стопа: больше 0 и не больше {STOP_MAX_CEIL:g}%")
        stop_max = {**settings(j)["stop_max"], **stop_max}
    if entry is not None and entry not in ("market", "limit"):
        raise F.FuturesError("вход: market (рынок) или limit (лимит)")
    if tfs is not None and (not isinstance(tfs, list) or not tfs or any(t not in TFS for t in tfs)):
        raise F.FuturesError("таймфреймы автоторговли: хотя бы один из " + ", ".join(t.upper() for t in TFS))
    if coins is not None and (not isinstance(coins, list) or not coins or any(s not in F.SYMBOLS for s in coins)):
        raise F.FuturesError("монеты агентов: хотя бы одна из " + ", ".join(s.split("/")[0] for s in F.SYMBOLS))
    if universe is not None and universe not in UNIVERSES:
        raise F.FuturesError("монеты агентов: top (обход Kraken) или list (выбранные)")
    if max_open is not None:
        n = F._num(max_open, "макс. открытых позиций")  # noqa: SLF001
        if isinstance(max_open, bool) or n != int(n) or not 1 <= n <= RK.FUTURES_MAX_OPEN_CEIL:
            raise F.FuturesError(f"макс. открытых позиций: целое число от 1 до {RK.FUTURES_MAX_OPEN_CEIL}")
        j.set_setting(RK.FUTURES_MAX_OPEN_KEY, str(int(n)), by)
    if universe is not None:
        j.set_setting(KEY_UNIVERSE, universe, by)
    if coins is not None:
        j.set_setting(KEY_COINS, json.dumps([s for s in F.SYMBOLS if s in coins]), by)
    if tfs is not None:
        j.set_setting(KEY_TFS, json.dumps([t for t in TFS if t in tfs]), by)
    if enabled is not None:
        j.set_setting(KEY_ON, "on" if enabled else "off", by)
    if leverage is not None:
        j.set_setting(KEY_LEV, str(leverage), by)
    if size_mode is not None:
        j.set_setting(KEY_MODE, size_mode, by)
    if size is not None:
        j.set_setting(KEY_SIZE, str(size), by)
    if entry is not None:
        j.set_setting(KEY_ENTRY, entry, by)
    if rr is not None:
        j.set_setting(KEY_RR, str(rr), by)
    if stop_max is not None:
        j.set_setting(KEY_STOP_MAX, json.dumps(stop_max), by)
    if tg is not None:
        j.set_setting(KEY_TG, "on" if tg else "off", by)
    return settings(j)


def coins_state(j) -> dict:
    """Разбор монет для автоторговли: состояние обхода (1H/4H/1D) и разбор fast_scan (5M–1D)."""
    out = dict(j.coins())
    for sym, fast in j.fast_states().items():
        c = out.get(sym) or {}
        out[sym] = {**c, "tfs": {**(c.get("tfs") or {}), **fast}}
    return out


def candidates(coins: dict, tfs=TFS, symbols=F.BASE_SYMBOLS) -> list[dict]:
    """Сценарии таймфреймов `tfs` по монетам `symbols` (выбранным в настройках). Берутся только LONG SETUP и SHORT SETUP
    с корректными уровнями. Ключ — по времени закрытия свечи ТФ (last_close_ms), а не по часу скана."""
    out = []
    for sym in symbols:
        st = coins.get(sym) or {}
        for tf in tfs:
            tf_state = (st.get("tfs") or {}).get(tf) or {}
            sc = tf_state.get("scenario") or {}
            side = SETUP_SIDE.get(sc.get("status"))
            if side is None or sc.get("direction") != side:
                continue
            try:
                entry, stop, take = float(sc["entry"]), float(sc["stop"]), float(sc["take"])
            except (KeyError, TypeError, ValueError):
                continue
            last = int(tf_state.get("last_close_ms") or 0)
            out.append({"symbol": sym, "tf": tf, "side": side, "entry": entry, "stop": stop, "take": take,
                        "strategy": sc.get("strategy"), "last_close_ms": last,
                        "data_source": tf_state.get("data_source"), "key": f"{sym}:{tf}:{side}:{last}"})
    return out


def busy_tfs(j, now_ms: int) -> set:
    """Таймфреймы, обход которых ещё собирает сценарии."""
    from signal_desk import fast_scan
    return {tf for tf in TFS if fast_scan.running(j, tf, now_ms)}


def watch(j, *, clock=time.time) -> tuple[list[str], set]:
    """(монеты, по которым фоновому циклу нужна котировка; таймфреймы, чей обход ещё идёт).

    Котировки нужны активным позициям и заявкам, а при включённых агентах — ещё и свежим неисполненным сценариям;
    остальные монеты обхода между проходами не запрашиваются. Второе значение передаётся в run: обход, который
    закончился между этими вызовами, дал бы сценарии без котировок, и места достались бы не лучшим."""
    cfg, now = settings(j), int(clock() * 1000)
    out, busy = KU.active(j), busy_tfs(j, now)
    if cfg["enabled"]:
        out += [c["symbol"] for c in candidates(coins_state(j), [t for t in cfg["tfs"] if t not in busy], trade_symbols(j, cfg))
                if now - c["last_close_ms"] < FRESH_MS[c["tf"]] and not j.get_setting("fut_auto:" + c["key"])]
    return list(dict.fromkeys(out)), busy


def prune_marks(j, now_ms: int) -> None:
    """Удалить старые служебные отметки сценариев: со 100 монетами их сотни в сутки."""
    with j._lock:  # noqa: SLF001
        db = j._db()  # noqa: SLF001
        db.execute("DELETE FROM settings WHERE changed_by='agent' AND changed_at_ms < ? "
                   "AND (key LIKE 'fut_auto:%' OR key LIKE 'fut_auto_try:%')", (now_ms - MARKS_KEEP_MS,))
        db.commit()


def quality_key(c: dict, quotes: dict, cfg: dict, profile: str) -> tuple:
    """Очередь сценариев при нехватке мест: меньший спред (б.п.), затем больший оборот Kraken за 24 ч, затем лучший
    R:R после комиссий. Без котировки — в конец."""
    q = F._quote(quotes, c["symbol"])  # noqa: SLF001
    if q is None:
        return (math.inf, 0.0, 0.0)
    bid, ask = q
    ref = c["entry"] if cfg["entry"] == "limit" else (ask if c["side"] == "long" else bid)
    m = move_pct(ref, c["stop"], target(ref, c["stop"], c["side"], cfg["rr"]), c["side"], 1, profile, cfg["entry"])
    rr = m["target_pct"] / abs(m["stop_pct"]) if m and m["stop_pct"] else 0.0
    return (round(F.spread_bps(bid, ask), 1), -float(quotes[c["symbol"]].get("vol_usd") or 0), -rr)


def _log(j, c: dict, status: str, detail: str, now_ms: int) -> None:
    _ensure(j)
    with j._lock:  # noqa: SLF001
        db = j._db()  # noqa: SLF001
        db.execute("INSERT INTO futures_auto_log (at_ms, scenario, symbol, tf, side, status, detail, strategy) "
                   "VALUES (?,?,?,?,?,?,?,?)",
                   (now_ms, c["key"], c["symbol"], c["tf"], c["side"], status, detail[:300], c.get("strategy")))
        db.commit()


def recent_log(j, limit: int = 20) -> list[dict]:
    _ensure(j)
    cols = ("at_ms", "symbol", "tf", "side", "status", "detail", "strategy")
    with j._lock:  # noqa: SLF001
        rows = j._db().execute(  # noqa: SLF001
            f"SELECT {', '.join(cols)} FROM futures_auto_log ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def target(entry: float, stop: float, side: str, rr: int) -> float:
    """Цель по R:R от цены входа: расстояние до цели = rr × расстояние до стопа."""
    return entry + rr * (entry - stop) if side == "long" else entry - rr * (stop - entry)


def plan(c: dict, quotes: dict, cfg: dict, sim) -> dict:
    """Цена входа, цель по R:R, ширина стопа и размер сделки агента.

    Вход по рынку — по ASK (лонг) или BID (шорт), лимит — по цене сценария. FuturesRetry — временная причина,
    FuturesError — окончательная (уровни не годятся или стоп лимитной заявки шире предела)."""
    sym, side, tf = c["symbol"], c["side"], c["tf"]
    if cfg["entry"] == "limit":
        ref = c["entry"]
    else:
        q = F._quote(quotes, sym)  # noqa: SLF001
        if q is None:
            raise F.FuturesRetry(f"нет котировки {sym}: открыть позицию нельзя")
        ref = q[1] if side == "long" else q[0]
    risk_px = ref - c["stop"] if side == "long" else c["stop"] - ref
    if not (ref > 0 and risk_px > 0):
        raise F.FuturesError("LONG: стоп ниже входа, цель выше входа" if side == "long"
                             else "SHORT: цель ниже входа, стоп выше входа")
    stop_pct = risk_px / ref * 100
    cap = cfg["stop_max"][tf]
    if stop_pct > cap:
        err = F.FuturesError if cfg["entry"] == "limit" else F.FuturesRetry
        raise err(f"стоп {stop_pct:.2f}% шире предела {cap:g}% для {tf.upper()}: цель 1:{cfg['rr']} была бы "
                  f"{stop_pct * cfg['rr']:.1f}% — сделка не открывается".replace(".", ","))
    lev, note = safe_leverage(side, ref, risk_px, cfg["leverage"])
    out = {"entry": ref, "take": target(ref, c["stop"], side, cfg["rr"]), "stop_pct": stop_pct, "leverage": lev,
           "lev_note": note, "size_mode": cfg["size_mode"], "size": cfg["size"], "risk_usd": None, "capped": False}
    if cfg["size_mode"] in RISK_MODES:
        risk = cfg["size"] if cfg["size_mode"] == "risk_usd" else sim.equity(quotes) * cfg["size"] / 100
        notional = risk / (stop_pct / 100)
        lim = sim.risk.lim.max_position_usd
        if notional > lim:
            notional, out["capped"] = lim, True
        margin = math.floor(notional / lev * 100) / 100     # вниз: объём не превысит лимит позиции
        out.update(size_mode="usd", size=margin, risk_usd=margin * lev * stop_pct / 100)
    return out


def safe_leverage(side: str, entry: float, risk_px: float, wanted: int) -> tuple[int, str | None]:
    """Наибольшее плечо не выше `wanted`, при котором ликвидация не ближе LIQ_GAP расстояния до стопа."""
    ok = [x for x in F.LEVERAGES if x <= wanted and abs(entry - F.liquidation_price(side, entry, x)) >= LIQ_GAP * risk_px]
    lev = max(ok) if ok else 1
    if lev == wanted:
        return lev, None
    return lev, f"плечо снижено с {wanted}x до {lev}x: при {wanted}x ликвидация ближе 1,5 расстояния до стопа"


def _futures_rr(c: dict, quotes: dict, entry_mode: str, profile: str) -> float | None:
    """R:R после комиссий фьючерсного профиля (как в симуляторе). None — котировки или уровней нет:
    решение оставляем симулятору (он вернёт временный или окончательный отказ сам)."""
    q = F._quote(quotes, c["symbol"])  # noqa: SLF001
    if q is None:
        return None
    bid, ask = q
    ref = c["entry"] if entry_mode == "limit" else (ask if c["side"] == "long" else bid)
    m = move_pct(ref, c["stop"], c["take"], c["side"], 1, profile, entry_mode)
    if m is None:
        return None
    return m["target_pct"] / abs(m["stop_pct"])


def _feed_reason(c: dict, quotes: dict) -> str | None:
    """Основной источник данных фьючерсов (Kraken) по монете не ответил: анализ или котировка — из резерва Alpaca.
    Цены площадок различаются, поэтому новых сделок по таким данным нет (временный отказ: Kraken вернётся)."""
    from signal_desk import kraken_public as KP
    prim = KP.primary()
    if F._fallback(quotes, c["symbol"]):  # noqa: SLF001
        return f"котировка {KP.LABEL[prim]} недоступна, цена резерва Alpaca: новые сделки не открываются"
    src = c.get("data_source")
    if src is not None and src != prim:
        return f"свечи {KP.LABEL[prim]} недоступны, анализ по резерву Alpaca: новые сделки не открываются"
    return None


def _thin(c: dict, quotes: dict) -> float | None:
    """Спред Kraken (б.п.), если он шире предела обхода: разбор 4H или 1D ещё свежий, а рынок уже тонкий."""
    from signal_desk.fast_scan import MAX_SPREAD_BPS
    q = F._quote(quotes, c["symbol"])  # noqa: SLF001
    if q is None or quotes[c["symbol"]].get("src") != "kraken":
        return None
    bps = F.spread_bps(*q)
    return bps if bps > MAX_SPREAD_BPS else None


def _spread_too_wide(c: dict, quotes: dict) -> bool:
    """Спред съедает заметную часть риска. Нет котировки — решает симулятор (вернёт временный отказ)."""
    q = F._quote(quotes, c["symbol"])  # noqa: SLF001
    return q is not None and q[1] - q[0] > MAX_SPREAD_TO_STOP * abs(c["entry"] - c["stop"])


def _log_retry(j, c: dict, detail: str, now_ms: int) -> None:
    """Временный отказ: сценарий остаётся доступным. Проход идёт каждые 15 с, поэтому в журнал пишется
    только первая причина и смена причины, а не каждый повтор."""
    key = "fut_auto_try:" + c["key"]
    mark = re.sub(r"\d[\d.,]*", "#", detail)[:300]        # сумма в тексте меняется каждый проход — это не новая причина
    prev = j.get_setting(key)
    if prev and prev["value"] == mark:
        return
    j.set_setting(key, mark, "agent")
    _log(j, c, "refused", RETRY_PREFIX + detail, now_ms)


def run(j, quotes: dict, *, clock=time.time, busy: set = frozenset()) -> dict:
    """Один проход автоторговли. Возвращает сводку; при выключенном переключателе ничего не делает.
    Сценарии таймфреймов `busy` (обход ещё идёт) ждут его конца, остальные проверяются в порядке quality_key.

    Отказы делятся на два вида. Временные (дневной лимит, маржа, нет котировки, лимит исполнился бы сразу,
    «нет свежей оценки» других счетов) не списывают сценарий: он повторится на следующем проходе, пока его свеча
    актуальна. Окончательные (неверные уровни и параметры) списывают сценарий навсегда. Неизвестная ошибка не
    списывает сценарий и пишется в лог с трассировкой."""
    cfg = settings(j)
    if not cfg["enabled"]:
        return {"status": "off", "opened": 0, "refused": 0, "skipped": 0, "errors": 0}
    now = int(clock() * 1000)
    sim = F.FuturesSim(j, clock=clock)
    profile = sim.settings()["profile"]
    coins = coins_state(j)
    cands = candidates(coins, cfg["tfs"], trade_symbols(j, cfg))
    if not j.get_setting(KEY_MIG):
        # Миграция на ключ по свече. Если журнал уже есть, текущие сценарии по старому ключу могли исполниться,
        # и без метки они открылись бы заново. Новая установка (журнала нет) миграции не требует.
        _ensure(j)
        with j._lock:  # noqa: SLF001
            has_history = j._db().execute(  # noqa: SLF001
                "SELECT 1 FROM futures_auto_log LIMIT 1").fetchone() is not None
        if has_history:
            for c in cands:
                j.set_setting("fut_auto:" + c["key"], "migrated", "agent")
        j.set_setting(KEY_MIG, "1", "agent")
    held = j._db().execute(  # noqa: SLF001
        "SELECT symbol, scenario FROM futures_positions WHERE status IN ('open','pending_limit')").fetchall()
    active, share = {r[0] for r in held}, cfg["places"]
    taken = Counter(_pool(F.scenario_tf(r[1])) for r in held)
    counts = {"opened": 0, "refused": 0, "skipped": 0, "errors": 0}
    busy = set(busy) | busy_tfs(j, now)
    cands = sorted((c for c in cands if c["tf"] not in busy), key=lambda c: quality_key(c, quotes, cfg, profile))
    for c in cands:
        claim = "fut_auto:" + c["key"]
        if j.get_setting(claim):
            continue                                   # сценарий уже исполнен или окончательно отклонён
        age = now - c["last_close_ms"]
        if c["last_close_ms"] <= 0 or age >= FRESH_MS[c["tf"]]:
            # устарел: свеча уже не последняя закрытая на своём ТФ; для этого ключа это не изменится
            j.set_setting(claim, "stale", "agent")
            counts["refused"] += 1
            what = ("нет времени закрытия свечи" if c["last_close_ms"] <= 0 else
                    f"сценарий устарел: свеча закрылась {age / HOUR_MS:.1f} ч назад, "
                    f"допустимо для {c['tf']} — до {FRESH_MS[c['tf']] / HOUR_MS:g} ч")
            _log(j, c, "refused", what, now)
            continue
        if c["symbol"] in active:
            counts["skipped"] += 1
            continue                                   # на монете уже есть активная позиция
        why = _feed_reason(c, quotes)
        if why:
            counts["refused"] += 1
            _log_retry(j, c, why, now)
            continue
        bps = _thin(c, quotes)
        if bps is not None:
            counts["refused"] += 1
            _log_retry(j, c, f"тонкий рынок: спред {bps:.0f} б.п. шире предела обхода, сделка не открывается", now)
            continue
        try:
            p = plan(c, quotes, cfg, sim)
        except (RK.RiskBlocked, F.FuturesRetry) as exc:
            counts["refused"] += 1
            _log_retry(j, c, str(exc), now)
            continue
        except F.FuturesError as exc:
            j.set_setting(claim, "rejected", "agent")
            counts["refused"] += 1
            _log(j, c, "refused", str(exc), now)
            continue
        c = {**c, "take": p["take"]}
        rr = _futures_rr(c, quotes, cfg["entry"], profile)
        if rr is not None and rr < MIN_NET_RR:
            # временная причина: рыночная цена входа меняется, поэтому сценарий не списывается
            counts["refused"] += 1
            _log_retry(j, c, f"R:R после комиссий фьючерсов ниже {MIN_NET_RR:g}: сделка не открывается", now)
            continue
        if _spread_too_wide(c, quotes):
            counts["refused"] += 1
            _log_retry(j, c, f"спред больше {MAX_SPREAD_TO_STOP:.0%} расстояния до стопа: сделка не открывается", now)
            continue
        pool = _pool(c["tf"])
        if share and taken[pool] >= share[pool]:             # место освободится — сценарий повторится, пока свежий
            counts["refused"] += 1
            _log_retry(j, c, f"места {'5M' if pool == '5m' else '15M, 4H и 1D'} заняты: {taken[pool]} из {share[pool]} "
                             "(с учётом ожидающих заявок)", now)
            continue
        timeout_min = min(sim.settings()["timeout_min"], LIMIT_CANDLES * TF_MS[c["tf"]] // 60_000)
        try:
            r = sim.open(symbol=c["symbol"], side=c["side"], leverage=p["leverage"], size_mode=p["size_mode"],
                         size=p["size"], stop=c["stop"], take=c["take"], entry_mode=cfg["entry"],
                         limit_price=c["entry"] if cfg["entry"] == "limit" else None, quotes=quotes,
                         timeout_min=timeout_min,
                         now_ms=now, source=SOURCE, scenario=c["key"], strategy=c["strategy"], profile=profile)
        except (RK.RiskBlocked, F.FuturesRetry) as exc:      # временная причина: сценарий не списывается
            counts["refused"] += 1
            _log_retry(j, c, str(exc), now)
            continue
        except F.FuturesError as exc:                        # окончательная причина: сценарий списывается
            j.set_setting(claim, "rejected", "agent")
            counts["refused"] += 1
            _log(j, c, "refused", str(exc), now)
            continue
        except Exception as exc:                             # noqa: BLE001 — неизвестная ошибка: не списываем, в лог
            counts["errors"] += 1
            log.exception("Автоторговля: сбой сценария %s: %s", c["key"], exc)
            continue
        j.set_setting(claim, "opened", "agent")
        counts["opened"] += 1
        active.add(c["symbol"])
        taken[pool] += 1
        rr_txt = "—" if rr is None else f"{rr:.2f}".replace(".", ",")
        risk_txt = ""
        if p["risk_usd"] is not None:
            risk_txt = f", риск ${p['risk_usd']:.2f} = 1R".replace(".", ",") + (
                f" (меньше заданного: лимит позиции ${sim.risk.lim.max_position_usd:,.0f})" if p["capped"] else "")
        if p["lev_note"]:
            risk_txt += "; " + p["lev_note"]
        _log(j, c, "opened", f"позиция {r['position_id']}, статус {r['status']}, стратегия {c['strategy'] or '—'}, "
                             f"цель 1:{cfg['rr']}, R:R после комиссий {rr_txt}{risk_txt}", now)
        try:
            tf_state = ((coins.get(c["symbol"]) or {}).get("tfs") or {}).get(c["tf"])
            card = DC.build(c, {**p, "entry": r["entry_price"]}, cfg, tf_state, rr)
            card["status"] = r["status"]
            if r["status"] == F.PENDING:
                card["timeout_min"] = timeout_min
            save_card(j, c["key"], r["position_id"], card, now, send=cfg["tg"])
        except Exception:                                   # noqa: BLE001 — карточка не должна мешать сделке
            log.exception("Автоторговля: карточка решения %s не собрана", c["key"])
    return {"status": "error" if counts["errors"] else "ok", **counts}


def _cards(j):
    with j._lock:  # noqa: SLF001
        db = j._db()  # noqa: SLF001
        db.executescript(CARDS_SCHEMA)
        have = {r[1] for r in db.execute("PRAGMA table_info(futures_cards)").fetchall()}
        for col in CARD_COLS:
            if col not in have:
                db.execute(f"ALTER TABLE futures_cards ADD COLUMN {col} INTEGER")
        db.commit()
    return j._db()  # noqa: SLF001


def save_card(j, scenario: str, position_id: str, card: dict, now_ms: int, *, send: bool) -> None:
    """Одна карточка на сценарий. send=False — отметка «не отправлять» (переключатель Telegram выключен)."""
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        db.execute("INSERT OR IGNORE INTO futures_cards (scenario, position_id, created_at_ms, card, tg_at_ms) "
                   "VALUES (?,?,?,?,?)", (scenario, position_id, now_ms, json.dumps(card, ensure_ascii=False),
                                          None if send else 0))
        db.commit()


def card_for(j, position_id: str) -> dict | None:
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        row = db.execute("SELECT card FROM futures_cards WHERE position_id=?", (position_id,)).fetchone()
    if row is None:
        return None
    card = json.loads(row[0])
    return {**card, "lines": DC.lines(card)}


def cards_to_send(j, now_ms: int) -> list[tuple[str, str]]:
    """(сценарий, текст) карточек, которые ещё не ушли в Telegram и не старше TG_WINDOW_MS."""
    if not settings(j)["tg"]:
        return []
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        rows = db.execute("SELECT scenario, card FROM futures_cards WHERE tg_at_ms IS NULL AND created_at_ms >= ? "
                          "ORDER BY created_at_ms", (now_ms - TG_WINDOW_MS,)).fetchall()
    return [(s, DC.text(json.loads(c))) for s, c in rows]


def card_sent(j, scenario: str, now_ms: int) -> None:
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        db.execute("UPDATE futures_cards SET tg_at_ms=? WHERE scenario=? AND tg_at_ms IS NULL", (now_ms, scenario))
        db.commit()


#: ключ уведомления: «fill:<позиция>» или «end:<позиция>» (у ключа сценария первым идёт символ монеты)
NOTICE_COL = {"fill": "fill_tg_ms", "end": "end_tg_ms"}


def notices_to_send(j, now_ms: int) -> list[tuple[str, str]]:
    """(ключ, текст) коротких уведомлений о судьбе заявок и сделок агентов, по карточкам, уже ушедшим в Telegram:
    лимитная заявка исполнилась; заявка истекла или отменена; позиция закрылась. Только события не старше
    TG_WINDOW_MS — после сбоя старые не досылаются пачкой. По порядку событий, исполнение раньше закрытия."""
    if not settings(j)["tg"]:
        return []
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='futures_positions'").fetchone():
            return []
        since = now_ms - TG_WINDOW_MS
        rows = [dict(r) for r in db.execute(
            "SELECT p.*, c.fill_tg_ms AS fill_sent, c.end_tg_ms AS end_sent FROM futures_cards c "
            "JOIN futures_positions p ON p.position_id = c.position_id WHERE c.tg_at_ms > 0 AND ("
            "(c.fill_tg_ms IS NULL AND p.entry_mode = 'limit' AND p.filled_at_ms >= ?) OR "
            "(c.end_tg_ms IS NULL AND p.status IN (?, ?, ?) AND p.closed_at_ms >= ?))",
            (since, F.CLOSED, F.EXPIRED, F.CANCELLED, since)).fetchall()]
    out = []
    for p in rows:
        pid = p["position_id"]
        if p["fill_sent"] is None and p["entry_mode"] == "limit" and p["filled_at_ms"] is not None \
                and int(p["filled_at_ms"]) >= since:
            out.append((int(p["filled_at_ms"]), 0, f"fill:{pid}", DC.fill_text(p)))
        if p["end_sent"] is None and p["status"] in (F.CLOSED, F.EXPIRED, F.CANCELLED) \
                and p["closed_at_ms"] is not None and int(p["closed_at_ms"]) >= since:
            out.append((int(p["closed_at_ms"]), 1, f"end:{pid}", DC.end_text(p)))
    return [(k, t) for _, _, k, t in sorted(out)]


def notice_sent(j, key: str, now_ms: int) -> None:
    kind, pid = key.split(":", 1)
    col = NOTICE_COL[kind]
    db = _cards(j)
    with j._lock:  # noqa: SLF001
        db.execute(f"UPDATE futures_cards SET {col}=? WHERE position_id=? AND {col} IS NULL", (now_ms, pid))
        db.commit()


def outbox(j, now_ms: int) -> list[tuple[str, str]]:
    """Всё, что ждёт отправки в Telegram: сначала новые карточки решений, затем уведомления о судьбе заявок."""
    return cards_to_send(j, now_ms) + notices_to_send(j, now_ms)


def outbox_sent(j, key: str, now_ms: int) -> None:
    if key.split(":", 1)[0] in NOTICE_COL:
        notice_sent(j, key, now_ms)
    else:
        card_sent(j, key, now_ms)


#: значения отметки сценария (fut_auto:<ключ>) → сделка по этой свече уже была или больше не нужна
DONE_TEXT = {"opened": "Сделка по этому сценарию уже была: ждёт следующей свечи",
             "claimed": "Сделка по этому сценарию уже была: ждёт следующей свечи",      # отметка версии до PR #54
             "stale": "Сценарий устарел: ждёт следующей свечи",
             "migrated": "Сценарий учтён до обновления: ждёт следующей свечи"}


def _side_tf(side: str, tf: str | None) -> str:
    return side.upper() + (f" {tf.upper()}" if tf else ", вручную")


def board(j, coins: dict) -> dict[str, dict]:
    """Состояние автоторговли фьючерсами по каждой монете — основные, монеты обхода и с позициями (экран «Анализ»). Только чтение: ничего не открывает,
    отметок и журнала не пишет. Порядок: активная позиция → лимитная заявка → текущий сценарий и судьба попытки.

    state: open | pending | waiting | refused | done | none | off."""
    _ensure(j)
    F.FuturesSim(j)                                    # таблица позиций и её миграции, если их ещё нет
    cfg = settings(j)
    enabled = cfg["enabled"]
    with j._lock:  # noqa: SLF001
        db = j._db()  # noqa: SLF001
        act = db.execute("SELECT symbol, side, status, scenario FROM futures_positions "
                         "WHERE status IN ('open','pending_limit') ORDER BY created_at_ms DESC").fetchall()
    active: dict[str, tuple] = {}
    for sym, side, status, scen_key in act:
        active.setdefault(sym, (side, status, F.scenario_tf(scen_key)))
    first: dict[str, dict] = {}
    chosen = trade_symbols(j, cfg)
    for c in candidates(coins, cfg["tfs"], chosen):
        first.setdefault(c["symbol"], c)               # порядок ТФ — как в проходе автоторговли
    out = {}
    for sym in KU.symbols(j):
        if sym in active:
            side, status, tf = active[sym]
            what = "Позиция открыта в фьючерсах" if status == F.OPEN else "Лимитная заявка в фьючерсах"
            out[sym] = {"symbol": sym, "state": "open" if status == F.OPEN else "pending",
                        "text": f"{what}: {_side_tf(side, tf)}", "side": side, "tf": tf}
            continue
        c = first.get(sym)
        if sym not in chosen:
            out[sym] = {"symbol": sym, "state": "off", "text": "монета не выбрана в настройках агентов",
                        "side": None, "tf": None}
            continue
        if not enabled:
            out[sym] = {"symbol": sym, "state": "off", "text": "автоторговля фьючерсами выключена",
                        "side": c["side"] if c else None, "tf": c["tf"] if c else None}
            continue
        if c is None:
            out[sym] = {"symbol": sym, "state": "none", "text": "Сценария для фьючерсов нет", "side": None, "tf": None}
            continue
        claim = j.get_setting("fut_auto:" + c["key"])
        with j._lock:  # noqa: SLF001
            last = j._db().execute(  # noqa: SLF001
                "SELECT status, detail FROM futures_auto_log WHERE scenario=? ORDER BY id DESC LIMIT 1",
                (c["key"],)).fetchone()
        value = claim["value"] if claim else None
        if value in DONE_TEXT:
            state, text = "done", DONE_TEXT[value]
        elif value == "rejected":
            state, text = "refused", "Не открыта: " + (last[1] if last else "сценарий отклонён")
        elif last and last[0] == "refused":
            state, text = "refused", "Не открыта, повтор позже: " + str(last[1]).removeprefix(RETRY_PREFIX)
        else:
            state, text = "waiting", "Ждёт условия входа"
        out[sym] = {"symbol": sym, "state": state, "text": text[:200], "side": c["side"], "tf": c["tf"]}
    return out


def move_pct(entry: float, stop: float, take: float, side: str, leverage: int, profile: str,
             entry_mode: str) -> dict | None:
    """Ожидаемое движение цены до стопа и цели, в процентах цены и маржи, после комиссий профиля.

    Комиссии: вход — maker при лимите, иначе taker; выход по цели — maker, по стопу — taker (как в симуляторе).
    Проценты маржи = процент цены × плечо. Возвращает None, если уровни некорректны.
    """
    if entry <= 0 or stop <= 0 or take <= 0:
        return None
    if side == "long":
        if not (stop < entry < take):
            return None
        up, down = (take / entry - 1) * 100, (1 - stop / entry) * 100
    else:
        if not (take < entry < stop):
            return None
        up, down = (1 - take / entry) * 100, (stop / entry - 1) * 100
    fp = F.fee_profiles()[profile]
    f_in = (fp.maker if entry_mode == "limit" else fp.taker) * 100
    f_take, f_stop = fp.maker * 100, fp.taker * 100
    net_up = up - (f_in + f_take)
    net_down = down + (f_in + f_stop)
    return {"target_pct": round(net_up, 2), "target_lev_pct": round(net_up * leverage, 2),
            "stop_pct": round(-net_down, 2), "stop_lev_pct": round(-net_down * leverage, 2),
            "leverage": leverage, "profile": profile}
