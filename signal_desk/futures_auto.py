"""Автоторговля агентов на виртуальных фьючерсах (демосчёт). Заявки брокеру не отправляются.

Источник — те же сохранённые сценарии, что на карточках «Агенты»: 4H и 1D, BTC/ETH/SOL/XRP, LONG и SHORT.
Ключ сценария — монета+ТФ+направление+время закрытия свечи (last_close_ms). Один сценарий исполняется не более
одного раза за свечу, поэтому после стопа повторный вход по той же свече невозможен. Сценарий старше своего ТФ
(4H — 4 ч, 1D — 24 ч) не исполняется. R:R после комиссий фьючерсного профиля ниже MIN_NET_RR не открывается.
Одна активная позиция на монету. Лимиты Risk Manager проверяет симулятор при открытии, закрытие никогда не блокируется.
Статистика хранится отдельно: позиции с source='agent', журнал попыток — futures_auto_log.
"""
from __future__ import annotations

import logging
import time

from signal_desk import futures as F
from signal_desk import risk as RK

log = logging.getLogger(__name__)
SOURCE = "agent"
TFS = ("4h", "1d")
HOUR_MS = 3_600_000
# Свежесть сценария: сценарий актуален, пока его свеча — последняя закрытая на своём ТФ.
# Длительность ТФ задана здесь же, с заделом под 5m/15m (следующий этап).
TF_MS = {"5m": 5 * 60_000, "15m": 15 * 60_000, "1h": HOUR_MS, "4h": 4 * HOUR_MS, "1d": 24 * HOUR_MS}
MIN_NET_RR = 1.0                    # R:R после комиссий фьючерсного профиля ниже этого — не открываем
SETUP_SIDE = {"LONG SETUP": "long", "SHORT SETUP": "short"}
KEY_ON = "futures_auto"
KEY_LEV, KEY_MODE, KEY_SIZE, KEY_ENTRY = ("futures_auto_leverage", "futures_auto_size_mode",
                                          "futures_auto_size", "futures_auto_entry")
KEY_MIG = "fut_auto_key_v2"         # метка миграции на ключ по свече: до неё текущие сценарии помечаются обработанными
DEFAULTS = {"leverage": 1, "size_mode": "usd", "size": 10.0, "entry": "market"}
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
        size = float(get(KEY_SIZE, str(DEFAULTS["size"])))
    except ValueError:
        size = DEFAULTS["size"]
    return {"enabled": get(KEY_ON, "off") == "on",
            "leverage": int(lev) if lev.isdigit() and int(lev) in F.LEVERAGES else DEFAULTS["leverage"],
            "size_mode": mode if mode in ("usd", "pct") else DEFAULTS["size_mode"],
            "size": size if size > 0 else DEFAULTS["size"],
            "entry": entry if entry in ("market", "limit") else DEFAULTS["entry"],
            "tfs": list(TFS), "symbols": list(F.SYMBOLS)}


def set_settings(j, *, enabled: bool | None = None, leverage=None, size_mode: str | None = None,
                 size=None, entry: str | None = None, by: str = "") -> dict:
    if enabled is not None and not isinstance(enabled, bool):
        raise F.FuturesError("переключатель автоторговли: true или false")
    if leverage is not None:
        leverage = int(F._num(leverage, "плечо"))  # noqa: SLF001
        if leverage not in F.LEVERAGES:
            raise F.FuturesError("плечо: " + ", ".join(f"{x}x" for x in F.LEVERAGES))
    if size_mode is not None and size_mode not in ("usd", "pct"):
        raise F.FuturesError("размер входа: usd (сумма $) или pct (процент депозита)")
    if size is not None:
        size = float(F._num(size, "размер"))  # noqa: SLF001
        limit_pct = (size_mode or settings(j)["size_mode"]) == "pct"
        if size <= 0 or (limit_pct and size > 100):
            raise F.FuturesError("размер: сумма больше 0; процент от депозита — от 0 до 100")
    if entry is not None and entry not in ("market", "limit"):
        raise F.FuturesError("вход: market (рынок) или limit (лимит)")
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
    return settings(j)


def candidates(coins: dict) -> list[dict]:
    """Сценарии 4H/1D по основным монетам. Берутся только LONG SETUP и SHORT SETUP с корректными уровнями.
    Ключ — по времени закрытия свечи ТФ (last_close_ms), а не по часу скана."""
    out = []
    for sym in F.SYMBOLS:
        st = coins.get(sym) or {}
        for tf in TFS:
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
                        "key": f"{sym}:{tf}:{side}:{last}"})
    return out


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


def _log_retry(j, c: dict, detail: str, now_ms: int) -> None:
    """Временный отказ: сценарий остаётся доступным. Проход идёт каждые 15 с, поэтому в журнал пишется
    только первая причина и смена причины, а не каждый повтор."""
    key = "fut_auto_try:" + c["key"]
    prev = j.get_setting(key)
    if prev and prev["value"] == detail[:300]:
        return
    j.set_setting(key, detail[:300], "agent")
    _log(j, c, "refused", "временный отказ, повтор позже: " + detail, now_ms)


def run(j, quotes: dict, *, clock=time.time) -> dict:
    """Один проход автоторговли. Возвращает сводку; при выключенном переключателе ничего не делает.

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
    cands = candidates(j.coins())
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
    active = {r[0] for r in j._db().execute(  # noqa: SLF001
        "SELECT symbol FROM futures_positions WHERE status IN ('open','pending_limit')").fetchall()}
    counts = {"opened": 0, "refused": 0, "skipped": 0, "errors": 0}
    for c in cands:
        claim = "fut_auto:" + c["key"]
        if j.get_setting(claim):
            continue                                   # сценарий уже исполнен или окончательно отклонён
        age = now - c["last_close_ms"]
        if c["last_close_ms"] <= 0 or age >= TF_MS[c["tf"]]:
            # устарел: свеча уже не последняя закрытая на своём ТФ; для этого ключа это не изменится
            j.set_setting(claim, "stale", "agent")
            counts["refused"] += 1
            what = ("нет времени закрытия свечи" if c["last_close_ms"] <= 0 else
                    f"сценарий устарел: свеча закрылась {age / HOUR_MS:.1f} ч назад, "
                    f"допустимо для {c['tf']} — до {TF_MS[c['tf']] / HOUR_MS:g} ч")
            _log(j, c, "refused", what, now)
            continue
        if c["symbol"] in active:
            counts["skipped"] += 1
            continue                                   # на монете уже есть активная позиция
        rr = _futures_rr(c, quotes, cfg["entry"], profile)
        if rr is not None and rr < MIN_NET_RR:
            # временная причина: рыночная цена входа меняется, поэтому сценарий не списывается
            counts["refused"] += 1
            _log_retry(j, c, f"R:R после комиссий фьючерсов ниже {MIN_NET_RR:g}: сделка не открывается", now)
            continue
        try:
            r = sim.open(symbol=c["symbol"], side=c["side"], leverage=cfg["leverage"], size_mode=cfg["size_mode"],
                         size=cfg["size"], stop=c["stop"], take=c["take"], entry_mode=cfg["entry"],
                         limit_price=c["entry"] if cfg["entry"] == "limit" else None, quotes=quotes,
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
        rr_txt = "—" if rr is None else f"{rr:.2f}".replace(".", ",")
        _log(j, c, "opened", f"позиция {r['position_id']}, статус {r['status']}, стратегия {c['strategy'] or '—'}, "
                             f"R:R после комиссий {rr_txt}", now)
    return {"status": "error" if counts["errors"] else "ok", **counts}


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
