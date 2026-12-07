"""Data Quality Engine: проверки качества рыночных данных с явными статусами и причинами.

Статусы (`QualityReport.status`):
- `ok`        — замечаний нет;
- `warning`   — есть особенности (аномальный скачок, низкая ликвидность), данные пригодны с оговоркой;
- `degraded`  — есть пропуски/дубли/расхождения: для аналитики с пометкой, для бэктеста — только после разбора;
- `rejected`  — данные непригодны (некорректные значения, метки из будущего, устарели для операции).

Важно:
- реальные аномальные движения НЕ удаляются: скачок помечается `ANOMALY_JUMP` (warning) и остаётся в данных;
- качество данных — это НЕ вероятность успешной сделки и не оценка «сетапа».
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from market_data.models import Candle, Instrument, Quote, now_ms, tf_ms
from market_data.symbols import same_quote

SEVERITY = {"ok": 0, "warning": 1, "degraded": 2, "rejected": 3}

# Код → уровень серьёзности
CODES = {
    "STALE": "rejected", "UNAVAILABLE": "rejected", "INVALID_VALUE": "rejected", "INVALID_OHLC": "rejected",
    "FUTURE_TS": "rejected", "MISALIGNED_TS": "rejected", "UNSORTED": "degraded",
    "GAP": "degraded", "DUPLICATE": "degraded", "DIVERGENCE": "degraded", "CROSSED_BOOK": "rejected",
    "INACTIVE": "degraded", "UNCLOSED": "warning", "ANOMALY_JUMP": "warning", "LOW_LIQUIDITY": "warning",
    "WIDE_SPREAD": "warning", "ZERO_VOLUME": "warning", "NOT_COMPARABLE": "warning",
}


@dataclass
class Issue:
    code: str
    detail: str
    at: int | None = None       # мс: к какому моменту относится

    @property
    def severity(self) -> str:
        return CODES.get(self.code, "warning")

    def to_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "detail": self.detail, "at": self.at}


@dataclass
class QualityReport:
    subject: str
    issues: list[Issue] = field(default_factory=list)
    checked_at: float = field(default_factory=time.time)
    stats: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        worst = "ok"
        for i in self.issues:
            if SEVERITY[i.severity] > SEVERITY[worst]:
                worst = i.severity
        return worst

    def add(self, code: str, detail: str, at: int | None = None) -> None:
        self.issues.append(Issue(code, detail, at))

    def to_dict(self) -> dict:
        counts: dict[str, int] = {}
        for i in self.issues:
            counts[i.code] = counts.get(i.code, 0) + 1
        return {"subject": self.subject, "status": self.status, "checked_at": self.checked_at,
                "issue_counts": counts, "issues": [i.to_dict() for i in self.issues[:50]], "stats": self.stats,
                "note": "качество данных не является вероятностью успешной сделки"}


def check_candles(candles: list[Candle], tf: str, *, expect_closed: bool = False, jump_sigma: float = 8.0,
                  jump_min_pct: float = 15.0, now: int | None = None, start_ms: int | None = None,
                  end_ms: int | None = None) -> QualityReport:
    """Проверка ряда свечей одного инструмента/таймфрейма.

    expect_closed — для истории/бэктеста: незакрытая свеча = замечание UNCLOSED.
    start_ms/end_ms — ожидаемый диапазон (для поиска пропусков по краям).
    """
    step = tf_ms(tf)
    now = now_ms() if now is None else now
    subj = f"{candles[0].source}:{candles[0].market}:{candles[0].symbol}:{tf}" if candles else f"?:{tf}"
    r = QualityReport(subj)
    if not candles:
        r.add("UNAVAILABLE", "нет свечей")
        return r
    seen: set[int] = set()
    prev_t = None
    rets: list[float] = []
    prev_close = None
    for c in candles:
        if c.open_time in seen:
            r.add("DUPLICATE", "повтор свечи", c.open_time)
            continue
        seen.add(c.open_time)
        if prev_t is not None and c.open_time < prev_t:
            r.add("UNSORTED", "нарушен порядок времени", c.open_time)
        if c.open_time % step != 0:
            r.add("MISALIGNED_TS", "начало свечи не выровнено по таймфрейму (UTC)", c.open_time)
        if c.open_time > now:
            r.add("FUTURE_TS", "метка времени из будущего", c.open_time)
        vals = (c.open, c.high, c.low, c.close, c.volume)
        if any((v is None) or (not math.isfinite(v)) for v in vals) or min(c.open, c.high, c.low, c.close) <= 0 \
                or c.volume < 0:
            r.add("INVALID_VALUE", "нечисловое/нулевое/отрицательное значение", c.open_time)
            continue
        if c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close, c.high):
            r.add("INVALID_OHLC", f"high/low не охватывают open/close (h={c.high}, l={c.low})", c.open_time)
        if c.volume == 0:
            r.add("ZERO_VOLUME", "нулевой объём (нет сделок за интервал)", c.open_time)
        if expect_closed and not c.closed:
            r.add("UNCLOSED", "незакрытая свеча в историческом ряду", c.open_time)
        if prev_close:
            rets.append(math.log(c.close / prev_close))
        prev_close, prev_t = c.close, c.open_time
    ordered = sorted(seen)
    missing = 0
    for a, b in zip(ordered, ordered[1:]):
        if b - a > step:
            n = (b - a) // step - 1
            missing += n
            r.add("GAP", f"пропущено {n} свеч(и)", a + step)
    if start_ms is not None and ordered and ordered[0] > start_ms:
        n = (ordered[0] - start_ms) // step
        if n:
            missing += n
            r.add("GAP", f"нет {n} свеч(и) в начале диапазона", start_ms)
    if end_ms is not None and ordered and ordered[-1] + step < end_ms:
        n = (end_ms - ordered[-1] - step) // step
        if n:
            missing += n
            r.add("GAP", f"нет {n} свеч(и) в конце диапазона", ordered[-1] + step)
    # Аномальные скачки: помечаем, НЕ удаляем (реальные события рынка бывают).
    # Робастная оценка (медиана и MAD): сам скачок не «раздувает» разброс и не прячет себя.
    if len(rets) >= 20:
        srt = sorted(rets)
        mu = srt[len(srt) // 2]
        mad = sorted(abs(x - mu) for x in rets)[len(rets) // 2]
        sd = 1.4826 * mad
        for i, x in enumerate(rets):
            if sd and abs(x - mu) > jump_sigma * sd and abs(math.expm1(x)) * 100 >= jump_min_pct:
                r.add("ANOMALY_JUMP", f"скачок {math.expm1(x) * 100:+.1f}% (> {jump_sigma}σ) — оставлен в данных",
                      ordered[i + 1] if i + 1 < len(ordered) else None)
    expected = len(seen) + missing
    r.stats = {"candles": len(candles), "unique": len(seen), "missing": missing,
               "missing_pct": round(missing / expected * 100, 3) if expected else 0.0,
               "first": ordered[0] if ordered else None, "last": ordered[-1] if ordered else None}
    return r


def check_quote(q: Quote, *, max_age: float, min_quote_volume: float = 0.0, max_spread_pct: float = 1.0,
                now: float | None = None) -> QualityReport:
    r = QualityReport(f"{q.source}:{q.market}:{q.symbol}:quote")
    # Возраст ЦЕНЫ, а не последнего сообщения: частичное WS-обновление (например, только объём) не делает
    # старую цену свежей. bid/ask старше допустимого в проверки книги не берутся (и отмечаются).
    age = q.price_age_sec(now)
    bid, ask = q.bid, q.ask
    stale_book = [n for n in ("bid", "ask") if getattr(q, n) is not None and q.field_age(n, now) > max_age]
    if stale_book:
        bid = ask = None
    r.stats = {"age_sec": round(age, 3), "message_age_sec": round(q.age_sec(now), 3),
               "spread_pct": q.spread_pct if not stale_book else None, "fallback": q.fallback,
               "stale_fields": stale_book}
    if q.last is None and (bid is None or ask is None):
        r.add("UNAVAILABLE", "нет цены")
        return r
    for name, v in (("last", q.last), ("bid", q.bid), ("ask", q.ask)):
        if v is not None and (not math.isfinite(v) or v <= 0):
            r.add("INVALID_VALUE", f"{name}={v}")
    if age > max_age:
        r.add("STALE", f"котировка устарела: {age:.1f} с > {max_age:.0f} с")
    if age < -5:
        r.add("FUTURE_TS", f"метка котировки в будущем на {-age:.1f} с")
    if bid and ask and bid > ask:
        r.add("CROSSED_BOOK", f"bid {bid} > ask {ask}")
    sp = r.stats["spread_pct"]
    if sp is not None and sp > max_spread_pct:
        r.add("WIDE_SPREAD", f"спред {sp:.3f}% > {max_spread_pct}%")
    if min_quote_volume and (q.quote_volume_24h or 0) < min_quote_volume:
        r.add("LOW_LIQUIDITY", f"оборот 24ч {q.quote_volume_24h or 0:.0f} < {min_quote_volume:.0f}")
    return r


def check_instrument(inst: Instrument, quote: Quote | None = None, *, min_quote_volume: float = 1_000_000) -> QualityReport:
    r = QualityReport(f"{inst.source}:{inst.market}:{inst.symbol}:instrument")
    if inst.status != "trading":
        r.add("INACTIVE", f"статус {inst.status} ({inst.raw_status})")
    if quote is not None and (quote.quote_volume_24h or 0) < min_quote_volume:
        r.add("LOW_LIQUIDITY", f"оборот 24ч {quote.quote_volume_24h or 0:.0f} {inst.quote} < {min_quote_volume:.0f}")
    return r


def check_divergence(quotes: list[Quote], *, max_pct: float = 0.5, allow_cross_quote: bool = False) -> QualityReport:
    """Расхождение цен одного актива между источниками. USD/USDT/USDC без явной методологии не сравниваются."""
    r = QualityReport("divergence:" + ",".join(f"{q.source}:{q.symbol}" for q in quotes))
    qs = [q for q in quotes if q.last]
    if len(qs) < 2:
        return r
    groups: dict[str, list[Quote]] = {}
    for q in qs:
        groups.setdefault(q.quote, []).append(q)
    if len(groups) > 1 and not allow_cross_quote:
        r.add("NOT_COMPARABLE", "разные котируемые активы (" + ", ".join(sorted(groups)) +
              ") — сравнивается только внутри одного актива")
    pairs = []
    for quote_asset, grp in groups.items():
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if not same_quote(a.quote, b.quote):
                    continue
                mid = (a.last + b.last) / 2
                pct = abs(a.last - b.last) / mid * 100
                pairs.append({"a": a.source, "b": b.source, "quote": quote_asset, "diff_pct": round(pct, 4)})
                if pct > max_pct:
                    r.add("DIVERGENCE", f"{a.source} {a.last} vs {b.source} {b.last} ({quote_asset}): {pct:.3f}% > {max_pct}%")
    r.stats = {"pairs": pairs}
    return r
