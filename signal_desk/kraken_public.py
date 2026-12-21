"""Рыночные данные фьючерсного контура: Kraken (публичный REST, без ключей) — основной источник, Alpaca — резерв.

Kraken: `https://api.kraken.com/0/public/Ticker` (лучшие bid/ask и последняя сделка всех 10 монет одним запросом) и
`/OHLC` (свечи 5M–1D, одна пара на запрос, не больше 720 последних интервалов). Последняя свеча OHLC ещё не закрыта —
она отбрасывается: анализ идёт только по закрытым свечам. Ошибки Kraken приходят в теле ответа (поле `error`) при HTTP 200.
Source Policy: `kraken` — только личный режим владельца (решение владельца 2026-12-21), запросы — внутри owner_scope.

Резерв. Если Kraken не ответил, вернул ошибку или пустой ответ по монете, котировка или свечи берутся у Alpaca
(brokers.alpaca.crypto.CryptoData), а в лог пишется предупреждение. Котировка резерва помечается `fallback: True`:
симулятор исполняет по ней стоп, цель и лимитную заявку только после подтверждения временем (как ненормальный спред),
а агенты по ней новых сделок не открывают — цены разных площадок различаются, и переключение источника не должно
закрывать позиции. `MARKET_DATA_PRIMARY=alpaca` возвращает прежнюю схему (только Alpaca).
R4 и paper-счёт Alpaca этим модулем не пользуются: у них свой источник — Alpaca.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from market_data import source_policy

log = logging.getLogger(__name__)

SOURCE = "kraken"
BASE = "https://api.kraken.com/0/public"
PRIMARY_ENV = "MARKET_DATA_PRIMARY"
PRIMARIES = ("kraken", "alpaca")
#: внутренний символ → (имя пары в запросе, ключ пары в ответе). Проверено AssetPairs 2026-12-21: все online.
PAIRS = {"BTC/USD": ("XBTUSD", "XXBTZUSD"), "ETH/USD": ("ETHUSD", "XETHZUSD"), "SOL/USD": ("SOLUSD", "SOLUSD"),
         "XRP/USD": ("XRPUSD", "XXRPZUSD"), "LINK/USD": ("LINKUSD", "LINKUSD"), "LTC/USD": ("LTCUSD", "XLTCZUSD"),
         "AVAX/USD": ("AVAXUSD", "AVAXUSD"), "DOGE/USD": ("XDGUSD", "XDGUSD"), "UNI/USD": ("UNIUSD", "UNIUSD"),
         "BCH/USD": ("BCHUSD", "BCHUSD")}
INTERVAL_MIN = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
TIMEOUT_S = 8.0
OHLC_GAP_S = 1.05          # публичный API Kraken — около одного запроса в секунду
TICKER_TTL_S = 2.0         # одна котировка всех монет на 2 с: живая страница (5 с), цикл симулятора (15 с), экраны
WARN_EVERY_S = 300.0
LABEL = {"kraken": "Kraken", "alpaca": "Alpaca"}
SOURCE_TEXT = {"kraken": "Kraken (спот, публичные данные) · личный режим владельца · только закрытые свечи",
               "alpaca": "Alpaca Crypto (площадка Alpaca) · личный режим владельца · только закрытые свечи"}


class KrakenError(RuntimeError):
    """Kraken не ответил, ответил ошибкой или не тем форматом."""


def primary() -> str:
    raw = os.environ.get(PRIMARY_ENV, "kraken").strip().lower() or "kraken"
    if raw not in PRIMARIES:
        _warn("env", f"{PRIMARY_ENV}={raw!r} не поддерживается (kraken или alpaca): основной источник — Kraken")
        return "kraken"
    return raw


def label(src: str, primary_: str | None = None) -> str:
    """«Kraken», «Alpaca» или «Alpaca (резерв)» — источник, который фактически дал цену."""
    p = primary_ or primary()
    return LABEL.get(src, src) + ("" if src == p else " (резерв)")


def describe(quotes: dict, primary_: str | None = None) -> str:
    """Подпись источника котировок для экрана: «Kraken» или «Kraken; Alpaca (резерв): LTC, BCH»."""
    p = primary_ or primary()
    if not quotes:
        return "нет котировок"
    fb = sorted(s.split("/")[0] for s, q in quotes.items() if q.get("fallback"))
    if not fb:
        return LABEL[p]
    if len(fb) == len(quotes):
        return label("alpaca", p)
    return f"{LABEL[p]}; {label('alpaca', p)}: {', '.join(fb)}"


_WARNED: dict[str, float] = {}
_WARN_LOCK = threading.Lock()


def _warn(key: str, text: str) -> None:
    """Предупреждение в лог не чаще раза в WARN_EVERY_S на одну причину — без потока одинаковых строк."""
    now = time.monotonic()
    with _WARN_LOCK:
        if now - _WARNED.get(key, -WARN_EVERY_S) < WARN_EVERY_S:
            return
        _WARNED[key] = now
    log.warning(text)


def urllib_get(url: str, timeout: float = TIMEOUT_S) -> tuple[int, object]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "CryptoPilot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — адрес фиксирован (BASE)
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


class KrakenPublic:
    """Клиент публичного API Kraken: тот же интерфейс, что у CryptoData (orderbooks, bars)."""

    _gap_lock = threading.Lock()
    _last_call = 0.0
    _ticker: tuple[float, dict] | None = None
    _ticker_lock = threading.Lock()

    def __init__(self, get=None, *, clock=time.time, sleep=time.sleep, monotonic=time.monotonic):
        self.get, self.clock, self.sleep, self.mono = get or urllib_get, clock, sleep, monotonic

    def _call(self, method: str, params: dict) -> dict:
        source_policy.check(SOURCE, "collect", "spot", host=BASE)
        url = f"{BASE}/{method}?{urllib.parse.urlencode(params)}"
        try:
            status, body = self.get(url, TIMEOUT_S)
        except Exception as exc:                         # noqa: BLE001 — сеть: причина уходит выше как KrakenError
            raise KrakenError(f"{method}: {type(exc).__name__}: {str(exc)[:120]}") from exc
        if status != 200 or not isinstance(body, dict):
            raise KrakenError(f"{method}: HTTP {status}")
        if body.get("error"):
            raise KrakenError(f"{method}: {'; '.join(map(str, body['error']))[:200]}")
        res = body.get("result")
        if not isinstance(res, dict) or not res:
            raise KrakenError(f"{method}: пустой ответ")
        return res

    def _wait_gap(self) -> None:
        with KrakenPublic._gap_lock:
            pause = KrakenPublic._last_call + OHLC_GAP_S - self.mono()
            if pause > 0:
                self.sleep(pause)
            KrakenPublic._last_call = self.mono()

    # ------------------------------------------------------------------ котировки
    def tickers(self) -> dict:
        """Лучшие цены всех монет PAIRS одним запросом (кэш TICKER_TTL_S)."""
        with KrakenPublic._ticker_lock:
            hit = KrakenPublic._ticker
            if hit and self.mono() - hit[0] < TICKER_TTL_S:
                return hit[1]
            res = self._call("Ticker", {"pair": ",".join(a for a, _ in PAIRS.values())})
            now_ms, out = int(self.clock() * 1000), {}
            for sym, (alt, key) in PAIRS.items():
                t = res.get(key) or res.get(alt)
                try:
                    bid, ask, last = float(t["b"][0]), float(t["a"][0]), float(t["c"][0])
                    bid_sz, ask_sz = float(t["b"][2]), float(t["a"][2])
                except (TypeError, KeyError, IndexError, ValueError):
                    continue                                     # пары нет в ответе: по ней — резерв
                if bid <= 0 or ask < bid:
                    continue                                     # перевёрнутая или нулевая котировка — плохой тик
                out[sym] = {"bid": bid, "ask": ask, "last": last, "t_ms": now_ms, "bid_size": bid_sz,
                            "ask_size": ask_sz, "spread_bps": round((ask - bid) / ((ask + bid) / 2) * 1e4, 2)}
            KrakenPublic._ticker = (self.mono(), out)
            return out

    def orderbooks(self, symbols) -> dict:
        allq = self.tickers()
        return {s: allq[s] for s in symbols if s in allq}

    # ------------------------------------------------------------------ свечи
    def ohlc(self, sym: str, tf: str, start_ms: int, end_ms: int | None = None) -> list:
        """[[open_ms, o, h, l, c, v], …] — только закрытые свечи (open + интервал ≤ сейчас), по возрастанию."""
        alt, key = PAIRS[sym]
        step = INTERVAL_MIN[tf] * 60_000
        self._wait_gap()
        res = self._call("OHLC", {"pair": alt, "interval": INTERVAL_MIN[tf], "since": max(0, start_ms // 1000 - 1)})
        raw = res.get(key) or res.get(alt)
        if not isinstance(raw, list):
            raise KrakenError(f"OHLC {alt}: нет ряда в ответе")
        now = int(self.clock() * 1000)
        rows = {}
        for r in raw:
            try:
                t = int(r[0]) * 1000
                o, h, lo, c, v = (float(r[i]) for i in (1, 2, 3, 4, 6))
            except (TypeError, IndexError, ValueError):
                continue
            if t % step or t + step > now or t < start_ms or (end_ms is not None and t > end_ms):
                continue                                         # вне сетки, вне окна или ещё не закрыта
            if min(o, h, lo, c) <= 0 or v < 0 or h < max(o, c, lo) or lo > min(o, c):
                continue                                         # испорченная свеча
            rows[t] = [t, o, h, lo, c, v]
        return [rows[k] for k in sorted(rows)]

    def bars(self, symbols, tf: str, start_ms: int, end_ms: int | None = None, **_) -> dict:
        """{символ: свечи}. Монета, по которой Kraken не ответил, в результат не попадает (причина — в лог)."""
        out = {}
        for s in symbols:
            if s not in PAIRS:
                continue
            try:
                out[s] = self.ohlc(s, tf, start_ms, end_ms)
            except KrakenError as exc:
                _warn(f"ohlc:{s}:{tf}", f"Kraken: свечи {s} {tf} не получены — {exc}")
        return out


class Feed:
    """Kraken с резервом Alpaca (или только Alpaca при MARKET_DATA_PRIMARY=alpaca). Котировки помечены источником."""

    def __init__(self, kraken: KrakenPublic | None = None, alpaca=None, *, primary_: str | None = None):
        self.primary = primary_ or primary()
        self.kraken = kraken or KrakenPublic()
        self._alpaca = alpaca

    @property
    def alpaca(self):
        if self._alpaca is None:
            from brokers.alpaca.crypto import CryptoData
            self._alpaca = CryptoData()
        return self._alpaca

    def orderbooks(self, symbols) -> dict:
        syms = list(symbols)
        if self.primary == "alpaca":
            return {s: {**q, "src": "alpaca"} for s, q in self.alpaca.orderbooks(syms).items()}
        out: dict = {}
        err = None
        try:
            out = {s: {**q, "src": "kraken"} for s, q in self.kraken.orderbooks(syms).items()}
        except Exception as exc:                         # noqa: BLE001 — Kraken недоступен: резерв ниже
            err = exc
        rest = [s for s in syms if s not in out]
        if not rest:
            return out
        why = f"{type(err).__name__}: {str(err)[:160]}" if err else "нет пары в ответе"
        _warn("quotes", f"Kraken: котировки {', '.join(rest)} не получены ({why}) — резерв Alpaca, "
                        "новые сделки агентов по ним не открываются")
        try:
            got = self.alpaca.orderbooks(rest)
        except Exception as exc:                         # noqa: BLE001 — оба источника недоступны
            if not out:
                raise KrakenError(f"котировок нет: Kraken — {why}; Alpaca — {type(exc).__name__}") from exc
            _warn("quotes-alpaca", f"резерв Alpaca: котировки не получены ({type(exc).__name__})")
            return out
        out.update({s: {**q, "src": "alpaca", "fallback": True} for s, q in got.items()})
        return out

    def bars(self, symbols, tf: str, start_ms: int, end_ms: int | None = None, **kw) -> dict:
        """Свечи основного источника. Монеты, по которым он не ответил, отсутствуют — см. fallback_bars."""
        if self.primary == "alpaca":
            return self.alpaca.bars(list(symbols), tf, start_ms, end_ms, **kw)
        return self.kraken.bars(list(symbols), tf, start_ms, end_ms)

    def fallback_bars(self, symbols, tf: str, start_ms: int, end_ms: int | None = None) -> dict:
        """Свечи резерва (Alpaca) — только когда основной источник Kraken; иначе резерва нет."""
        syms = list(symbols)
        if self.primary == "alpaca" or not syms:
            return {}
        _warn(f"bars:{tf}", f"Kraken: свечи {tf} по {', '.join(syms)} не получены — анализ по резерву Alpaca, "
                            "новые сделки агентов по нему не открываются")
        return self.alpaca.bars(syms, tf, start_ms, end_ms)

    def bars_any(self, symbols, tf: str, start_ms: int, end_ms: int | None = None) -> tuple[dict, dict]:
        """(свечи, источник по монете): основной, а где он не ответил — резерв. Для графиков и сверки картинки."""
        syms = list(symbols)
        rows = self.bars(syms, tf, start_ms, end_ms)
        src = {s: self.primary for s in rows}
        miss = [s for s in syms if not rows.get(s)]
        if miss:
            try:
                fb = self.fallback_bars(miss, tf, start_ms, end_ms)
            except Exception as exc:                     # noqa: BLE001 — резерв тоже недоступен: свечей нет
                _warn(f"bars-alpaca:{tf}", f"резерв Alpaca: свечи {tf} не получены ({type(exc).__name__})")
                fb = {}
            for s, r in fb.items():
                if r:
                    rows[s], src[s] = r, "alpaca"
        return rows, src
