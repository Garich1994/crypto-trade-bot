"""Alpaca Crypto: свечи и стакан площадки Alpaca (личный режим владельца) и исполнение на paper-счёте владельца.

Данные — `https://data.alpaca.markets/v1beta3/crypto/us` (Source Policy: `alpaca_crypto`, только в owner_scope).
Только закрытые свечи (open + интервал ≤ сейчас). Свеча есть лишь за интервал, в котором были сделки: у тонких
монет в ряду дыры, и проверка качества (signal_desk.quality) это показывает — дыры не заполняются выдуманными
свечами. Внутридневные свечи API отдаёт страницами примерно по неделе — разбор страниц (`next_page_token`).

Исполнение — ТОЛЬКО `https://paper-api.alpaca.markets` (адрес реальной торговли заблокирован в `brokers.guards`),
ключ должен быть paper-ключом (начинается с `PK`), `ALPACA_CRYPTO_DEMO=0` выключает исполнение полностью.
Цепочка: намерение записывается ДО отправки → рыночная заявка (gtc) с `client_order_id` → ожидание исполнения →
запись цены и количества. Нет ответа на отправку — НЕ повторять вслепую: статус `unknown`/`closing_unknown`,
сверка по `client_order_id` (`reconcile`). Закрытие — продажа по рынку фактически удерживаемого количества
(не больше купленного этой позицией).

Комиссия. Paper-счёт Alpaca удерживает комиссию сам (проверено 2026-12-11 заявкой $10 BTC/USD): при покупке —
монетой (на счёт пришло на 0,25% меньше исполненного количества), при продаже — долларами. Поэтому комиссия входа =
недополученное количество × цена исполнения (сверка позиции до и после заявки); если сверка невозможна — активность
CFEE по заявке, иначе тариф Alpaca Crypto (economics.fees.ALPACA_CRYPTO, taker) от суммы исполнения. Комиссия выхода —
по тарифу (на счёте она списывается долларами вместе с выручкой). Демосчёт Alpaca исполняет по живой котировке, без
влияния на рынок, и не сверяет размер заявки с ликвидностью.
"""
from __future__ import annotations

import hashlib
import math
import os
import time
import urllib.parse

from brokers.alpaca.data import ts_ms
from brokers.alpaca.http import (AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError, RateLimiter, keys_from_env,
                                 urllib_transport)
from brokers.guards import GuardDenied, _env, _no_live, alpaca_trading_base
from market_data import source_policy

SOURCE = "alpaca_crypto"
DATA_BASE = "https://data.alpaca.markets/v1beta3/crypto/us"
PAPER_BASE = "https://paper-api.alpaca.markets"
#: 5m и 15m — только для просмотра графика терминала (signal_desk.terminal_api), сканер их не загружает
TF = {"5m": ("5Min", 300_000), "15m": ("15Min", 900_000), "1h": ("1Hour", 3_600_000), "4h": ("4Hour", 14_400_000),
      "1d": ("1Day", 86_400_000)}
MAX_PAGES = 60
FINAL = ("filled", "canceled", "expired", "rejected")
DEAD = ("canceled", "expired", "rejected", "suspended", "stopped")
WAIT_FILL_S = 8.0                         # ожидание исполнения рыночной заявки после отправки
POLL_S = 0.5
MAX_EXIT_ATTEMPTS = 3
FEE_NOTE = ("демо Alpaca не моделирует влияние на рынок и размер заявки: исполнение по живой котировке; комиссию "
            "paper-счёт удерживает сам — при покупке монетой (0,25% количества), при продаже долларами (0,25%)")
DISABLED_TEXT = "исполнение Alpaca выключено (ALPACA_CRYPTO_DEMO=0)"


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def coid(position_id: str, suffix: str = "") -> str:
    return "cpc-" + hashlib.sha256(position_id.encode()).hexdigest()[:28] + suffix


def pos_symbol(sym: str) -> str:
    """BTC/USD → BTCUSD (так Alpaca называет крипто-позиции)."""
    return sym.replace("/", "")


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


class PublicCaller:
    """Запросы к рыночным данным без ключей (крипто-данные Alpaca публичны), с тем же ограничением частоты."""

    def __init__(self, transport=urllib_transport, limiter: RateLimiter | None = None):
        self.transport, self.limiter = transport, limiter or RateLimiter()

    def call(self, method: str, url: str, *, params: dict | None = None, body=None, ok=(200,)):
        self.limiter.wait()
        status, data = self.transport(method, url, headers={"Accept": "application/json"}, params=params, body=body)
        if status not in ok:
            msg = data.get("message", "") if isinstance(data, dict) else str(data)
            raise AlpacaHTTPError(status, msg)
        return data


