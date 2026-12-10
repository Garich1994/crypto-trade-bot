"""Три мультитаймфреймовые гипотезы long-only на крипто-споте — ПРЕДРЕГИСТРАЦИЯ пакета crypto_mtf (2026-12-09).

Этот файл — только определения (данные, гипотезы, исполнение, издержки, периоды, метрики, правило решения). Он
фиксируется в git ДО загрузки данных и ДО любого расчёта результатов и после коммита не меняется; хеш
`definition_sha()` записывается в docs/CRYPTO_MTF.md и в учёт испытаний реестра (`Registry.record_trials`).
Реализация — `strategy_lab/crypto_mtf.py`, запуск — `scripts/research_crypto_mtf.py`.

Параметры ФИКСИРОВАНЫ: перебора нет, подстройки после результатов нет. Любое последующее исследование — только
описательное и для решений не используется. Ордеров, аккаунтов, ключей, плеча и деривативов нет; бюджет $0.
"""
from __future__ import annotations

import hashlib
import json

TITLE = "Crypto spot MTF long-only hypotheses (crypto_mtf) 2026-12-09"
NOTE_TAG = "crypto_mtf"
N_TRIALS = 3                      # H1, H2, H3 — по одному фиксированному набору параметров

# ------------------------------------------------------------------------------------------------ данные
#: Только публичные архивы Binance spot: data.binance.vision (месячные zip свечей + .CHECKSUM, SHA-256 сверяется).
#: Источник `binance` в market_data/source_policy.py: approved, collect/store/research, рынок spot, хосты
#: data.binance.vision и data-api.binance.vision. Фьючерсы, funding и OI НЕ используются (запрещены политикой).
#: Пары USDT — заместитель пар USD у Alpaca (ограничение: базис USDT/USD, другая ликвидность и спред площадки).
DATA = {
    "source": "binance-vision:spot", "market": "crypto_spot",
    "url": "https://data.binance.vision/data/spot/monthly/klines/{sym}/{tf}/{sym}-{tf}-{yyyy}-{mm}.zip",
    "checksum": "<url>.CHECKSUM (sha256)",
    "cache": "~/cp-private/research/crypto-mtf/cache (вне git)",
    "rate_limit": "<= 2 запросов/с, повторы с экспоненциальной паузой",
    "attribution": "Market data: Binance Vision (CC BY-NC-SA 4.0)",
    "download_tfs": ("1h", "15m"),
    "derived_tfs": "4h и 1d — агрегация 1h по UTC (границы 00/04/08/12/16/20 ч и сутки UTC) из имеющихся часовых "
                   "баров: open первого, high max, low min, close последнего, volume сумма; сверка с несколькими "
                   "загруженными файлами 1d/4h (описательно)",
    "timestamps": "open_time в мс (с 2025-01 в файлах spot — микросекунды, приводятся к мс)",
    "volume": "объём в базовом активе (колонка 5)",
    "not_used": "фьючерсы USDT-M, funding, open interest",
}
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT")
#: Загрузка с 2018-05 (разогрев индикаторов до начала оценки) по 2026-11; SOL — с листинга 2020-08, LINK — с 2019-01.
DOWNLOAD_FROM = "2018-05"
DOWNLOAD_TO = "2026-11"
#: Разогрев: сигнал допускается, только если у символа есть >= 200 баров D1 истории до бара решения.
WARMUP_D1_BARS = 200

# ------------------------------------------------------------------------------------------------ периоды
#: Принадлежность сделки периоду — по времени входа. IS: 2019-01-01 … 2022-12-31; OOS: 2023-01-01 … 2026-11-30.
#: ВАЖНО: OOS-период УЖЕ ВИДЕН в предыдущих крипто-исследованиях проекта (xinst2, mrpairs, pmom, cvol —
#: D1 тех же монет) и не является нетронутым; единственная по-настоящему независимая проверка — будущая
#: виртуальная торговля (Shadow). Сделка, открытая на конце данных, закрывается по close последнего бара.
PERIODS = {"IS": ("2019-01-01", "2023-01-01"), "OOS": ("2023-01-01", "2026-12-01")}

# ------------------------------------------------------------------------------------------------ издержки
#: На сторону, доля цены: база 0.30 % (тейкер Alpaca crypto 0.25 % + 0.05 % полуспред/проскальзывание), стресс 0.60 %.
#: Чистый результат сделки: pnl = exit − entry − c·(entry + exit); R = pnl / (entry − stop); % = pnl / entry.
COSTS = {"base": 0.0030, "stress": 0.0060, "fee": 0.0025, "half_spread_slippage": 0.0005}

