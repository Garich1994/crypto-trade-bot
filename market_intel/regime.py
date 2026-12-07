"""Market Regime Analyst: детерминированная классификация режима рынка на момент `as_of`.

Режимы (приоритет сверху вниз — первый выполненный становится основным, остальные — флаги):
| режим            | правило (только прошлые закрытые свечи)                                                   |
|------------------|-------------------------------------------------------------------------------------------|
| Undetermined     | данных мало или они устарели                                                              |
| Market Stress    | перцентиль реализованной волатильности ≥ 95 И просадка от максимума окна ≤ −15 %          |
| High Volatility  | перцентиль реализованной волатильности ≥ 85                                               |
| Low Liquidity    | перцентиль оборота ≤ 10 или бары с нулевым объёмом в окне                                 |
| Bullish          | цена выше скользящей средней TREND и доходность окна > +0,5·σ окна                        |
| Bearish          | цена ниже скользящей средней TREND и доходность окна < −0,5·σ окна                        |
| Sideways         | остальное                                                                                 |

Режим — описание, а не прогноз и не указание к действию. Пороги фиксированы в коде (версия `RULES_VERSION`):
их изменение — новая версия правил, а не подстройка под результат.
"""
from __future__ import annotations

import numpy as np

from market_intel import liquidity, pit, volatility

RULES_VERSION = "regime-1"
REGIMES = ("Bullish", "Bearish", "Sideways", "High Volatility", "Low Liquidity", "Market Stress", "Undetermined")
RU = {"Bullish": "восходящий", "Bearish": "нисходящий", "Sideways": "боковой", "High Volatility": "высокая волатильность",
      "Low Liquidity": "низкая ликвидность", "Market Stress": "стресс рынка", "Undetermined": "не определён"}
TREND = 100
WINDOW = 30
STRESS_PCT, HIGHVOL_PCT, LOWLIQ_PCT = 95.0, 85.0, 10.0
STRESS_DD = -0.15
TREND_K = 0.5
MIN_BARS = TREND + 3 * WINDOW


def classify(s, as_of_ms: int, *, max_bars: int | None = 5000) -> dict:
    v = pit.view(s, as_of_ms, max_bars=max_bars)
    base = {"module": "regime", "rules_version": RULES_VERSION, "as_of_ms": int(as_of_ms),
            "provenance": v.provenance, "data_status": v.status, "bars": len(v)}
    if v.status != "ok" or len(v) < MIN_BARS:
        why = "данные устарели" if v.status == "stale" else f"мало закрытых свечей (нужно ≥ {MIN_BARS})"
        return {**base, "regime": "Undetermined", "regime_ru": RU["Undetermined"], "flags": [], "confidence": "none",
                "reason": why, "evidence": {}}
    vol = volatility.analyze(s, as_of_ms, window=WINDOW, max_bars=max_bars)
    liq = liquidity.analyze(s, as_of_ms, window=WINDOW, max_bars=max_bars)
    c = v.close
    sma = float(np.mean(c[-TREND:]))
    r = pit.log_returns(c)
    win_ret = float(np.log(c[-1] / c[-WINDOW - 1]))
    sigma_win = float(np.std(r[-WINDOW:], ddof=1) * np.sqrt(WINDOW))
    dd = float(c[-1] / np.max(c[-WINDOW:]) - 1.0)
    rvp = vol.get("rv_percentile")
    tvp = liq.get("turnover_percentile")
    flags = []
    if rvp is not None and rvp >= STRESS_PCT and dd <= STRESS_DD:
        flags.append("Market Stress")
    if rvp is not None and rvp >= HIGHVOL_PCT:
        flags.append("High Volatility")
    if (tvp is not None and tvp <= LOWLIQ_PCT) or liq.get("zero_volume_bars", 0) > 0:
        flags.append("Low Liquidity")
    margin = win_ret / sigma_win if sigma_win > 0 else 0.0
    if c[-1] > sma and margin > TREND_K:
        trend = "Bullish"
    elif c[-1] < sma and margin < -TREND_K:
        trend = "Bearish"
    else:
        trend = "Sideways"
    flags.append(trend)
    primary = flags[0]
    # уверенность: насколько далеко от порогов (у трендовых режимов — от TREND_K)
    if primary in ("Bullish", "Bearish"):
        conf = "high" if abs(margin) >= 2 * TREND_K else "medium"
    elif primary == "Sideways":
        conf = "medium" if abs(margin) <= TREND_K / 2 else "low"
    else:
        conf = "high" if (rvp or 0) >= 97.5 or (tvp is not None and tvp <= 5) else "medium"
    return {**base, "regime": primary, "regime_ru": RU[primary], "flags": flags[1:], "trend": trend,
            "confidence": conf, "reason": "правила " + RULES_VERSION,
            "evidence": {"close": float(c[-1]), "sma_trend": sma, "window_log_return": win_ret,
                         "window_sigma": sigma_win, "trend_margin_sigma": margin, "drawdown_from_window_high": dd,
                         "rv_percentile": rvp, "turnover_percentile": tvp}}
