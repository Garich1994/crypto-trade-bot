"""Arbitrage Analyst — расчётное ядро (кросс-биржевой, треугольный, CEX–DEX, DEX–DEX).

Что делает: по стаканам/пулам считает, остаётся ли расхождение цен после ВСЕХ издержек — комиссий каждой ноги,
проскальзывания по глубине (проход по уровням стакана / кривой AMM), платы за вывод/перевод, газа, буфера на
движение цены за время задержки между ногами, — и сколько капитала нужно держать заранее на каждой площадке.

Чего не делает: не получает котировки сам, не исполняет и не готовит ордера. Реальные расхождения не
показываются, пока нет двух разрешённых текущих источников (см. `data_readiness`): синтетические данные
помечаются `synthetic=True`, и результат с ними всегда подписан «СИНТЕТИКА». Найденное расхождение — расчёт,
не прогноз и не рекомендация.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

Z_LATENCY = 2.0          # буфер задержки: z·σ·√t (σ — волатильность в долях за секунду)


@dataclass(frozen=True)
class Book:
    venue: str
    symbol: str                                   # BASE/QUOTE, напр. BTC/USD
    bids: tuple[tuple[float, float], ...]         # (цена, кол-во base), лучшие первыми
    asks: tuple[tuple[float, float], ...]
    ts_ms: int
    source: str
    synthetic: bool = False

    def __post_init__(self):
        for side, levels, desc in (("bids", self.bids, True), ("asks", self.asks, False)):
            prices = [p for p, _ in levels]
            if any((not math.isfinite(p)) or p <= 0 or (not math.isfinite(q)) or q <= 0 for p, q in levels):
                raise ValueError(f"{self.venue} {side}: некорректный уровень")
            if prices != sorted(prices, reverse=desc):
                raise ValueError(f"{self.venue} {side}: уровни не упорядочены")
        if self.bids and self.asks and self.bids[0][0] >= self.asks[0][0]:
            raise ValueError(f"{self.venue}: перекрещенный стакан")

    @property
    def base(self) -> str:
        return self.symbol.split("/")[0]

    @property
    def quote(self) -> str:
        return self.symbol.split("/")[1]


@dataclass(frozen=True)
class Pool:
    """AMM x·y=k (Uniswap v2-подобный). reserve_base/reserve_quote — резервы, fee — комиссия пула."""
    venue: str
    symbol: str
    reserve_base: float
    reserve_quote: float
    fee: float = 0.003
    ts_ms: int = 0
    source: str = ""
    synthetic: bool = False

    def __post_init__(self):
        if min(self.reserve_base, self.reserve_quote) <= 0 or not (0 <= self.fee < 0.1):
            raise ValueError(f"{self.venue}: некорректный пул")

    def buy_base(self, quote_in: float) -> float:
        dx = quote_in * (1 - self.fee)
        return self.reserve_base * dx / (self.reserve_quote + dx)

    def sell_base(self, base_in: float) -> float:
        dx = base_in * (1 - self.fee)
        return self.reserve_quote * dx / (self.reserve_base + dx)

    @property
    def mid(self) -> float:
        return self.reserve_quote / self.reserve_base


@dataclass(frozen=True)
class LegCosts:
    taker_fee: float                  # доля
    withdraw_fee_base: float = 0.0    # плата за вывод base для ребаланса (в единицах base)
    gas_usd: float = 0.0              # для DEX-ноги
    latency_s: float = 0.5            # задержка исполнения ноги


@dataclass
class ArbResult:
    kind: str
    status: str                         # opportunity | no_opportunity | insufficient_depth
    synthetic: bool
    size_base: float = 0.0
    gross_usd: float = 0.0
    fees_usd: float = 0.0
    transfer_usd: float = 0.0
    gas_usd: float = 0.0
    latency_buffer_usd: float = 0.0
    net_usd: float = 0.0
    net_bps: float = 0.0
    capital_usd: float = 0.0
    legs: list = field(default_factory=list)
    risks: list = field(default_factory=list)
    label: str = ""

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        for k in ("size_base", "gross_usd", "fees_usd", "transfer_usd", "gas_usd", "latency_buffer_usd", "net_usd",
                  "capital_usd"):
            d[k] = round(d[k], 6)
        d["net_bps"] = round(d["net_bps"], 2)
        return d


RISKS_COMMON = ("ноги исполняются не одновременно: цена может уйти за время задержки (учтено буфером, не устранено)",
                "стакан меняется: глубина на момент расчёта не гарантирована",
                "частичное исполнение одной ноги оставляет открытую позицию")


def walk(levels, qty: float) -> tuple[float, float]:
    """Проход по уровням: сколько base реально исполнится и на какую сумму quote."""
    got, cost = 0.0, 0.0
    for p, q in levels:
        take = min(q, qty - got)
        if take <= 0:
            break
        got += take
        cost += take * p
    return got, cost


def walk_quote(levels, quote_amt: float) -> tuple[float, float]:
    """Покупка base на сумму quote по asks: (base получено, quote потрачено)."""
    base, spent = 0.0, 0.0
    for p, q in levels:
        room = quote_amt - spent
        if room <= 1e-12:
            break
        take = min(q, room / p)
        base += take
        spent += take * p
    return base, spent


def _label(synth: bool) -> str:
    return ("СИНТЕТИКА — проверка расчёта, не рыночные данные" if synth else
            "Расчёт по разрешённым данным; не прогноз и не рекомендация")


def _sizes(max_qty: float, n: int = 40) -> list[float]:
    return [max_qty * (i / n) for i in range(1, n + 1)]


def cross_exchange(buy: Book, sell: Book, buy_costs: LegCosts, sell_costs: LegCosts, *, vol_per_s: float,
                   max_base: float | None = None, rebalance_by_transfer: bool = True) -> ArbResult:
    """Купить base на `buy` (по asks), продать на `sell` (по bids). Капитал заранее на обеих площадках."""
    if buy.symbol != sell.symbol:
        raise ValueError("разные инструменты")
    synth = buy.synthetic or sell.synthetic
    depth = min(sum(q for _, q in buy.asks), sum(q for _, q in sell.bids))
    if depth <= 0:
        return ArbResult("cross_exchange", "insufficient_depth", synth, label=_label(synth))
    cap = min(depth, max_base) if max_base else depth
    lat = max(buy_costs.latency_s, sell_costs.latency_s)
    best = None
    for q in _sizes(cap):
        _, cost = walk(buy.asks, q)
        _, proceeds = walk(sell.bids, q)
        mid = (buy.asks[0][0] + sell.bids[0][0]) / 2
        fees = cost * buy_costs.taker_fee + proceeds * sell_costs.taker_fee
        transfer = buy_costs.withdraw_fee_base * mid if rebalance_by_transfer else 0.0
        buffer = Z_LATENCY * vol_per_s * math.sqrt(lat) * q * mid
        net = proceeds - cost - fees - transfer - buffer
        r = ArbResult("cross_exchange", "opportunity" if net > 0 else "no_opportunity", synth, q, proceeds - cost,
                      fees, transfer, 0.0, buffer, net, net / cost * 1e4 if cost else 0.0,
                      cost * (1 + buy_costs.taker_fee) + q * mid,
                      [{"venue": buy.venue, "side": "buy", "base": q, "quote": cost},
                       {"venue": sell.venue, "side": "sell", "base": q, "quote": proceeds}],
                      list(RISKS_COMMON) + ["перевод base между площадками занимает время; до ребаланса "
                                            "капитал заморожен на обеих"], _label(synth))
        if best is None or r.net_usd > best.net_usd:
            best = r
    if best.net_usd <= 0:
        best.status = "no_opportunity"
    return best


def triangular(books: list[tuple[Book, str]], start_quote: float, costs: LegCosts, *, vol_per_s: float) -> ArbResult:
    """Цикл на одной площадке, напр. [(BTC/USD,'buy'), (ETH/BTC,'buy'), (ETH/USD,'sell')] начиная с USD."""
    if len(books) != 3:
        raise ValueError("треугольный цикл — ровно три ноги")
    synth = any(b.synthetic for b, _ in books)
    if len({b.venue for b, _ in books}) != 1:
        raise ValueError("треугольный цикл — на одной площадке")
    amt, fees_q, legs = start_quote, 0.0, []
    unit = start_quote                                     # для перевода комиссий в стартовую валюту
    for b, side in books:
        if side == "buy":
            base, spent = walk_quote(b.asks, amt)
            if spent < amt * 0.999:
                return ArbResult("triangular", "insufficient_depth", synth, label=_label(synth))
            fee = base * costs.taker_fee
            legs.append({"symbol": b.symbol, "side": "buy", "in": amt, "out": base - fee})
            fees_q += fee / base * unit if base else 0
            amt = base - fee
        elif side == "sell":
            got, proceeds = walk(b.bids, amt)
            if got < amt * 0.999:
                return ArbResult("triangular", "insufficient_depth", synth, label=_label(synth))
            fee = proceeds * costs.taker_fee
            legs.append({"symbol": b.symbol, "side": "sell", "in": amt, "out": proceeds - fee})
            fees_q += fee / proceeds * unit if proceeds else 0
            amt = proceeds - fee
        else:
            raise ValueError("сторона ноги — buy или sell")
    buffer = Z_LATENCY * vol_per_s * math.sqrt(3 * costs.latency_s) * start_quote
    net = amt - start_quote - buffer
    return ArbResult("triangular", "opportunity" if net > 0 else "no_opportunity", synth, 0.0,
                     amt + fees_q - start_quote, fees_q, 0.0, 0.0, buffer, net, net / start_quote * 1e4, start_quote,
                     legs, list(RISKS_COMMON) + ["три ноги последовательно — риск задержки утроен"], _label(synth))


def _amm_search(fn, cap: float, n: int = 60):
    best = None
    for x in _sizes(cap, n):
        v = fn(x)
        if best is None or v[0] > best[0]:
            best = v
    return best


def cex_dex(book: Book, pool: Pool, cex: LegCosts, dex: LegCosts, *, vol_per_s: float,
            max_quote: float, mev_buffer_bps: float = 10.0) -> ArbResult:
    """Оба направления: купить на CEX → продать в пул, или купить в пуле → продать на CEX. Газ, комиссия пула,
    буфер на MEV/сэндвич и задержку блока учитываются."""
    synth = book.synthetic or pool.synthetic

    def a_to_b(q_in):          # CEX buy → DEX sell
        base, spent = walk_quote(book.asks, q_in)
        if spent < q_in * 0.999:
            return (-1e18, None)
        fee = spent * cex.taker_fee
        out = pool.sell_base(base)
        return _amm_tail("cex→dex", spent, fee, out, base, book, pool, cex, dex, vol_per_s, mev_buffer_bps)

    def b_to_a(q_in):          # DEX buy → CEX sell
        base = pool.buy_base(q_in)
        got, proceeds = walk(book.bids, base)
        if got < base * 0.999:
            return (-1e18, None)
        fee = proceeds * cex.taker_fee
        return _amm_tail("dex→cex", q_in, fee, proceeds, base, book, pool, cex, dex, vol_per_s, mev_buffer_bps)

    cands = [v for v in (_amm_search(a_to_b, max_quote), _amm_search(b_to_a, max_quote)) if v and v[1]]
    if not cands:
        return ArbResult("cex_dex", "insufficient_depth", synth, label=_label(synth))
    r = max(cands, key=lambda v: v[0])[1]
    r.synthetic, r.label = synth, _label(synth)
    return r


def _amm_tail(direction, spent, cex_fee, out, base, book, pool, cex, dex, vol, mev_bps):
    mid = book.bids[0][0]
    pool_fee_usd = base * mid * pool.fee
    buffer = Z_LATENCY * vol * math.sqrt(max(cex.latency_s, dex.latency_s)) * spent + spent * mev_bps / 1e4
    net = out - spent - cex_fee - dex.gas_usd - buffer
    r = ArbResult("cex_dex", "opportunity" if net > 0 else "no_opportunity", False, base, out - spent,
                  cex_fee + pool_fee_usd, 0.0, dex.gas_usd, buffer, net, net / spent * 1e4, spent + base * mid,
                  [{"direction": direction, "base": base, "spent_quote": spent, "received_quote": out}],
                  list(RISKS_COMMON) + ["транзакция в сети может не попасть в блок или быть опережена (MEV)",
                                        "газ меняется между расчётом и отправкой",
                                        "комиссия пула уже в кривой AMM (поле fees включает её для наглядности)"])
    return (net, r)


def dex_dex(p1: Pool, p2: Pool, d1: LegCosts, d2: LegCosts, *, vol_per_s: float, max_quote: float,
            atomic: bool = False, mev_buffer_bps: float = 10.0) -> ArbResult:
    """Купить в пуле с меньшей ценой, продать в пуле с большей. atomic=True — одна транзакция (одна плата газа,
    нет риска задержки между ногами; остаётся риск неисполнения/MEV)."""
    synth = p1.synthetic or p2.synthetic
    lo, hi, clo, chi = (p1, p2, d1, d2) if p1.mid <= p2.mid else (p2, p1, d2, d1)
    gas = max(clo.gas_usd, chi.gas_usd) if atomic else clo.gas_usd + chi.gas_usd

    def f(q_in):
        base = lo.buy_base(q_in)
        out = hi.sell_base(base)
        buffer = q_in * mev_buffer_bps / 1e4 + (0 if atomic else Z_LATENCY * vol_per_s *
                                                math.sqrt(max(clo.latency_s, chi.latency_s)) * q_in)
        net = out - q_in - gas - buffer
        return (net, ArbResult("dex_dex", "opportunity" if net > 0 else "no_opportunity", synth, base, out - q_in,
                               base * lo.mid * lo.fee + base * hi.mid * hi.fee, 0.0, gas, buffer, net,
                               net / q_in * 1e4, q_in,
                               [{"buy_pool": lo.venue, "sell_pool": hi.venue, "base": base, "in": q_in, "out": out}],
                               list(RISKS_COMMON[1:]) + ["MEV/опережение транзакции", "смарт-контрактный риск пула"],
                               _label(synth)))
    return _amm_search(f, max_quote)[1]


def data_readiness(policy=None) -> dict:
    """Готовность к работе на реальных данных: нужны ≥2 разрешённых ТЕКУЩИХ источника котировок с правом
    исследования, по площадкам, доступным владельцу. Возвращает конкретный блокер."""
    from market_data import source_policy as sp
    policy = policy or sp
    venues = {}
    for src in ("gemini", "binance", "kraken", "coinbase", "bitstamp", "binance_us"):
        ok, why = policy.decision(src, "research", "spot")
        venues[src] = {"research": ok, "reason": why}
    usable = [s for s, v in venues.items() if v["research"] and s != "binance"]
    blockers = []
    if len(usable) < 2:
        blockers.append("нет двух разрешённых текущих источников котировок по площадкам, доступным владельцу: "
                        f"разрешено исследование только {usable or ['—']}; Binance — исторические данные для "
                        "исследований, но площадка недоступна оператору из США и не годится как нога арбитража")
    blockers.append("CEX–DEX и DEX–DEX: нужен разрешённый источник состояний пулов (RPC с условиями, допускающими "
                    "такое использование) и оценка газа; публичный RPC в Source Policy разрешён только для "
                    "свечей DEX-аналитика, не для торговых расчётов в реальном времени")
    return {"ready": False, "venues": venues, "blockers": blockers,
            "allowed_now": "архитектура и расчёты на синтетических данных (тесты)"}