# ------------------------------------------------------------------------------------------------ общие правила
#: Индикаторы: EMA(n) — alpha = 2/(n+1), старт — SMA первых n значений (определена с n-го бара); ATR14 — Уайлдер
#: (RMA истинного диапазона, старт — SMA первых 14 TR). Индикаторы считаются по ЗАКРЫТЫМ барам своего ТФ; значение
#: старшего ТФ используется в решении на младшем ТФ, только если бар старшего ТФ закрылся (время закрытия <=
#: времени закрытия бара решения). «Последние N баров» — последние N баров ряда (пропуски данных не заполняются).
COMMON = {
    "direction": "long only, spot, no leverage",
    "positions": "one position per coin at a time; candidates are generated from data only and accepted greedily "
                 "in entry-time order if entry time >= exit time of the previous trade of that coin",
    "indicators": "EMA seeded with SMA(n); ATR14 Wilder seeded with SMA(14) of TR",
    "htf_availability": "a higher-TF bar is usable only when its close time <= decision bar close time",
    "intrabar": "if stop and target are both touched in the same bar -> stop (conservative)",
    "gaps": "if a bar opens at or beyond the stop -> fill at that bar's open; target fills at the target price",
    "costs": "subtracted from every trade (both sides)",
    "end_of_data": "open trade closed at the last available close",
}

# ------------------------------------------------------------------------------------------------ гипотезы
#: Тексты — дословно из задания владельца; уточнения (`clarifications`) фиксируют неоднозначности ДО данных.
HYPOTHESES = {
    "H1": {
        "name": "MTF trend pullback (Trend Following + Pullback)",
        "text": (
            "Regime: last closed D1 close > EMA50(D1) and EMA50(D1) higher than 10 D1 bars ago; last closed H4 "
            "close > EMA50(H4). Pullback: within the last 6 closed H1 bars at least one H1 low <= EMA20(H1). "
            "Trigger: an H1 close above the highest high of the 3 preceding H1 bars. Entry refinement (M15): during "
            "the next 4 M15 bars, enter at the open of the M15 bar following the first M15 close above the trigger "
            "H1 bar's high; if none, skip. Stop: lowest low of the last 6 H1 bars - 0.2xATR14(H1); skip if stop "
            "distance < 0.5 % or > 6 % of entry. Exit: stop; or first H4 close below EMA20(H4) (exit at next H4 "
            "open); or 10 days max hold."),
        "params": {"d1_ema": 50, "d1_slope_lag": 10, "h4_ema": 50, "h1_pullback_ema": 20, "pullback_bars": 6,
                   "trigger_lookback": 3, "m15_bars": 4, "stop_lookback": 6, "stop_atr_mult": 0.2, "atr": 14,
                   "min_stop_pct": 0.005, "max_stop_pct": 0.06, "exit_h4_ema": 20, "max_hold_days": 10},
        "clarifications": (
            "decision at close of H1 bar i (trigger bar); 'last 6 closed H1 bars' = bars i-5..i, each low compared "
            "with EMA20(H1) of the same bar; trigger: close[i] > max(high[i-3..i-1])",
            "M15 window: the 4 M15 bars with open time in [close(i), close(i)+60 min); entry at the open of the M15 "
            "bar right after the first one whose close > high[i] (this may be the first M15 bar of the next hour)",
            "stop = min(low[i-5..i]) - 0.2*ATR14(H1)[i]; stop distance % = (entry - stop)/entry",
            "trade path simulated on M15 bars from the entry bar; H4 exit: first H4 bar with close time > entry "
            "time whose close < EMA20(H4) -> exit at the open of the next bar (= next H4 open); max hold: exit at "
            "the open of the first M15 bar with open time >= entry + 10 days",
            "no target"),
    },
    "H2": {
        "name": "Volatility compression -> volume breakout -> retest (Volatility Expansion + Volume Breakout + "
                "Breakout & Retest)",
        "text": (
            "Regime: last closed D1 close > EMA100(D1). Compression: ATR14(H4)/close of the last closed H4 bar in "
            "the lowest 25 % of its previous 180 H4 values. Breakout: an H4 close above the highest high of the "
            "previous 20 H4 bars, with that H4 volume > 1.5 x median volume of the previous 50 H4 bars. Level L = "
            "that 20-bar high. Retest entry (H1): within the next 12 H1 bars after the breakout H4 bar closes, an "
            "H1 bar whose low <= L + 0.3xATR14(H1) and whose close > L -> enter at next H1 open. No retest -> no "
            "trade (no chasing). Stop: L - 1.0xATR14(H4). Exit: target entry + 3R; or stop; or 7 days max hold "
            "(exit at that H1 close)."),
        "params": {"d1_ema": 100, "atr": 14, "compression_lookback": 180, "compression_quantile": 0.25,
                   "breakout_lookback": 20, "volume_lookback": 50, "volume_mult": 1.5, "retest_h1_bars": 12,
                   "retest_atr_mult": 0.3, "stop_atr_mult_h4": 1.0, "target_r": 3.0, "max_hold_days": 7},
        "clarifications": (
            "breakout bar k (H4): close[k] > L = max(high[k-20..k-1]) and volume[k] > 1.5*median(volume[k-50..k-1]); "
            "regime D1 evaluated at close of bar k",
            "compression is the state BEFORE the breakout: x = ATR14(H4)[k-1]/close[k-1] (the last H4 bar closed "
            "before the breakout bar), compared with the previous 180 values x[k-181..k-2]: x <= their 25 % "
            "quantile (numpy linear)",
            "retest: the first of the 12 H1 bars with open time >= close(k) satisfying low <= L + 0.3*ATR14(H1) "
            "(of that H1 bar) and close > L; entry at the next H1 open",
            "stop = L - 1.0*ATR14(H4)[k]; if entry <= stop -> skip; target = entry + 3*(entry - stop)",
            "path on H1 bars from the entry bar; max hold: exit at the close of the first H1 bar whose close time "
            ">= entry + 7 days"),
    },
    "H3": {
        "name": "False breakdown / liquidity sweep & reclaim in uptrend (False Breakout + Market Structure)",
        "text": (
            "Regime: last closed D1 close > EMA50(D1). Level: the lowest low of the previous 3 completed UTC days. "
            "Sweep: an H1 bar with low < level - 0.2xATR14(H1) and close > level, and its volume >= median volume "
            "of the previous 50 H1 bars. Entry: next H1 open. Stop: that sweep bar's low - 0.1xATR14(H1). Exit: "
            "target 2R; or stop; or 48 H1 bars max."),
        "params": {"d1_ema": 50, "level_days": 3, "atr": 14, "sweep_atr_mult": 0.2, "volume_lookback": 50,
                   "stop_atr_mult": 0.1, "target_r": 2.0, "max_hold_h1_bars": 48},
        "clarifications": (
            "decision at close of H1 bar i in UTC day d; level = min(low of D1 bars d-3, d-2, d-1) (aggregated from "
            "1h); volume[i] >= median(volume[i-50..i-1])",
            "stop = low[i] - 0.1*ATR14(H1)[i]; target = entry + 2*(entry - stop)",
            "path on H1 bars from the entry bar; max hold: exit at the close of the 48th H1 bar counted from the "
            "entry bar inclusive"),
    },
}

