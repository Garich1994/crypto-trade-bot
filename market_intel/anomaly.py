"""Anomaly Detector: цена, объём, расхождение источников, разрыв закономерностей, качество данных.

Аномалия — пометка для исследователя, НЕ торговое указание (`is_trading_signal` всегда False). Данные с аномалиями
не удаляются и не исправляются: реальные аномальные рыночные события остаются в истории.

Уверенность:
- high   — |z| ≥ 6 и данные без пропусков в окне;
- medium — |z| ≥ 4;
- low    — порог не достигнут сильно или в окне есть пропуски (возможна ошибка данных, а не событие рынка).
"""
from __future__ import annotations

import hashlib

import numpy as np

from market_intel import pit

WINDOW = 200
Z_MED, Z_HIGH = 4.0, 6.0
DIVERGENCE_BPS = 50.0
CORR_BREAK = 0.5


def _conf(z: float, gaps: int) -> str:
    if gaps:
        return "low"
    return "high" if abs(z) >= Z_HIGH else "medium" if abs(z) >= Z_MED else "low"


def _aid(*parts) -> str:
    return "an_" + hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:16]


def _item(kind, symbol, t_ms, z, conf, detail, prov) -> dict:
    return {"anomaly_id": _aid(kind, symbol, t_ms), "kind": kind, "symbol": symbol, "bar_open_ms": int(t_ms),
            "z": None if z is None else float(z), "confidence": conf, "detail": detail, "provenance": prov,
            "is_trading_signal": False}


def scan(s, as_of_ms: int, *, window: int = WINDOW, lookback: int = 1, max_bars: int | None = 5000) -> dict:
    """Аномалии последних `lookback` закрытых свечей относительно предшествующего окна."""
    v = pit.view(s, as_of_ms, max_bars=max_bars)
    out = {"module": "anomaly", "as_of_ms": int(as_of_ms), "data_status": v.status, "provenance": v.provenance,
           "items": []}
    if v.status == "no_data" or len(v) < window + lookback + 1:
        return {**out, "status": "insufficient_data", "min_bars": window + lookback + 1}
    r = pit.log_returns(v.close)
    qv = np.array(v.quote_volume, dtype=float)
    miss = ~np.isfinite(qv)
    qv[miss] = v.volume[miss] * v.close[miss]
    lq = np.log(np.where(qv > 0, qv, np.nan))
    d = np.diff(v.open_time)
    for j in range(lookback):
        i = len(v) - 1 - j                         # индекс свечи
        lo = i - window
        gaps = int(np.sum(d[lo:i] > v.step))
        t = int(v.open_time[i])
        if gaps:
            out["items"].append(_item("data_quality", v.symbol, t, None, "low",
                                      f"в окне {gaps} пропуск(ов) свечей", v.provenance))
        z = pit.robust_z(r[lo:i - 1], float(r[i - 1]))           # r[i-1] — доходность свечи i
        if z is not None and abs(z) >= Z_MED:
            out["items"].append(_item("price", v.symbol, t, z, _conf(z, gaps),
                                      f"изменение цены {float(np.expm1(r[i - 1])) * 100:+.2f} %", v.provenance))
        if np.isfinite(lq[i]):
            zv = pit.robust_z(lq[lo:i], float(lq[i]))
            if zv is not None and abs(zv) >= Z_MED:
                out["items"].append(_item("volume", v.symbol, t, zv, _conf(zv, gaps),
                                          "объём " + ("выше" if zv > 0 else "ниже") + " обычного", v.provenance))
        if np.any(v.high[i] < v.low[i]) or v.close[i] <= 0:
            out["items"].append(_item("data_quality", v.symbol, t, None, "low", "некорректная свеча", v.provenance))
    return {**out, "status": "ok" if v.status == "ok" else "stale_data"}


def divergence(a, b, as_of_ms: int, *, quote_a: str, quote_b: str, threshold_bps: float = DIVERGENCE_BPS,
               bars: int = 1) -> dict:
    """Расхождение одного актива между источниками. Разные валюты котировки (USD ≠ USDT ≠ USDC) — несравнимо."""
    va, vb = pit.view(a, as_of_ms), pit.view(b, as_of_ms)
    base = {"module": "anomaly.divergence", "as_of_ms": int(as_of_ms), "pair": [va.provenance, vb.provenance],
            "items": []}
    if quote_a.upper() != quote_b.upper():
        return {**base, "status": "not_comparable",
                "reason": f"разные валюты котировки {quote_a} и {quote_b}: USD ≠ USDT ≠ USDC"}
    common = np.intersect1d(va.open_time, vb.open_time)
    if not len(common):
        return {**base, "status": "insufficient_data"}
    for t in common[-bars:]:
        ca = float(va.close[np.searchsorted(va.open_time, t)])
        cb = float(vb.close[np.searchsorted(vb.open_time, t)])
        bps = (ca - cb) / ((ca + cb) / 2) * 1e4
        if abs(bps) >= threshold_bps:
            conf = "high" if abs(bps) >= 4 * threshold_bps else "medium"
            base["items"].append(_item("source_divergence", va.symbol, int(t), None, conf,
                                       f"расхождение закрытий {bps:+.1f} б.п. ({va.provenance['source']} vs "
                                       f"{vb.provenance['source']})", [va.provenance, vb.provenance]))
    return {**base, "status": "ok"}


def pattern_break(corr_result: dict, *, threshold: float = CORR_BREAK) -> dict:
    """Разрыв закономерности: корреляция пары изменилась сильнее порога между соседними окнами."""
    items = []
    if corr_result.get("status") != "ok":
        return {"module": "anomaly.pattern_break", "status": corr_result.get("status"), "items": items}
    for ch in corr_result.get("largest_changes", []):
        if abs(ch["change"]) >= threshold:
            items.append(_item("pattern_break", "/".join(ch["pair"]), corr_result["as_of_ms"], None,
                               "medium" if abs(ch["change"]) < 0.8 else "high",
                               f"корреляция {ch['prev']:+.2f} → {ch['now']:+.2f}", corr_result.get("provenance")))
    return {"module": "anomaly.pattern_break", "status": "ok", "items": items}