class CryptoData:
    def __init__(self, caller=None, *, clock=time.time):
        self.http, self.clock = caller or PublicCaller(), clock

    def _get(self, path: str, params: dict) -> dict:
        source_policy.check(SOURCE, "collect", "spot", host=DATA_BASE)
        return self.http.call("GET", DATA_BASE + path, params=params) or {}

    def bars(self, symbols, tf: str, start_ms: int, end_ms: int | None = None, *, max_pages: int = MAX_PAGES) -> dict:
        """{символ: [[open_ms, o, h, l, c, v], …]} — только закрытые к моменту запроса, по возрастанию времени."""
        name, step = TF[tf]
        now = int(self.clock() * 1000)
        syms = list(symbols)
        out: dict[str, dict] = {s: {} for s in syms}
        params = {"symbols": ",".join(syms), "timeframe": name, "start": _iso(start_ms), "limit": 10000}
        if end_ms is not None:
            params["end"] = _iso(end_ms)
        for _ in range(max_pages):
            d = self._get("/bars", params)
            for s, rows in (d.get("bars") or {}).items():
                if s not in out:
                    continue
                for b in rows or []:
                    t = ts_ms(b["t"])
                    if t % step or t + step > now:                          # вне сетки или ещё не закрыта
                        continue
                    o, h, lo, c, v = (_f(b.get(k)) for k in ("o", "h", "l", "c", "v"))
                    if None in (o, h, lo, c, v) or min(o, h, lo, c) <= 0:
                        continue
                    out[s][t] = [t, o, h, lo, c, v]
            tok = d.get("next_page_token")
            if not tok:
                break
            params = {**params, "page_token": tok}
        return {s: [rows[k] for k in sorted(rows)] for s, rows in out.items()}

    def orderbooks(self, symbols) -> dict:
        """Лучшие цены стакана: {символ: {bid, ask, spread_bps, t_ms, bid_size, ask_size}} (пустой стакан — пропуск)."""
        syms = list(symbols)
        if not syms:
            return {}
        d = self._get("/latest/orderbooks", {"symbols": ",".join(syms)})
        out = {}
        for s, ob in (d.get("orderbooks") or {}).items():
            b, a = (ob.get("b") or [None])[0], (ob.get("a") or [None])[0]
            bid, ask = _f((b or {}).get("p")), _f((a or {}).get("p"))
            if not bid or not ask or ask < bid:
                continue
            out[s] = {"bid": bid, "ask": ask, "spread_bps": round((ask - bid) / ((ask + bid) / 2) * 1e4, 2),
                      "t_ms": ts_ms(ob["t"]) if ob.get("t") else None, "bid_size": _f(b.get("s")),
                      "ask_size": _f(a.get("s"))}
        return out


# ---------------------------------------------------------------------------------------------------- исполнение
class NotConfigured(RuntimeError):
    code = "NOT_CONFIGURED"


class ExecBlocked(RuntimeError):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


def check_paper_key(key: str) -> None:
    if not str(key or "").startswith("PK"):
        raise GuardDenied("NOT_PAPER_KEY", "ключ Alpaca не похож на paper-ключ (PK…) — исполнение запрещено")


def status(env=None) -> dict:
    """Готовность исполнения без сетевых запросов: ключи, paper-ключ, выключатель окружения."""
    e = env if env is not None else os.environ
    if _env("ALPACA_CRYPTO_DEMO", e) == "0":
        return {"configured": False, "locked": True, "text": DISABLED_TEXT}
    try:
        key, _ = keys_from_env(e)
        check_paper_key(key)
        _no_live(e)
    except GuardDenied as x:
        return {"configured": False, "locked": True, "text": str(x)}
    except Exception:                                                 # noqa: BLE001 — нет ключей
        return {"configured": False, "locked": False,
                "text": "не настроено: ключи Alpaca Paper (ALPACA_API_KEY_ID/ALPACA_API_SECRET_KEY) не заданы в .env"}
    return {"configured": True, "locked": False, "text": "ключи Alpaca Paper заданы; заявки — только paper-api"}