# ------------------------------------------------------------------------------------------------ метрики
#: По гипотезе, отдельно IS и OOS, база и стресс: сделки, win rate, PF, ожидание (R и %), сумма R, MaxDD (R, по
#: кривой суммы R в порядке входа), среднее удержание (ч), экспозиция % (сумма часов в позиции / (часы периода ×
#: число монет с данными)); по монетам; по годам; 95 % ДИ ожидания R — стационарный блочный бутстреп с кластерами
#: «день входа» (strategy_lab/validation.validate_trades, 2000 повторов, seed 7); DSR (validation) при N = все
#: испытания реестра ПОСЛЕ записи пакета (Registry.total_trials()['total_trials_lower_bound']).
METRICS = ("trades", "win_rate", "profit_factor", "expectancy_r", "expectancy_pct", "sum_r", "max_dd_r",
           "avg_hold_h", "exposure_pct", "per_coin", "per_year", "ci95_expectancy_r", "dsr_all_trials")

#: Плацебо (контроль беты/дрейфа): для каждой реальной сделки — случайный вход (open часового бара) той же монеты
#: в том же периоде среди часовых баров, где выполнен РЕЖИМ гипотезы (H1: D1 и H4 условия режима; H2: D1 > EMA100;
#: H3: D1 > EMA50), удержание — РОВНО длительность этой реальной сделки (выход по времени, без стопа/цели), те же
#: издержки. 500 повторов, seed 20261209. Статистика — среднее чистое % на сделку (R у плацебо не определён).
#: Перцентиль = доля повторов с ожиданием СТРОГО меньше реального × 100.
#: Buy-and-hold в режиме (описательно): средняя часовая доходность в часы режима × среднее удержание реальных
#: сделок (дрейф на «сделку») и суммарная сложная доходность в часы режима, по монетам, без издержек.
PLACEBO = {"reps": 500, "seed": 20261209, "statistic": "mean net % per trade", "same": ("coin", "period",
           "regime condition", "holding time of each real trade", "costs")}

#: Описательные разбивки (не для решения): по монетам, по годам, по рыночному режиму BTC при входе
#: (BTC D1 close > EMA200(D1) — «bull», иначе «not bull»), по причине выхода.
DESCRIPTIVE = ("per coin", "per year", "BTC D1 close > EMA200 at entry", "exit reason")

# ------------------------------------------------------------------------------------------------ решение
#: Для каждой гипотезы отдельно; IS никогда не отменяет OOS.
DECISION = (
    "candidate for forward virtual trading (Shadow) only if: OOS expectancy > 0 at base costs AND OOS expectancy "
    "> 0 at stress costs AND OOS real expectancy (mean net % per trade, base costs) beats >= 95 % of placebo runs "
    "AND OOS expectancy (R, base) positive in >= 3 of 5 coins AND >= 40 OOS trades (base); else 'rejected', or "
    "'inconclusive' if < 40 OOS trades. IS results never override OOS. Expectancy for the first two conditions "
    "is in R (sign is the same in %).")
MIN_OOS_TRADES = 40
MIN_COINS_POSITIVE = 3
PLACEBO_PCTL = 95.0


def definition() -> dict:
    return {k: v for k, v in globals().items() if k.isupper()}


def definition_sha() -> str:
    """Хеш определения (JSON с сортировкой ключей) — фиксируется при предрегистрации."""
    s = json.dumps(definition(), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()
