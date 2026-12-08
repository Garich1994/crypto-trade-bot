"""Виртуальные профили капитала: размер позиции, минимальный лот и шаг объёма, маржа, лимиты, метрики в USD.

Только исследование и сравнение: профили не связаны со счётом и не повышают его лимиты. Отдельный профиль
`owner_caps` воспроизводит РЕАЛЬНЫЕ лимиты демо-счёта (убыток за день $100, номинал позиции $1000,
не более 3 позиций, плечо ≤ 5) и показывает, какая доля сделок вообще исполнима при таких лимитах.

Правила допуска сделки (как в демо-движке): риск до стопа ≤ доли капитала; остаток дневного бюджета риска
(дневной лимит − реализованный убыток дня − риск открытых позиций до стопов) ≥ риску новой; число открытых
позиций; суммарный номинал ≤ плечо × капитал; маржа (номинал / 100) ≤ доли капитала; объём округляется
ВНИЗ до шага; меньше минимального лота — сделка не исполнима (`min_lot`).

Капитал не реинвестируется (риск считается от начального капитала): так профили сравнимы между собой.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np

from backtest_engine.metrics import stationary_bootstrap

ANN = 252.0          # торговых дней в году для форекса/CFD (пн–пт)
LEVERAGE = 100.0     # плечо счёта MetaQuotes-Demo (1:100)


@dataclass(frozen=True)
class Profile:
    key: str
    label: str
    capital: float
    risk_frac: float              # риск до стопа на сделку, доля капитала
    max_open: int
    daily_loss_frac: float | None
    daily_loss_usd: float | None = None
    max_position_usd: float | None = None
    max_leverage: float = 5.0
    max_margin_frac: float = 0.5


PROFILES = {
    "conservative": Profile("conservative", "Conservative $10 000", 10_000, 0.0025, 3, 0.01),
    "standard": Profile("standard", "Standard $50 000", 50_000, 0.005, 5, 0.02),
    "professional": Profile("professional", "Professional $100 000", 100_000, 0.005, 8, 0.02),
    "institutional": Profile("institutional", "Institutional $1 000 000", 1_000_000, 0.0025, 10, 0.01),
    # реальные лимиты демо-счёта …986 (OWNER_CAPS): не повышаются исследованием
    "owner_caps": Profile("owner_caps", "Лимиты владельца (демо-счёт)", 1_000_000, 0.005, 3, None,
                          daily_loss_usd=100.0, max_position_usd=1000.0, max_margin_frac=0.2),
}


def _floor_step(x: float, step: float) -> float:
    return math.floor(x / step + 1e-9) * step


def size(tr: dict, spec: dict, prof: Profile, risk_cap_usd: float) -> tuple[float, str | None]:
    """Объём в лотах (≥ min lot, кратный шагу) или (0, причина)."""
    vmin, vstep = float(spec.get("volume_min") or 0.01), float(spec.get("volume_step") or 0.01)
    vmax = float(spec.get("volume_max") or 1e9)
    if tr["risk_usd"] <= 0:
        return 0.0, "no_risk"
    lots = risk_cap_usd / tr["risk_usd"]
    if prof.max_position_usd is not None:
        lots = min(lots, prof.max_position_usd / tr["notional_usd"])
    lots = min(_floor_step(lots, vstep), vmax)
    if lots < vmin - 1e-12:
        return 0.0, "min_lot"
    return round(lots, 8), None


def run(trades: list[dict], specs: dict[str, dict], prof: Profile) -> dict:
    """Хронологическая симуляция портфеля. trades: dict с entry_t, exit_t, symbol, risk_usd, pnl_usd,
    notional_usd, mae_usd (всё на 1 лот). Для пар — symbol = 'A/B', объём ноги B = lots × lots_b_per_lot_a."""
    tr = sorted(trades, key=lambda x: (x["entry_t"], x["symbol"]))
    open_: list[dict] = []
    equity = prof.capital
    realized_by_day: dict[int, float] = {}
    done: list[dict] = []
    skipped: dict[str, int] = {}
    daily_cap = min(v for v in (prof.daily_loss_usd,
                                prof.daily_loss_frac * prof.capital if prof.daily_loss_frac else None)
                    if v is not None)

    def close_until(t):
        nonlocal equity
        for p in sorted([p for p in open_ if p["exit_t"] <= t], key=lambda p: p["exit_t"]):
            pnl = p["pnl_usd"] * p["lots"]
            equity += pnl
            d = p["exit_t"] // 86400
            realized_by_day[d] = realized_by_day.get(d, 0.0) + pnl
            done.append({**p, "pnl": pnl, "mae": p["mae_usd"] * p["lots"]})
            open_.remove(p)

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    for t in tr:
        close_until(t["entry_t"])
        if len(open_) >= prof.max_open:
            skip("max_open")
            continue
        if any(p["symbol"] == t["symbol"] for p in open_):
            skip("same_symbol_open")
            continue
        day = t["entry_t"] // 86400
        lost_today = -min(0.0, realized_by_day.get(day, 0.0))
        open_risk = sum(p["risk_usd"] * p["lots"] for p in open_)
        remaining = daily_cap - lost_today - open_risk
        risk_cap = min(prof.risk_frac * prof.capital, remaining)
        if risk_cap <= 0:
            skip("risk_budget")
            continue
        if "/" in t["symbol"]:
            a, b = t["symbol"].split("/")
            lots, why = size(t, specs[a], prof, risk_cap)
            if why is None:
                lb = _floor_step(lots * t["lots_b_per_lot_a"], float(specs[b].get("volume_step") or 0.01))
                if lb < float(specs[b].get("volume_min") or 0.01):
                    why = "min_lot_leg_b"
        else:
            lots, why = size(t, specs[t["symbol"]], prof, risk_cap)
        if why:
            skip(why)
            continue
        notional = t["notional_usd"] * lots * (2 if "/" in t["symbol"] else 1)
        if sum(p["notional_usd"] * p["lots"] for p in open_) + notional > prof.max_leverage * prof.capital:
            skip("leverage")
            continue
        margin = notional / LEVERAGE
        if sum(p["notional_usd"] * p["lots"] for p in open_) / LEVERAGE + margin > prof.max_margin_frac * prof.capital:
            skip("margin")
            continue
        open_.append({**t, "lots": lots, "margin": margin})
    close_until(float("inf"))
    return metrics(done, prof, skipped, len(tr))


def _daily(done: list[dict], capital: float) -> tuple[np.ndarray, np.ndarray]:
    if not done:
        return np.array([]), np.array([])
    days = np.array([d["exit_t"] // 86400 for d in done])
    pnl = np.array([d["pnl"] for d in done])
    d0, d1 = int(days.min()), int(days.max())
    all_days = np.arange(d0, d1 + 1)
    wd = (all_days + 3) % 7                    # 0 = понедельник (1970-01-01 — четверг)
    biz = all_days[wd < 5]
    by = np.zeros(len(biz))
    pos = np.searchsorted(biz, days)
    pos = np.clip(pos, 0, len(biz) - 1)        # результат выходных переносится на ближайший рабочий день
    np.add.at(by, pos, pnl)
    eq = capital + np.cumsum(by)
    return biz, eq


def metrics(done: list[dict], prof: Profile, skipped: dict, offered: int, *, n_boot: int = 1000,
            seed: int = 17) -> dict:
    pnl = np.array([d["pnl"] for d in done], float)
    n = len(pnl)
    out = {"profile": prof.key, "label": prof.label, "capital": prof.capital, "offered": offered, "trades": n,
           "skipped": skipped, "executable_share": round(n / offered, 4) if offered else None}
    if n == 0:
        out.update({"net_profit": 0.0, "roi": 0.0, "note": "ни одна сделка не исполнима при лимитах профиля"})
        return out
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    _, eq = _daily(done, prof.capital)
    peak = np.maximum.accumulate(np.r_[prof.capital, eq])
    dd = (peak - np.r_[prof.capital, eq])
    r = np.diff(np.r_[prof.capital, eq]) / np.r_[prof.capital, eq][:-1]
    out["_equity"] = eq                        # дневная кривая (для Монте-Карло; в отчёт не пишется)
    sd = r.std(ddof=1) if len(r) > 1 else 0.0
    down = math.sqrt(float(np.mean(np.minimum(r, 0) ** 2))) if len(r) else 0.0
    years = len(r) / ANN
    out.update({
        "net_profit": round(float(pnl.sum()), 2),
        "roi": round(float(pnl.sum()) / prof.capital, 6),
        "cagr": (round((eq[-1] / prof.capital) ** (1 / years) - 1, 6) if years >= 0.5 and eq[-1] > 0 else None),
        "win_rate": round(float(np.mean(pnl > 0)), 4),
        "profit_factor": (round(float(wins.sum() / -losses.sum()), 4) if losses.sum() < 0 else None),
        "expectancy_usd": round(float(pnl.mean()), 4),
        "avg_win": round(float(wins.mean()), 4) if len(wins) else None,
        "avg_loss": round(float(losses.mean()), 4) if len(losses) else None,
        "sharpe": round(float(r.mean() / sd * math.sqrt(ANN)), 4) if sd > 0 and len(r) >= 30 else None,
        "sortino": round(float(r.mean() / down * math.sqrt(ANN)), 4) if down > 0 and len(r) >= 30 else None,
        "max_drawdown_usd": round(float(dd.max()), 2),
        "max_drawdown_pct": round(float((dd / peak).max()), 6),
        "worst_trade_mae_usd": round(float(max(d["mae"] for d in done)), 2),
        "days": len(r),
        "drawdown_note": "просадка по закрытым сделкам; плавающая внутри сделки — в worst_trade_mae_usd",
    })
    if len(r) >= 30:
        idx = stationary_bootstrap(r, n_boot, seed)
        sims = r[idx]
        tot = np.prod(1 + sims, axis=1) - 1
        out["ci95_total_return"] = [round(float(np.quantile(tot, 0.025)), 6), round(float(np.quantile(tot, 0.975)), 6)]
        out["ci95_mean_daily"] = [round(float(np.quantile(sims.mean(axis=1), 0.025)), 8),
                                  round(float(np.quantile(sims.mean(axis=1), 0.975)), 8)]
    return out


def to_dicts(trades) -> list[dict]:
    return [t.to_dict() if hasattr(t, "to_dict") else t for t in trades]


def profile_table() -> list[dict]:
    return [asdict(p) for p in PROFILES.values()]
