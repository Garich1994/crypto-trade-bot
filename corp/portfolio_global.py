"""Глобальный портфель виртуального счёта: размер позиции от допустимого убытка, стоп по классу актива и
инструменту, портфельный риск (ковариация со сжатием, корреляции, диверсификация, концентрация, валюты),
распределение риска, пересмотр долей с полосой без сделок, контроль просадки и сводный результат после комиссий.

Правила модуля:
- всё — аналитика ВИРТУАЛЬНОГО счёта владельца (личный режим); реальных сделок, ключей и бирж здесь нет;
  каждый итоговый словарь несёт метку `label` и `trading_permission: "none"`;
- утверждённые лимиты (`execution.risk.RiskLimits`: заявка ≤ $1000, ≤ 3 позиций, дневной убыток ≤ $100) код
  НЕ расширяет: расчёт размера упирается в них, контроль просадки их только сужает;
- стоп — свойство инструмента: расстояние считается от волатильности (k·σ дневной или k·ATR дневного) с учётом
  класса актива; фиксированные 10 % — только верхняя граница и запасной вариант при неизвестной волатильности
  (такой стоп помечается `fallback: True`);
- стоп не гарантирован: гэп (ночь, выходные, остановка торгов, провал ликвидности) может пройти через уровень,
  поэтому размер считается от «эффективного» убытка — максимума из стопа с проскальзыванием и хвоста гэпа;
- доходность (kind = "yield_pct") — не цена: держать её позицией нельзя (`NotHoldable`); облигационный риск
  выражается только через инструмент с ценой (например, фонд облигаций).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Mapping, Sequence

import numpy as np

from execution.risk import RiskLimits

LABEL = ("Аналитика виртуального счёта (личный режим): реальных сделок нет; расчёт, а не прогноз и не "
         "рекомендация.")
#: верхняя граница расстояния стопа и запасной вариант при неизвестной волатильности (= прежний
#: trading_desk.PROTECTIVE_STOP_PCT). Шире этой границы стоп не ставится никогда.
FALLBACK_STOP_PCT = 0.10
MIN_STOP_PCT = 0.005                     # стоп ближе 0.5 % — внутри шума и издержек
KINDS = ("price", "yield_pct")


class NotHoldable(ValueError):
    """Инструмент не может быть позицией (например, доходность в процентах — это не цена)."""


# ============================================================================================ инструменты
@dataclass(frozen=True)
class AssetClassProfile:
    """Свойства класса актива для стопа и гэп-риска.

    `stop_k_sigma`/`stop_k_atr` — множитель дневной σ / дневного ATR для расстояния стопа;
    `overshoot_sigma` — типичное исполнение хуже уровня стопа при непрерывной торговле (в σ дневной);
    `gap_tail_sigma` — хвост гэпа через перерыв торгов (≈ 99-й перцентиль, в σ дневной), если истории гэпов нет;
    `weekend_mult` — во сколько раз гэп выходных больше ночного (для классов с сессиями).
    """
    name: str
    periods_per_year: int
    sessions: bool
    stop_k_sigma: float
    stop_k_atr: float
    overshoot_sigma: float
    gap_tail_sigma: float
    weekend_mult: float
    note: str


PROFILES: dict[str, AssetClassProfile] = {p.name: p for p in (
    # σ дневной у 24/7-рынка считается по непрерывному ряду (без ночных скачков) — множитель меньше;
    # у классов с сессиями дневная σ «закрытие к закрытию» включает гэп, внутридневной шум к уровню стопа шире.
    AssetClassProfile("crypto", 365, False, 2.5, 2.0, 0.30, 0.0, 1.0,
                      "24/7: ночных гэпов нет, но бывают провалы ликвидности и остановки площадки — стоп "
                      "исполняется хуже уровня"),
    AssetClassProfile("equity", 252, True, 3.0, 2.5, 0.10, 2.5, 1.3,
                      "торговые сессии: гэп открытия (отчётность, новости) может перепрыгнуть стоп"),
    AssetClassProfile("etf", 252, True, 2.5, 2.0, 0.10, 2.0, 1.3,
                      "торговые сессии; гэп меньше, чем у отдельной акции (корзина)"),
    AssetClassProfile("future", 252, True, 2.5, 2.0, 0.10, 1.5, 1.4,
                      "почти круглосуточно с ежедневной паузой и закрытием на выходные; ценовые лимиты"),
    AssetClassProfile("fx", 260, True, 2.0, 1.5, 0.05, 1.0, 2.0,
                      "24/5: основной гэп — открытие недели"),
)}


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: str = "crypto"
    currency: str = "USD"
    kind: str = "price"                   # price | yield_pct
    multiplier: float = 1.0               # множитель контракта: единиц базового актива на 1 контракт
    lot: float = 0.0                      # шаг количества (0 — дробное количество допустимо)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"{self.symbol}: вид {self.kind} не известен ({', '.join(KINDS)})")
        if self.kind == "price" and self.asset_class not in PROFILES:
            raise ValueError(f"{self.symbol}: класс актива {self.asset_class} не описан ({', '.join(PROFILES)})")
        if not (math.isfinite(self.multiplier) and self.multiplier > 0):
            raise ValueError(f"{self.symbol}: множитель контракта должен быть > 0")
        if not (math.isfinite(self.lot) and self.lot >= 0):
            raise ValueError(f"{self.symbol}: шаг количества должен быть ≥ 0")


def assert_holdable(inst: Instrument) -> None:
    """Доходность — не цена: позиции в ней не бывает. Облигационный риск — через инструмент с ценой (фонд)."""
    if inst.kind == "yield_pct":
        raise NotHoldable(f"{inst.symbol}: доходность в % — это не цена; позицию держать нельзя, риск облигаций "
                          "выражается через инструмент с ценой (например, фонд облигаций)")


def check_holdings(symbols: Sequence[str], instruments: Mapping[str, Instrument]) -> list[dict]:
    """Проверка набора символов: что нельзя держать и что не описано (без исключений — для отчётов)."""
    out = []
    for s in symbols:
        inst = instruments.get(s)
        if inst is None:
            out.append({"symbol": s, "ok": False, "reason": "инструмент не описан — класс актива неизвестен"})
            continue
        try:
            assert_holdable(inst)
            out.append({"symbol": s, "ok": True})
        except NotHoldable as e:
            out.append({"symbol": s, "ok": False, "reason": str(e)})
    return out


def _profile(asset_class: str) -> AssetClassProfile:
    p = PROFILES.get(asset_class)
    if p is None:
        raise ValueError(f"класс актива {asset_class} не описан ({', '.join(PROFILES)})")
    return p


def _pos_finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def daily_vol_from_annual(annual_vol: float, asset_class: str) -> float:
    return float(annual_vol) / math.sqrt(_profile(asset_class).periods_per_year)


# ============================================================================================ стоп
@dataclass(frozen=True)
class StopDecision:
    stop_pct: float
    method: str                    # volatility_sigma | volatility_atr | fallback_fixed
    fallback: bool
    capped: bool
    floored: bool
    asset_class: str
    daily_vol: float | None
    rationale: str

    def to_dict(self) -> dict:
        return asdict(self)


def stop_policy(asset_class: str = "crypto", *, daily_vol: float | None = None, annual_vol: float | None = None,
                atr_daily_pct: float | None = None, round_trip_cost_pct: float = 0.0,
                cap: float = FALLBACK_STOP_PCT, instrument: Instrument | None = None) -> StopDecision:
    """Расстояние защитного стопа (доля цены) для инструмента класса `asset_class`.

    Порядок: дневная σ (или годовая σ → дневная по числу торговых дней класса) × k_σ; иначе дневной ATR × k_ATR;
    иначе — запасные 10 % с пометкой `fallback`. Результат не шире `cap` (cap не может превышать 10 %) и не уже
    max(0.5 %, 2 × издержки полного круга): стоп внутри издержек бессмыслен.
    `atr_daily_pct` и `round_trip_cost_pct` — доли (0.03 = 3 %)."""
    if instrument is not None:
        assert_holdable(instrument)
        asset_class = instrument.asset_class
    p = _profile(asset_class)
    cap = min(float(cap), FALLBACK_STOP_PCT) if _pos_finite(cap) else FALLBACK_STOP_PCT
    rt = float(round_trip_cost_pct) if _pos_finite(round_trip_cost_pct) else 0.0
    dv = float(daily_vol) if _pos_finite(daily_vol) else None
    if dv is None and _pos_finite(annual_vol):
        dv = daily_vol_from_annual(annual_vol, asset_class)
    if dv is not None:
        raw, method = p.stop_k_sigma * dv, "volatility_sigma"
        why = f"{p.stop_k_sigma:g} × σ дневной {dv * 100:.2f} %"
    elif _pos_finite(atr_daily_pct):
        raw, method = p.stop_k_atr * float(atr_daily_pct), "volatility_atr"
        why = f"{p.stop_k_atr:g} × ATR дневной {float(atr_daily_pct) * 100:.2f} %"
    else:
        return StopDecision(cap, "fallback_fixed", True, False, False, asset_class, None,
                            f"волатильность неизвестна — запасной стоп {cap * 100:.0f} % (верхняя граница); "
                            "размер позиции считается от этого расстояния")
    floor = max(MIN_STOP_PCT, 2 * rt)
    stop, capped, floored = raw, False, False
    if stop > cap:
        stop, capped = cap, True
        why += f"; ограничено верхней границей {cap * 100:.0f} % (стоп ближе волатильностного — чаще срабатывает)"
    if stop < floor:
        stop, floored = min(floor, cap), True
        why += f"; поднято до минимума {floor * 100:.2f} % (не внутри издержек и шума)"
    return StopDecision(round(stop, 6), method, False, capped, floored, asset_class, dv,
                        f"{p.name}: {why}. {p.note}")


def stop_for_order(symbol: str, market_risk: Mapping | None = None, *, asset_class: str = "crypto") -> dict:
    """Точка подключения для `corp.trading_desk`: стоп виртуальной заявки по результату рыночного отдела
    (`market_risk.per_symbol[symbol]`: realized_vol_annual — годовая σ, round_trip_cost_pct — издержки круга в %).
    Не бросает исключений: при отсутствии или некорректности данных — запасные 10 % с пометкой fallback."""
    per = ((market_risk or {}).get("per_symbol") or {}).get(symbol) or {}
    ok = per.get("status") == "ok"
    rv = per.get("realized_vol_annual") if ok else None
    rt_pct = per.get("round_trip_cost_pct") if ok else None
    rt = float(rt_pct) / 100.0 if _pos_finite(rt_pct) else 0.0
    d = stop_policy(asset_class, annual_vol=rv if _pos_finite(rv) else None, round_trip_cost_pct=rt)
    return {**d.to_dict(), "symbol": symbol, "source": "market_risk.realized_vol_annual" if not d.fallback else None}


# ============================================================================================ гэп-риск
def session_gaps(opens: Sequence[float], closes: Sequence[float]) -> np.ndarray:
    """Гэпы через перерыв торгов: open_t / close_{t-1} − 1 (для классов с сессиями)."""
    o, c = np.asarray(opens, float), np.asarray(closes, float)
    if len(o) != len(c) or len(o) < 2:
        return np.array([])
    g = o[1:] / c[:-1] - 1.0
    return g[np.isfinite(g)]


def gap_tail_from_history(gaps: Sequence[float], q: float = 0.99, min_obs: int = 30) -> float | None:
    """Неблагоприятный хвост гэпа для длинной позиции: −квантиль (1−q) гэпов, доля ≥ 0. Мало данных → None."""
    g = np.asarray(gaps, float)
    g = g[np.isfinite(g)]
    if len(g) < min_obs:
        return None
    return float(max(0.0, -np.quantile(g, 1.0 - q)))


def gap_risk(asset_class: str, stop_pct: float, *, daily_vol: float | None = None,
             gap_tail_pct: float | None = None, weekend: bool = True) -> dict:
    """Эффективный убыток при срабатывании стопа = max(стоп + проскальзывание, хвост гэпа).
    Хвост гэпа — из истории (`gap_tail_pct`) или по профилю класса (σ дневной × k × множитель выходных).
    Без волатильности и истории — консервативно: хвост = 1.5 × стоп для классов с сессиями, 1.2 × для 24/7."""
    p = _profile(asset_class)
    notes = []
    if _pos_finite(daily_vol):
        overshoot = p.overshoot_sigma * float(daily_vol)
    else:
        overshoot = 0.1 * stop_pct
        notes.append("волатильность неизвестна: проскальзывание стопа принято 10 % расстояния")
    if gap_tail_pct is not None and math.isfinite(gap_tail_pct) and gap_tail_pct >= 0:
        tail, src = float(gap_tail_pct), "history"
    elif _pos_finite(daily_vol):
        tail = p.gap_tail_sigma * float(daily_vol) * (p.weekend_mult if (weekend and p.sessions) else 1.0)
        src = "class_profile"
    else:
        tail, src = stop_pct * (1.5 if p.sessions else 1.2), "conservative_default"
        notes.append("нет истории гэпов и волатильности — хвост гэпа принят консервативно")
    eff = max(stop_pct + overshoot, tail)
    return {"asset_class": asset_class, "stop_pct": stop_pct, "overshoot_pct": overshoot, "gap_tail_pct": tail,
            "gap_source": src, "effective_loss_pct": eff, "gap_multiplier": eff / stop_pct if stop_pct > 0 else math.inf,
            "sessions": p.sessions, "notes": notes}


# ============================================================================================ издержки
def round_trip_cost_pct(notional_usd: float = 1000.0, *, exchange: str = "gemini", spread_bps: float = 10.0,
                        slippage_bps: float = 5.0, data_source: str = "gemini") -> float:
    """Издержки полного круга (вход + выход taker) по модели economics.costs — доля notional."""
    from economics.costs import Venue, round_trip
    rt = round_trip(notional_usd, venue=Venue.of(exchange), spread_bps=spread_bps, slippage_bps=slippage_bps,
                    data_source=data_source)
    return float(rt["total_pct"]) / 100.0


# ============================================================================================ размер позиции
def default_risk_budget(limits: RiskLimits | None = None) -> float:
    """Допустимый убыток на одну позицию: дневной лимит убытка, разделённый на число допустимых позиций —
    даже если все позиции закроются по эффективному убытку в один день, дневной лимит не будет превышен."""
    L = limits or RiskLimits()
    return L.daily_loss_usd / max(L.max_open_positions, 1)


def size_position(inst: Instrument, *, price: float, stop: StopDecision | float, risk_budget_usd: float | None = None,
                  round_trip_cost_pct: float = 0.0, daily_vol: float | None = None, gap_tail_pct: float | None = None,
                  limits: RiskLimits | None = None, open_positions: int = 0,
                  available_cash_usd: float | None = None) -> dict:
    """Количество единиц/контрактов от допустимого убытка.

    убыток на $1 позиции = эффективный убыток стопа (с гэпом) + издержки полного круга;
    notional = min(бюджет риска / убыток на $1, max_order_usd, свободные деньги); qty = notional / (цена × множитель),
    округление вниз до шага. Бюджет риска не больше дневного лимита убытка. Лимиты не расширяются."""
    assert_holdable(inst)
    L = limits or RiskLimits()
    if not _pos_finite(price):
        raise ValueError("цена должна быть конечной и > 0")
    sd = stop if isinstance(stop, StopDecision) else None
    stop_pct = sd.stop_pct if sd else float(stop)
    if not (math.isfinite(stop_pct) and 0 < stop_pct < 1):
        raise ValueError("стоп — доля в интервале (0, 1)")
    if daily_vol is None and sd is not None:
        daily_vol = sd.daily_vol
    rt = float(round_trip_cost_pct) if _pos_finite(round_trip_cost_pct) else 0.0
    budget_req = default_risk_budget(L) if risk_budget_usd is None else float(risk_budget_usd)
    budget = min(max(budget_req, 0.0), L.daily_loss_usd)
    notes = []
    if budget < budget_req:
        notes.append(f"бюджет риска ограничен дневным лимитом убытка ${L.daily_loss_usd:,.0f}")
    g = gap_risk(inst.asset_class, stop_pct, daily_vol=daily_vol, gap_tail_pct=gap_tail_pct)
    loss_per_usd = g["effective_loss_pct"] + rt
    base = {"symbol": inst.symbol, "asset_class": inst.asset_class, "currency": inst.currency, "price": price,
            "multiplier": inst.multiplier, "stop_pct": stop_pct, "stop": sd.to_dict() if sd else None,
            "round_trip_cost_pct": rt, "gap": g, "loss_per_usd": loss_per_usd, "risk_budget_usd": budget,
            "limits": asdict(L), "label": LABEL, "trading_permission": "none", "account": "virtual"}
    if open_positions >= L.max_open_positions:
        return {**base, "qty": 0.0, "notional_usd": 0.0, "binding": "max_open_positions", "risk_at_stop_usd": 0.0,
                "risk_effective_usd": 0.0,
                "notes": notes + [f"открыто {open_positions} позиций — лимит {L.max_open_positions}"]}
    by_risk = budget / loss_per_usd if loss_per_usd > 0 else 0.0
    caps = {"risk": by_risk, "max_order_usd": L.max_order_usd}
    if available_cash_usd is not None:
        caps["cash"] = max(0.0, float(available_cash_usd))
    binding = min(caps, key=caps.get)
    notional = caps[binding]
    unit = price * inst.multiplier
    qty = notional / unit
    if inst.lot > 0:
        qty = math.floor(qty / inst.lot + 1e-9) * inst.lot
    notional = qty * unit
    if notional > L.max_order_usd + 1e-9:                 # защита от округления: лимит не превышается
        qty -= inst.lot if inst.lot > 0 else (notional - L.max_order_usd) / unit
        notional = qty * unit
    if qty <= 0:
        notes.append("после округления до шага количество равно нулю — позиция не формируется")
        qty, notional = 0.0, 0.0
    return {**base, "qty": qty, "notional_usd": round(notional, 6), "binding": binding,
            "risk_at_stop_usd": round(notional * (stop_pct + rt), 6),
            "risk_effective_usd": round(notional * loss_per_usd, 6), "notes": notes}


# ============================================================================================ ковариация
def _returns_matrix(returns: Mapping[str, Sequence[float]]) -> tuple[list[str], np.ndarray]:
    names = list(returns)
    if not names:
        raise ValueError("нет рядов доходностей")
    n = {len(returns[k]) for k in names}
    if len(n) != 1:
        raise ValueError("ряды доходностей должны быть выровнены по времени (одинаковая длина)")
    X = np.column_stack([np.asarray(returns[k], float) for k in names])
    X = X[np.all(np.isfinite(X), axis=1)]
    if len(X) < 3:
        raise ValueError("слишком мало общих наблюдений (нужно ≥ 3)")
    return names, X


def shrunk_covariance(returns: Mapping[str, Sequence[float]], shrink: float | None = None) -> dict:
    """Выборочная ковариация, сжатая к диагонали (дисперсии сохраняются, корреляции тянутся к 0).
    Интенсивность — оценка Schäfer–Strimmer (вариант «D»): Σ_{i≠j} Var(s_ij) / Σ_{i≠j} s_ij², обрезка в [0, 1]."""
    names, X = _returns_matrix(returns)
    T, N = X.shape
    Xc = X - X.mean(axis=0)
    S = Xc.T @ Xc / (T - 1)
    if shrink is None:
        W = np.einsum("ti,tj->tij", Xc, Xc)
        var_s = T / (T - 1) ** 3 * ((W - W.mean(axis=0)) ** 2).sum(axis=0)
        off = ~np.eye(N, dtype=bool)
        denom = float((S[off] ** 2).sum())
        lam = float(var_s[off].sum() / denom) if denom > 0 else 1.0
    else:
        lam = float(shrink)
    lam = min(1.0, max(0.0, lam))
    C = (1 - lam) * S + lam * np.diag(np.diag(S))
    return {"symbols": names, "cov": C, "sample_cov": S, "shrinkage": lam, "observations": T}


def correlation_from_cov(cov: np.ndarray) -> np.ndarray:
    sd = np.sqrt(np.clip(np.diag(cov), 0, None))
    with np.errstate(divide="ignore", invalid="ignore"):
        R = cov / np.outer(sd, sd)
    R[~np.isfinite(R)] = 0.0
    np.fill_diagonal(R, 1.0)
    return R


def _w(weights: Mapping[str, float] | Sequence[float], names: list[str]) -> np.ndarray:
    if isinstance(weights, Mapping):
        return np.array([float(weights.get(s, 0.0)) for s in names])
    w = np.asarray(weights, float)
    if len(w) != len(names):
        raise ValueError("число весов не совпадает с числом инструментов")
    return w


def portfolio_vol(w: np.ndarray, cov: np.ndarray) -> float:
    return float(math.sqrt(max(float(w @ cov @ w), 0.0)))


def risk_contributions(w: np.ndarray, cov: np.ndarray) -> np.ndarray:
    """Вклад в риск: RC_i = w_i (Σw)_i / σ_p; сумма вкладов = σ_p (разложение Эйлера)."""
    s = portfolio_vol(w, cov)
    if s == 0:
        return np.zeros_like(w)
    return w * (cov @ w) / s


def diversification_ratio(w: np.ndarray, cov: np.ndarray) -> float | None:
    s = portfolio_vol(w, cov)
    if s == 0:
        return None
    return float(np.abs(w) @ np.sqrt(np.clip(np.diag(cov), 0, None)) / s)


def concentration(weights: Mapping[str, float]) -> dict:
    """HHI по абсолютным долям (нормированным к 1), эффективное число позиций, крупнейшая доля."""
    a = {k: abs(float(v)) for k, v in weights.items() if math.isfinite(float(v))}
    tot = sum(a.values())
    if tot <= 0:
        return {"hhi": None, "effective_n": None, "top_symbol": None, "top_weight": None}
    sh = {k: v / tot for k, v in a.items()}
    hhi = sum(v * v for v in sh.values())
    top = max(sh, key=sh.get)
    return {"hhi": round(hhi, 6), "effective_n": round(1 / hhi, 4), "top_symbol": top, "top_weight": round(sh[top], 6)}


def portfolio_risk(returns: Mapping[str, Sequence[float]], weights: Mapping[str, float], *, periods_per_year: int = 365,
                   shrink: float | None = None, high_corr: float = 0.8) -> dict:
    """Сводный портфельный риск по ряду доходностей (за период) и весам (доли капитала)."""
    c = shrunk_covariance(returns, shrink)
    names, cov = c["symbols"], c["cov"]
    w = _w(weights, names)
    vol = portfolio_vol(w, cov)
    rc = risk_contributions(w, cov)
    R = correlation_from_cov(cov)
    iu = np.triu_indices(len(names), 1)
    pairs = [{"a": names[i], "b": names[j], "corr": round(float(R[i, j]), 4)} for i, j in zip(*iu)
             if R[i, j] >= high_corr]
    k = math.sqrt(periods_per_year)
    return {"symbols": names, "weights": {s: float(x) for s, x in zip(names, w)},
            "observations": c["observations"], "shrinkage": round(c["shrinkage"], 6),
            "vol_period": vol, "vol_annual": vol * k,
            "asset_vol_annual": {s: float(math.sqrt(max(cov[i, i], 0))) * k for i, s in enumerate(names)},
            "risk_contrib_period": {s: float(x) for s, x in zip(names, rc)},
            "risk_contrib_pct": {s: (float(x) / vol if vol else None) for s, x in zip(names, rc)},
            "diversification_ratio": diversification_ratio(w, cov),
            "avg_pairwise_corr": float(np.mean(R[iu])) if len(iu[0]) else None,
            "high_corr_pairs": pairs, "corr_matrix": [[round(float(x), 4) for x in row] for row in R],
            "concentration": concentration(dict(zip(names, w))),
            "gross_exposure": float(np.abs(w).sum()), "net_exposure": float(w.sum()),
            "label": LABEL, "trading_permission": "none"}


# ============================================================================================ распределение риска
def cap_weights(w: Mapping[str, float], cap: float) -> dict:
    """Ограничение доли сверху с перераспределением излишка между неограниченными пропорционально.
    Если cap × n < 1, сумма долей меньше 1 — остаток остаётся деньгами (не раздувается)."""
    if not (0 < cap <= 1):
        raise ValueError("cap — доля в (0, 1]")
    x = {k: max(0.0, float(v)) for k, v in w.items()}
    tot = sum(x.values())
    if tot <= 0:
        return {k: 0.0 for k in x}
    x = {k: v / tot for k, v in x.items()}
    fixed: dict[str, float] = {}
    for _ in range(len(x) + 1):
        free = {k: v for k, v in x.items() if k not in fixed}
        over = [k for k, v in free.items() if v > cap + 1e-12]
        if not over:
            break
        for k in over:
            fixed[k] = cap
        rest = 1.0 - sum(fixed.values())
        ft = sum(v for k, v in free.items() if k not in fixed)
        x = {**{k: (v / ft * rest if ft > 0 else 0.0) for k, v in free.items() if k not in fixed}, **fixed}
    return {k: min(v, cap) for k, v in x.items()}


def inverse_vol_weights(vols: Mapping[str, float], cap: float = 1.0) -> dict:
    """Доли обратно пропорциональны волатильности (без учёта корреляций); неизвестная σ — доля 0."""
    inv = {k: (1.0 / float(v) if _pos_finite(v) else 0.0) for k, v in vols.items()}
    return cap_weights(inv, cap) if sum(inv.values()) > 0 else {k: 0.0 for k in vols}


def erc_weights(cov: np.ndarray, names: Sequence[str], cap: float = 1.0, iters: int = 500, tol: float = 1e-10) -> dict:
    """Равный вклад в риск (только длинные доли), циклический покоординатный спуск; затем ограничение cap.
    После ограничения вклады уже не строго равны — это отмечается в portfolio_plan()."""
    n = len(names)
    cov = np.asarray(cov, float)
    w = np.ones(n) / n
    b = np.ones(n) / n
    for _ in range(iters):
        prev = w.copy()
        for i in range(n):
            s = portfolio_vol(w, cov)
            c = float(cov[i] @ w - cov[i, i] * w[i])
            a = float(cov[i, i])
            if a <= 0:
                w[i] = 0.0
                continue
            w[i] = (-c + math.sqrt(c * c + 4 * a * b[i] * s)) / (2 * a)
        if np.max(np.abs(w - prev)) < tol:
            break
    w = w / w.sum()
    return cap_weights(dict(zip(names, w)), cap)


# ============================================================================================ пересмотр долей
def rebalance_proposal(current_usd: Mapping[str, float], target_weights: Mapping[str, float], equity_usd: float, *,
                       band: float = 0.02, one_way_cost_pct: float = 0.0125, min_trade_usd: float = 10.0,
                       limits: RiskLimits | None = None, instruments: Mapping[str, Instrument] | None = None) -> dict:
    """Предложение пересмотра виртуальных долей: внутри полосы `band` (абсолютное отклонение доли) — без изменений;
    увеличение позиции ограничено max_order_usd (и размер позиции — им же), новые позиции — числом позиций;
    стоимость — |изменение| × издержки одной стороны. Это расчёт для анализа, не заявка."""
    L = limits or RiskLimits()
    if not _pos_finite(equity_usd):
        raise ValueError("капитал должен быть > 0")
    syms = sorted(set(current_usd) | set(target_weights))
    rows, refused = [], []
    held = sum(1 for s in syms if float(current_usd.get(s, 0.0)) > 0)
    opened = 0
    for s in syms:
        if instruments is not None and s in instruments:
            try:
                assert_holdable(instruments[s])
            except NotHoldable as e:
                refused.append({"symbol": s, "reason": str(e)})
                continue
        cur = float(current_usd.get(s, 0.0))
        tgt_w = max(0.0, float(target_weights.get(s, 0.0)))
        cw = cur / equity_usd
        drift = cw - tgt_w
        tgt_usd = min(tgt_w * equity_usd, L.max_order_usd)
        r = {"symbol": s, "current_usd": round(cur, 2), "current_weight": round(cw, 6), "target_weight": tgt_w,
             "drift": round(drift, 6)}
        if abs(drift) <= band:
            rows.append({**r, "action": "hold", "delta_usd": 0.0, "cost_usd": 0.0, "reason": "внутри полосы без сделок"})
            continue
        delta = tgt_usd - cur
        if delta > 0:
            delta = min(delta, L.max_order_usd)
            if cur <= 0:
                if held + opened >= L.max_open_positions:
                    rows.append({**r, "action": "hold", "delta_usd": 0.0, "cost_usd": 0.0,
                                 "reason": f"лимит {L.max_open_positions} позиций"})
                    continue
                opened += 1
        if abs(delta) < min_trade_usd:
            rows.append({**r, "action": "hold", "delta_usd": 0.0, "cost_usd": 0.0,
                         "reason": f"изменение меньше ${min_trade_usd:g}"})
            continue
        rows.append({**r, "action": "increase" if delta > 0 else "decrease", "delta_usd": round(delta, 2),
                     "cost_usd": round(abs(delta) * one_way_cost_pct, 4),
                     "reason": "отклонение доли больше полосы"})
    turnover = sum(abs(x["delta_usd"]) for x in rows)
    return {"rows": rows, "refused": refused, "band": band, "turnover_usd": round(turnover, 2),
            "est_cost_usd": round(sum(x["cost_usd"] for x in rows), 4), "one_way_cost_pct": one_way_cost_pct,
            "limits": asdict(L), "label": LABEL, "trading_permission": "none", "account": "virtual"}


# ============================================================================================ просадка
#: (порог просадки, множитель лимитов) — множители ≤ 1: контроль просадки только сужает лимиты
DD_STEPS: tuple[tuple[float, float], ...] = ((0.05, 0.75), (0.10, 0.5), (0.15, 0.25), (0.20, 0.0))


def drawdown_stats(equity: Sequence[float]) -> dict:
    e = np.asarray(equity, float)
    e = e[np.isfinite(e)]
    if len(e) == 0:
        return {"current": None, "max": None, "peak": None}
    peak = np.maximum.accumulate(e)
    dd = np.where(peak > 0, (peak - e) / peak, 0.0)
    return {"current": float(dd[-1]), "max": float(dd.max()), "peak": float(peak[-1])}


def drawdown_scale(dd: float | None, steps: Sequence[tuple[float, float]] = DD_STEPS) -> float:
    """Множитель лимитов по текущей просадке: монотонно не растёт с просадкой и никогда не больше 1.
    Неизвестная просадка (None/NaN) — консервативно 0 (новых позиций нет)."""
    for thr, sc in steps:
        if not (0 <= sc <= 1):
            raise ValueError("множитель контроля просадки должен быть в [0, 1]: лимиты можно только сузить")
    if dd is None or not math.isfinite(dd):
        return 0.0
    scale = 1.0
    for thr, sc in sorted(steps):
        if dd >= thr:
            scale = min(scale, sc)
    return scale


def scaled_limits(limits: RiskLimits | None, scale: float) -> RiskLimits:
    """Лимиты × scale; scale обрезается в [0, 1] — расширить лимиты невозможно."""
    L = limits or RiskLimits()
    s = min(1.0, max(0.0, float(scale))) if math.isfinite(scale) else 0.0
    return RiskLimits(max_order_usd=min(L.max_order_usd, L.max_order_usd * s),
                      max_open_positions=min(L.max_open_positions, int(math.floor(L.max_open_positions * s))),
                      daily_loss_usd=min(L.daily_loss_usd, L.daily_loss_usd * s),
                      max_price_band_bps=L.max_price_band_bps, max_orders_per_day=L.max_orders_per_day)


def drawdown_control(equity: Sequence[float], limits: RiskLimits | None = None,
                     steps: Sequence[tuple[float, float]] = DD_STEPS) -> dict:
    L = limits or RiskLimits()
    st = drawdown_stats(equity)
    sc = drawdown_scale(st["current"], steps)
    new = scaled_limits(L, sc)
    return {"drawdown": st, "scale": sc, "limits_before": asdict(L), "limits_after": asdict(new),
            "steps": [list(x) for x in steps], "new_positions_allowed": new.max_open_positions > 0 and sc > 0,
            "note": "контроль просадки только уменьшает лимиты; восстановление — при уменьшении просадки",
            "label": LABEL, "trading_permission": "none"}


# ============================================================================================ экспозиции и P&L
def exposures(positions: Mapping[str, float], instruments: Mapping[str, Instrument],
              fx_usd: Mapping[str, float] | None = None) -> dict:
    """Экспозиция по классам активов и валютам в USD. `positions` — рыночная стоимость в валюте инструмента;
    `fx_usd` — USD за единицу валюты. Нет курса — позиция исключается из итога и отмечается (курс не выдумывается)."""
    fx = {"USD": 1.0, **(fx_usd or {})}
    by_class: dict[str, float] = {}
    by_ccy: dict[str, float] = {}
    usd: dict[str, float] = {}
    missing_fx, unknown, refused = [], [], []
    for s, v in positions.items():
        inst = instruments.get(s)
        if inst is None:
            unknown.append(s)
            continue
        try:
            assert_holdable(inst)
        except NotHoldable as e:
            refused.append({"symbol": s, "reason": str(e)})
            continue
        rate = fx.get(inst.currency)
        if not _pos_finite(rate):
            missing_fx.append({"symbol": s, "currency": inst.currency})
            continue
        u = float(v) * float(rate)
        usd[s] = u
        by_class[inst.asset_class] = by_class.get(inst.asset_class, 0.0) + u
        by_ccy[inst.currency] = by_ccy.get(inst.currency, 0.0) + u
    gross = sum(abs(x) for x in usd.values())

    def share(d):
        return {k: {"usd": round(v, 2), "share": round(abs(v) / gross, 6) if gross else None} for k, v in d.items()}
    return {"positions_usd": {k: round(v, 2) for k, v in usd.items()}, "by_asset_class": share(by_class),
            "by_currency": share(by_ccy), "gross_usd": round(gross, 2), "net_usd": round(sum(usd.values()), 2),
            "concentration": concentration(usd), "missing_fx": missing_fx, "unknown_instruments": unknown,
            "refused": refused, "label": LABEL, "trading_permission": "none"}


def aggregate_pnl(rows: Sequence[Mapping], fx_usd: Mapping[str, float] | None = None) -> dict:
    """Сводный результат после комиссий в USD: строки {symbol, currency, asset_class, realized, unrealized, fees}."""
    fx = {"USD": 1.0, **(fx_usd or {})}
    tot = {"realized": 0.0, "unrealized": 0.0, "fees": 0.0}
    by_class: dict[str, dict] = {}
    missing = []
    for r in rows:
        rate = fx.get(r.get("currency", "USD"))
        if not _pos_finite(rate):
            missing.append(r.get("symbol"))
            continue
        vals = {k: float(r.get(k) or 0.0) * rate for k in tot}
        for k in tot:
            tot[k] += vals[k]
        c = by_class.setdefault(r.get("asset_class", "?"), {"realized": 0.0, "unrealized": 0.0, "fees": 0.0})
        for k in tot:
            c[k] += vals[k]
    gross = tot["realized"] + tot["unrealized"]
    return {"gross_pnl_usd": round(gross, 2), "fees_usd": round(tot["fees"], 2),
            "net_pnl_usd": round(gross - tot["fees"], 2), "realized_usd": round(tot["realized"], 2),
            "unrealized_usd": round(tot["unrealized"], 2),
            "by_asset_class": {k: {**{x: round(y, 2) for x, y in v.items()},
                                   "net": round(v["realized"] + v["unrealized"] - v["fees"], 2)}
                               for k, v in by_class.items()},
            "missing_fx": missing, "label": LABEL, "trading_permission": "none", "account": "virtual"}


def portfolio_plan(returns: Mapping[str, Sequence[float]], *, method: str = "erc", cap: float = 0.4,
                   periods_per_year: int = 365, shrink: float | None = None) -> dict:
    """Целевые доли по риску (erc — равный вклад, inverse_vol — обратная волатильность) с ограничением доли."""
    c = shrunk_covariance(returns, shrink)
    names, cov = c["symbols"], c["cov"]
    if method == "erc":
        w = erc_weights(cov, names, cap)
    elif method == "inverse_vol":
        w = inverse_vol_weights({s: math.sqrt(max(cov[i, i], 0)) for i, s in enumerate(names)}, cap)
    else:
        raise ValueError("method: erc или inverse_vol")
    rep = portfolio_risk(returns, w, periods_per_year=periods_per_year, shrink=c["shrinkage"])
    notes = []
    if any(abs(v - cap) < 1e-9 for v in w.values()):
        notes.append(f"доля ограничена {cap:.0%}: вклады в риск после ограничения не строго равны")
    if sum(w.values()) < 1 - 1e-9:
        notes.append("сумма долей < 1 из-за ограничения — остаток остаётся деньгами виртуального счёта")
    return {"method": method, "cap": cap, "weights": w, "risk": rep, "notes": notes, "label": LABEL,
            "trading_permission": "none"}
