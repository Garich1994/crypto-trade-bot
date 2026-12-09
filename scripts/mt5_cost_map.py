"""Карта издержек сделки в долях R: инструмент × час суток (UTC) × размер стопа (пакет «intraday cost», 2026-12-09).

Только отрезок РАЗРАБОТКИ (первые 70 % общего периода M15, как в protocol.Data) — карта выбирает инструменты и окна
для предрегистрации, поэтому финальная выборка в ней не используется. Модель издержек — `costs.SymbolCosts` без изменений:
вход по ask (спред бара, не меньше медианы ряда), проскальзывание 0.25 медианного спреда на входе и на стопе.

    издержки в R = (спред_входа + 2·slip) / (стоп + slip)      — как cost_usd / risk_usd в симуляторе

Стопы: 1.5·ATR14 рабочего таймфрейма (M15, H1, H4 — значение последнего ЗАКРЫТОГО бара этого таймфрейма) и
0.5/1.0·ATR14(D1) последних закрытых суток. Все бары M15 разработки — гипотетические моменты входа (без правила).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_cost_map.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import features as F  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.costs import BASE  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5" / "research"
STOPS = {"m15_1.5atr": ("15m", 1.5), "h1_1.5atr": ("1h", 1.5), "h4_1.5atr": ("4h", 1.5),
         "d1_0.5atr": ("1d", 0.5), "d1_1.0atr": ("1d", 1.0)}
TF_S = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def asof_atr(hist, sym: str, tf: str, t_entry: np.ndarray) -> np.ndarray:
    """ATR14 последнего бара `tf`, закрытого не позже момента входа."""
    rows = [r for r in hist.bars(sym, tf) if not r.get("tz_uncertain")]
    b = F.from_rows(sym, tf, rows)
    a = F.atr(b)
    close_t = b.t + TF_S[tf]
    i = np.searchsorted(close_t, t_entry, side="right") - 1
    out = np.full(len(t_entry), np.nan)
    ok = i >= 0
    out[ok] = a[i[ok]]
    return out


def main() -> int:
    hist = MT5History()
    data = PR.Data(hist, "15m", PR.UNIVERSE)
    dev0, dev1 = data.start, data.oos_start
    rep = {"generated_at": PR._iso(time.time()), "dev": [PR._iso(dev0), PR._iso(dev1)], "model": "costs.BASE",
           "formula": "(spread_entry + 2*slip) / (stop + slip)", "stops": {k: list(v) for k, v in STOPS.items()},
           "symbols": {}}
    for s, b in sorted(data.bars.items()):
        c = data.costs(s, BASE)
        a, z = data.idx(s, dev0), data.idx(s, dev1)
        e = np.arange(a + 1, z)                          # вход на открытии бара e
        sp = c.spread_pts[e] * c.pt
        valid = broken_ok(b)[e]
        hrs = (b.t[e] // 3600) % 24
        sym = {"median_spread_pts": c.med_spread, "slip_pts": c.slip / c.pt, "by_stop": {}}
        for k, (tf, m) in STOPS.items():
            atr = asof_atr(hist, s, tf, b.t[e])
            d = m * atr
            ok = valid & np.isfinite(d) & (d > 0)
            cr = (sp[ok] + 2 * c.slip) / (d[ok] + c.slip)
            ratio = d[ok] / (c.med_spread * c.pt)
            hh = hrs[ok]
            by_h = {int(h): round(float(np.median(cr[hh == h])), 4) for h in range(24) if np.any(hh == h)}
            sym["by_stop"][k] = {"median_cost_r": round(float(np.median(cr)), 4),
                                 "p90_cost_r": round(float(np.quantile(cr, 0.9)), 4),
                                 "median_stop_in_spreads": round(float(np.median(ratio)), 1),
                                 "by_hour_utc": by_h,
                                 "best_4h_window": _best_window(by_h, 4)}
        rep["symbols"][s] = sym
        print(s, {k: (v["median_cost_r"], v["best_4h_window"]) for k, v in sym["by_stop"].items()}, flush=True)
    PRIVATE.mkdir(parents=True, exist_ok=True)
    out = PRIVATE / f"cost-map-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print("карта:", out)
    return 0


def broken_ok(b: F.Bars) -> np.ndarray:
    """False на битых барах (XPD/XPT 2026-10-26): диапазон > 20× медианы 200 предыдущих баров или low ≤ 0."""
    import pandas as pd
    rng = b.h - b.l
    med = pd.Series(rng).shift(1).rolling(200, min_periods=50).median().to_numpy()
    with np.errstate(invalid="ignore"):
        bad = (b.l <= 0) | (rng > 20 * med)
    return ~bad


def _best_window(by_h: dict, w: int) -> dict:
    best = None
    for h0 in range(24):
        hs = [(h0 + i) % 24 for i in range(w)]
        if not all(h in by_h for h in hs):
            continue
        v = float(np.mean([by_h[h] for h in hs]))
        if best is None or v < best["mean_cost_r"]:
            best = {"start_utc": h0, "hours": w, "mean_cost_r": round(v, 4)}
    return best or {}


if __name__ == "__main__":
    sys.exit(main())