class CryptoPaper:
    """Исполнение на paper-счёте Alpaca. ledger — signal_desk.store.Journal (таблица alpaca_positions)."""

    def __init__(self, http: AlpacaHTTP, ledger, *, fee_taker: float, env=None, clock=time.time, sleep=time.sleep,
                 key: str | None = None):
        self.http, self.ledger, self.fee_taker = http, ledger, float(fee_taker)
        self.env, self.clock, self.sleep = env, clock, sleep
        if key is not None:
            check_paper_key(key)

    @classmethod
    def from_env(cls, ledger, *, fee_taker: float, env=None, transport=urllib_transport, **kw) -> "CryptoPaper":
        e = env if env is not None else os.environ
        st = status(e)
        if not st["configured"]:
            raise NotConfigured(st["text"])
        key, secret = keys_from_env(e)
        return cls(AlpacaHTTP(key, secret, transport=transport), ledger, fee_taker=fee_taker, env=e, key=key, **kw)

    def __repr__(self) -> str:
        return "CryptoPaper(keys=***)"

    # ------------------------------------------------------------------ базовые операции
    def _base(self) -> str:
        if _env("ALPACA_CRYPTO_DEMO", self.env) == "0":
            raise GuardDenied("DISABLED", DISABLED_TEXT)
        base = alpaca_trading_base(PAPER_BASE, env=self.env, require_enabled=False)
        source_policy.check(SOURCE, "private_reference", "spot", host=base)
        return base

    def _now(self) -> int:
        return int(self.clock() * 1000)

    def account(self) -> dict:
        a = self.http.call("GET", f"{self._base()}/v2/account") or {}
        return {k: (_f(a.get(k)) if k in ("cash", "equity", "last_equity", "buying_power",
                                          "non_marginable_buying_power", "long_market_value") else a.get(k))
                for k in ("status", "crypto_status", "trading_blocked", "account_blocked", "cash", "equity",
                          "last_equity", "buying_power", "non_marginable_buying_power", "long_market_value")}

    def _check_account(self) -> dict:
        a = self.account()
        if a.get("trading_blocked") or a.get("account_blocked"):
            raise GuardDenied("ACCOUNT_BLOCKED", "торговля на paper-счёте заблокирована")
        if a.get("crypto_status") != "ACTIVE":
            raise GuardDenied("CRYPTO_OFF", f"крипто на paper-счёте не активно ({a.get('crypto_status')})")
        return a

    def _by_coid(self, c: str) -> dict | None:
        try:
            return self.http.call("GET", f"{self._base()}/v2/orders:by_client_order_id", params={"client_order_id": c})
        except AlpacaHTTPError as e:
            if e.status == 404:
                return None
            raise

    def _order(self, order_id: str) -> dict:
        return self.http.call("GET", f"{self._base()}/v2/orders/{urllib.parse.quote(order_id, safe='')}")

    def held_qty(self, symbol: str) -> float:
        try:
            p = self.http.call("GET", f"{self._base()}/v2/positions/{pos_symbol(symbol)}")
        except AlpacaHTTPError as e:
            if e.status == 404:
                return 0.0
            raise
        return _f((p or {}).get("qty_available")) if _f((p or {}).get("qty_available")) is not None \
            else (_f((p or {}).get("qty")) or 0.0)

    def _wait(self, order: dict) -> dict:
        deadline = self.clock() + WAIT_FILL_S
        o = order
        while o.get("status") not in FINAL and self.clock() < deadline:
            self.sleep(POLL_S)
            o = self._order(o["id"])
        return o

    def _fee(self, o: dict) -> tuple[float, str]:
        """Комиссия заявки: начисленная paper-счётом (CFEE по этой заявке) или по тарифу от суммы исполнения."""
        notional = (_f(o.get("filled_qty")) or 0.0) * (_f(o.get("filled_avg_price")) or 0.0)
        try:
            acts = self.http.call("GET", f"{self._base()}/v2/account/activities/CFEE",
                                  params={"direction": "desc", "page_size": 50}) or []
        except (AlpacaHTTPError, AlpacaNetworkError):
            acts = []
        got = [a for a in acts if isinstance(a, dict) and a.get("order_id") == o.get("id")]
        if got:
            usd = 0.0
            for a in got:
                q, p = abs(_f(a.get("qty")) or 0.0), _f(a.get("price"))
                net = _f(a.get("net_amount"))
                usd += abs(net) if net else (q * p if p else q * (_f(o.get("filled_avg_price")) or 0.0))
            return round(usd, 6), "alpaca"
        return round(notional * self.fee_taker, 6), "тариф"

    # ------------------------------------------------------------------ открытие
    def open(self, *, position_id: str, symbol: str, usd: float, stop: float, take: float, strategy: str,
             version: str, tf: str | None = None, setup_id: str | None = None, deadline_ms: int | None = None,
             reason: str = "") -> dict:
        base = self._base()
        self._check_account()
        c = coid(position_id)
        fresh = self.ledger.apos_insert({
            "position_id": position_id, "symbol": symbol, "strategy": strategy, "version": version, "tf": tf,
            "setup_id": setup_id, "usd": float(usd), "stop": float(stop), "take": float(take),
            "deadline_ms": deadline_ms, "status": "pending", "entry_coid": c, "opened_at_ms": self._now(),
            "reason": reason})
        if not fresh:
            raise ExecBlocked("DUPLICATE", "позиция с таким id уже создавалась — повтор не отправляется")
        try:
            held0 = self.held_qty(symbol)                                 # для сверки удержанной монетой комиссии
        except (AlpacaHTTPError, AlpacaNetworkError):
            held0 = None
        body = {"symbol": symbol, "side": "buy", "type": "market", "time_in_force": "gtc",
                "notional": f"{float(usd):.2f}", "client_order_id": c}
        try:
            o = self.http.call("POST", f"{base}/v2/orders", body=body)
        except AlpacaNetworkError:
            self.ledger.apos_update(position_id, status="unknown", detail="нет ответа на отправку — сверка по client_order_id")
            return {"status": "unknown", "position_id": position_id}
        except AlpacaHTTPError as e:
            self.ledger.apos_update(position_id, status="rejected", detail=str(e)[:300], closed_at_ms=self._now())
            raise ExecBlocked("REJECTED", f"заявка отклонена Alpaca: {e}") from None
        return self._after_entry(position_id, o, held0=held0)

    def _entry_fee(self, o: dict, symbol: str, held0: float | None) -> tuple[float, str, float]:
        """(комиссия $, источник, количество на счёте). Удержанная монетой комиссия уменьшает количество позиции:
        закрывается ровно полученное количество (на общем счёте не задевает другие позиции по той же монете)."""
        qty, px = _f(o.get("filled_qty")) or 0.0, _f(o.get("filled_avg_price")) or 0.0
        if held0 is not None and qty > 0:
            try:
                got = self.held_qty(symbol) - held0
            except (AlpacaHTTPError, AlpacaNetworkError):
                got = None
            if got is not None and 0 < got < qty * (1 - 1e-9) and (qty - got) / qty < 0.05:
                return round((qty - got) * px, 6), "удержано монетой", got
        return (*self._fee(o), qty)

    def _after_entry(self, position_id: str, o: dict, held0: float | None = None) -> dict:
        try:
            o = self._wait(o)
        except (AlpacaHTTPError, AlpacaNetworkError):
            pass
        st = o.get("status")
        if st == "filled" or (st in DEAD and (_f(o.get("filled_qty")) or 0) > 0):
            qty, px = _f(o.get("filled_qty")) or 0.0, _f(o.get("filled_avg_price")) or 0.0
            fee, src, held = self._entry_fee(o, o.get("symbol") or self.ledger.apos_get(position_id)["symbol"], held0)
            note = f"; на счёт пришло {held:.9g}" if held != qty else ""
            self.ledger.apos_update(position_id, status="open", entry_order_id=o.get("id"), qty=held, entry_price=px,
                                    entry_fee=fee, fee_source=src, detail=f"исполнено: {qty:.9g} по {px:.9g}{note}")
            return {"status": "open", "position_id": position_id, "qty": held, "filled_qty": qty, "price": px,
                    "fee": fee, "fee_source": src}
        if st in DEAD:
            self.ledger.apos_update(position_id, status="rejected", entry_order_id=o.get("id"),
                                    detail=f"заявка {st} без исполнения", closed_at_ms=self._now())
            return {"status": "rejected", "position_id": position_id, "text": f"заявка {st} без исполнения"}
        self.ledger.apos_update(position_id, status="pending", entry_order_id=o.get("id"),
                                detail=f"заявка {st}: ждёт исполнения, сверка каждую минуту")
        return {"status": "pending", "position_id": position_id}

    # ------------------------------------------------------------------ закрытие
    def close(self, position_id: str, reason: str) -> dict:
        p = self.ledger.apos_get(position_id)
        if p is None or p["status"] not in ("open", "closing"):
            raise ExecBlocked("NOT_OPEN", "открытой позиции Alpaca с таким id нет")
        base = self._base()
        if p["exit_attempts"] >= MAX_EXIT_ATTEMPTS:
            raise ExecBlocked("EXIT_ATTEMPTS", "три попытки закрытия не удались — нужна проверка владельцем")
        held = self.held_qty(p["symbol"])
        qty = min(held, float(p["qty"] or 0.0))
        if qty <= 0:
            self.ledger.apos_update(position_id, status="closed", closed_at_ms=self._now(), exit_reason=reason,
                                    detail="на счёте нет количества этой монеты — позиция закрыта без продажи "
                                           "(проверить вручную)")
            return {"status": "closed", "position_id": position_id, "qty": 0.0, "note": "нет количества на счёте"}
        n = int(p["exit_attempts"]) + 1
        c = p["entry_coid"] + ("-x" if n == 1 else f"-x{n}")
        self.ledger.apos_update(position_id, status="closing", exit_coid=c, exit_attempts=n, exit_reason=reason,
                                exit_sent_ms=self._now())
        body = {"symbol": p["symbol"], "side": "sell", "type": "market", "time_in_force": "gtc",
                "qty": f"{qty:.9f}".rstrip("0").rstrip("."), "client_order_id": c}
        try:
            o = self.http.call("POST", f"{base}/v2/orders", body=body)
        except AlpacaNetworkError:
            self.ledger.apos_update(position_id, status="closing_unknown",
                                    detail="нет ответа на заявку закрытия — сверка по client_order_id")
            return {"status": "closing_unknown", "position_id": position_id}
        except AlpacaHTTPError as e:
            self.ledger.apos_update(position_id, status="open", detail=f"закрытие отклонено: {e}"[:300])
            raise ExecBlocked("REJECTED", f"заявка закрытия отклонена Alpaca: {e}") from None
        return self._after_exit(position_id, o)

    def _after_exit(self, position_id: str, o: dict) -> dict:
        try:
            o = self._wait(o)
        except (AlpacaHTTPError, AlpacaNetworkError):
            pass
        st = o.get("status")
        filled = _f(o.get("filled_qty")) or 0.0
        if st == "filled" or (st in DEAD and filled > 0):
            p = self.ledger.apos_get(position_id)
            px = _f(o.get("filled_avg_price")) or 0.0
            fee, src = self._fee(o)
            entry_qty, entry = float(p["qty"] or 0.0), float(p["entry_price"] or 0.0)
            gross = filled * (px - entry)
            entry_fee = float(p["entry_fee"] or 0.0) * (filled / entry_qty if entry_qty else 1.0)
            net = gross - entry_fee - fee
            self.ledger.apos_update(position_id, status="closed", exit_order_id=o.get("id"), exit_qty=filled,
                                    exit_price=px, exit_fee=fee, gross_usd=round(gross, 6), net_usd=round(net, 6),
                                    closed_at_ms=self._now(), fee_source=f"вход: {p['fee_source']}; выход: {src}",
                                    detail=f"закрыто: {filled:.9g} по {px:.9g}")
            return {"status": "closed", "position_id": position_id, "qty": filled, "price": px, "fee": fee,
                    "gross_usd": gross, "net_usd": net}
        if st in DEAD:
            self.ledger.apos_update(position_id, status="open", detail=f"заявка закрытия {st} — повтор в следующую минуту")
            return {"status": "open", "position_id": position_id, "text": f"заявка закрытия {st}"}
        self.ledger.apos_update(position_id, exit_order_id=o.get("id"), detail=f"заявка закрытия {st}: ждёт исполнения")
        return {"status": "closing", "position_id": position_id}

    # ------------------------------------------------------------------ сверка
    def reconcile(self) -> dict:
        """Позиции с неизвестным исходом сверяются с брокером по client_order_id (без повторной отправки)."""
        done = []
        for p in self.ledger.apos_list(("pending", "unknown", "closing", "closing_unknown")):
            pid = p["position_id"]
            try:
                if p["status"] in ("pending", "unknown"):
                    o = self._by_coid(p["entry_coid"])
                    if o is None:
                        if self._now() - int(p["opened_at_ms"]) > 120_000:
                            self.ledger.apos_update(pid, status="rejected", closed_at_ms=self._now(),
                                                    detail="заявка у брокера не найдена — не была принята")
                            done.append((pid, "rejected"))
                        continue
                    done.append((pid, self._after_entry(pid, o)["status"]))
                else:
                    o = self._by_coid(p["exit_coid"]) if p["exit_coid"] else None
                    if o is None:
                        if self._now() - int(p["exit_sent_ms"] or p["opened_at_ms"]) > 120_000:
                            self.ledger.apos_update(pid, status="open", detail="заявка закрытия у брокера не найдена "
                                                                               "— позиция открыта, повтор закрытия")
                            done.append((pid, "open"))
                        continue
                    done.append((pid, self._after_exit(pid, o)["status"]))
            except (AlpacaHTTPError, AlpacaNetworkError) as e:
                done.append((pid, f"ошибка сверки: {e}"[:120]))
        return {"reconciled": done}
