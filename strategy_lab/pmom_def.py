"""Портфельный моментум с естественной ребалансировкой — ПРЕДРЕГИСТРАЦИЯ пакета (2026-12-09).

Этот файл — только определения (данные, правила, сетки, издержки, критерии решения). Он фиксируется в git ДО
загрузки новых данных и ДО любого расчёта доходностей стратегий; после коммита не меняется (хеш определения
`definition_sha()` записывается в docs/RESEARCH_PORTFOLIO.md и в реестр). Механизм расчёта —
`strategy_lab/portfolio.py` (движок портфеля), реализация правил и загрузчики — `strategy_lab/pmom.py`,
запуск — `scripts/research_portfolio.py`.

Отличие от прошлых проверок `tsmom`/`xsmom` 1d (реестр MT5, статус insufficient_is): там правило открывало
ОТДЕЛЬНУЮ сделку в начале месяца с фиксированными стопом и целью (ATR, R:R) и закрывало её по стопу/цели.
Здесь — портфель: веса пересчитываются в дату ребалансировки только по данным до этой даты, исполняются со
сдвигом на следующую сессию, между ребалансировками веса дрейфуют вместе с ценами, выход — естественный (смена
знака, выпадение из верхней группы рейтинга), без стопов и целей. Функции `families.py` не меняются и не
используются: идея та же (Moskowitz–Ooi–Pedersen 2012; Asness–Moskowitz–Pedersen 2013), механизм новый.
"""
from __future__ import annotations

import hashlib
import json

TITLE = "Portfolio momentum with rebalancing (A/B/D) 2026-12-09"
NOTE_TAG = "pmom"
TF = "1d"

# ------------------------------------------------------------------------------------------------ данные
#: MT5 (MetaQuotes-Demo): ~/cp-private/mt5/history.db, только чтение (`mode=ro`), бары D1 (bid), спред бара,
#: спецификации (пункт, размер контракта, свопы). Те же 14 инструментов, что во вселенной отдела.
MT5_FX = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURJPY", "GBPJPY", "EURGBP")
MT5_METALS = ("XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD")
#: ETF США: кэш пакета xinst2 (~/cp-private/mt5/research/ext-data/xinst2-20261209-141224, график Yahoo, цены с
#: поправкой на дивиденды и сплиты, вся история с момента запуска фонда; повторно не загружается).
ETF_ALL = ("SPY", "QQQ", "DIA", "IWM", "EFA", "EEM", "EWJ", "FXI", "EWZ", "GLD", "SLV", "TLT", "IEF", "LQD", "HYG",
           "XLE", "XLF", "XLK", "XLV", "XLI", "XLU", "XLP", "XLY", "XLB", "VNQ")
ETF_CACHE = "xinst2-20261209-141224"
#: криптовалюты: НОВАЯ загрузка с публичного зеркала Binance (data-api.binance.vision — источник `binance` в
#: market_data/source_policy.py: collect/store/research, только spot, атрибуция «Market data: Binance Vision
#: (CC BY-NC-SA 4.0)»). Список пар — снимок exchangeInfo в момент загрузки: ВСЕ пары к USDT со статусом
#: TRADING и BREAK (BREAK = снятые с торгов, история которых ещё отдаётся) — чтобы вселенная в прошлом
#: строилась по данным того времени, а не по сегодняшнему списку «выживших». Ошибка выжившего остаётся для пар,
#: которых нет даже в BREAK (их число неизвестно) — это ограничение указывается в отчёте.
CRYPTO_QUOTE = "USDT"
#: исключаются по устройству актива (не по результатам): стейблкоины и фиат, активы с привязкой к другому активу
#: (золото, обёрнутые/стейкнутые BTC/ETH/SOL), токены с плечом
CRYPTO_EXCLUDE_BASES = (
    "AEUR", "AUD", "BFUSD", "BKRW", "BUSD", "DAI", "EUR", "EURI", "FDUSD", "FRAX", "GBP", "KGST", "PAX", "RLUSD",
    "RWUSD", "SUSD", "TUSD", "USD1", "USDC", "USDE", "USDP", "USDS", "USDSB", "USDSOLD", "UST", "USTC", "XUSD",
    "PAXG", "XAUT", "WBTC", "WBETH", "BETH", "BNSOL",
    "BULL", "BEAR", "ETHBULL", "ETHBEAR", "EOSBULL", "EOSBEAR", "XRPBULL", "XRPBEAR", "BNBBULL", "BNBBEAR")
#: токенизированные акции и ETF (суффикс B: AAPLB, SPYB, …) — не криптоактивы; в снимке exchangeInfo они
#: отличаются урезанным набором торговых групп. Правило: пара TRADING с числом групп разрешений ≤ 207
#: (у криптоактивов 210–224) исключается; список фиксируется в manifest.json загрузки.
CRYPTO_TOKENIZED_MAX_GROUPS = 207
#: ряд пары делится на сегменты: разрыв > 7 календарных дней между соседними барами — новый сегмент (новый
#: актив). Так повторное использование тикера (старая/новая монета) не склеивается в одну «доходность».
SEGMENT_GAP_DAYS = 7
#: отбор пары в дату решения t (только данные ≤ t): последний бар не старше 2 дней; медиана дневного оборота
#: (quote volume, USDT) за 30 последних баров ≥ 10 млн; годовая волатильность лог-доходностей за 60 баров ≥ 10 %
#: (отсекает пропущенные списком привязанные активы); история сегмента покрывает окно правила
CRYPTO_ELIG = {"fresh_days": 2, "liq_bars": 30, "min_median_quote_volume": 10_000_000.0, "vol_bars": 60,
               "min_ann_vol": 0.10}

# ------------------------------------------------------------------------------------------------ исполнение
#: Решение — по закрытию последней даты периода (неделя ISO / календарный месяц) по данным ≤ этой даты.
#: Исполнение — по закрытию ПЕРВОГО собственного бара каждого актива строго после даты решения (следующая сессия
#: этого актива). Между ребалансировками веса дрейфуют с ценами (покупка и удержание), деньги вне позиций — 0 %.
#: Позиция в активе без новых баров > 7 дней закрывается по последнему закрытию с издержками ×3 (снятие с торгов).
EXECUTION = {"decision": "close of the last panel date of the period", "lag": "next own bar of each asset",
             "drift": True, "cash_rate": 0.0, "stale_days": 7, "stale_cost_mult": 3.0}

#: Издержки на сторону (доля оборота) и финансирование. База; «стресс» — отдельный сценарий.
COSTS = {
    "mt5": {"spread": "0.5 × max(спред бара, медиана ненулевых спредов ряда) × point / close",
            "slip_frac_of_median_spread": 0.25, "commission_usd_per_lot_round_trip": 0.0,
            "swaps": "текущие swap_long/swap_short спецификации (пункты), ночи по дням сервера пн–пт, "
                     "тройная ночь — swap_rollover3days; доля от номинала = пункты × point / close",
            "stress": {"spread_mult": 1.5, "slip_frac_of_median_spread": 0.5, "commission_usd_per_lot_round_trip": 7.0,
                       "negative_swap_mult": 2.0, "positive_swap_mult": 0.0}},
    "etf": {"one_way": 0.0006, "short_borrow_annual": 0.01, "stress_mult": 2.0},
    "crypto": {"one_way": 0.0030, "short_borrow_annual": None, "stress_mult": 2.0},
    #: проценты по займу, если длинные позиции в активах за деньги (ETF, крипто) превышают капитал
    "margin_loan_annual": 0.06, "margin_stress_mult": 2.0,
}

# ------------------------------------------------------------------------------------------------ правила
#: A. Мультиактивный time-series momentum. Группы (равный риск-бюджет групп, внутри — поровну):
A_GROUPS = {
    "fx": MT5_FX, "metals": MT5_METALS,
    "equity": ("SPY", "QQQ", "IWM", "EFA", "EEM", "EWJ", "FXI", "EWZ", "VNQ"),
    "bonds": ("TLT", "IEF", "LQD", "HYG"),
    "crypto": "PIT top-10 by liquidity",
}
#: не включены в A: DIA (дублирует SPY), 9 отраслевых SPDR (дублируют риск акций США), GLD и SLV (дублируют
#: XAUUSD/XAGUSD из MT5). Крипто в A — только лонг или вне рынка (исполнимая площадка Alpaca — только лонг).
A_RULE = {
    "state": "s = среднее sign(P(t)/P(t-h) - 1) по горизонтам h (календарные дни, цена — последнее закрытие ≤ даты)",
    "crypto": "s = max(s, 0)",
    "vol": "σ = std 63 последних собственных лог-доходностей × sqrt(число собственных баров за 365 дней), "
           "не ниже 0.02",
    "weight": "w = s × (0.40 / σ) / (K × N_g); K — число групп с ≥ 1 допущенным активом, N_g — в группе",
    "caps": {"asset_abs": 0.5, "gross": 3.0},
    "eligibility": "цена на дату ≤ t - max(h); ≥ 64 собственных бара; последний бар не старше 5 дней "
                   "(крипто — правила CRYPTO_ELIG и верхние 10 по медиане оборота)",
}
A_SIGMA_TARGET, A_VOL_BARS, A_VOL_FLOOR = 0.40, 63, 0.02
A_CRYPTO_TOP = 10
A_GRID = [{"horizons": (365,), "rebalance": "M"}, {"horizons": (365,), "rebalance": "W"},
          {"horizons": (30, 91, 182, 365), "rebalance": "M"}, {"horizons": (30, 91, 182, 365), "rebalance": "W"}]

#: B. Кросс-секционный моментум ETF США, ТОЛЬКО ЛОНГ + деньги (основной вариант — приоритет Alpaca):
#: score = P(t-30)/P(t-L) - 1 (пропуск последнего месяца); верхние k с score > 0, по 1/k; остальное — деньги.
B_UNIVERSE = ETF_ALL
B_RULE = {"score": "P(t-30d)/P(t-L) - 1", "select": "top k with score > 0", "weight": "1/k each, rest cash",
          "eligibility": "есть цена на дату ≤ t - L; последний бар не старше 5 дней"}
B_GRID = [{"lookback_days": 182, "k": 3}, {"lookback_days": 182, "k": 5},
          {"lookback_days": 365, "k": 3}, {"lookback_days": 365, "k": 5}]
#: B-LS (только исследование): лонг верхних 5 (+1/5), шорт нижних 5 (−1/5), без фильтра знака; ≥ 10 допущенных
BLS_GRID = [{"lookback_days": 182, "k": 5}, {"lookback_days": 365, "k": 5}]

#: D. Крипто-моментум с вселенной на момент решения: верхние 20 по медиане оборота среди допущенных (CRYPTO_ELIG);
#: score = P(t)/P(t-L) - 1; верхние 5 с score > 0, по 1/5; остальное — деньги (только лонг: площадка Alpaca).
D_UNIVERSE_TOP, D_K = 20, 5
D_GRID = [{"lookback_days": 28, "rebalance": "W"}, {"lookback_days": 28, "rebalance": "M"},
          {"lookback_days": 91, "rebalance": "W"}, {"lookback_days": 91, "rebalance": "M"}]

FAMILIES = {"A": A_GRID, "B": B_GRID, "BLS": BLS_GRID, "D": D_GRID}
N_TRIALS = sum(len(g) for g in FAMILIES.values())          # 14 испытаний в реестр
#: B и BLS — ежемесячно; ребалансировка A и D — из сетки
EVAL_START = {"A": "2004-01-01", "B": "2004-01-01", "BLS": "2004-01-01", "D": "2018-01-01"}

# ------------------------------------------------------------------------------------------------ проверка
DEV_SHARE = 0.70          # граница: начало месяца, в который попадает start + 0.70 × (end − start)
CONTROLS = {
    "cash": "нулевая доходность",
    "ew": "равные веса допущенного набора (A — равные по группам), только лонг, ежемесячная ребалансировка",
    "always_long": "только A: те же веса по волатильности при s = +1",
    "random": "200 повторов на вариант: A — случайные знаки (цепь Маркова с частотой смены знака и долей лонгов "
              "как у стратегии, те же модули весов); B/D — случайные k активов из допущенных с тем же числом "
              "замен и тем же числом позиций в каждую ребалансировку; BLS — то же для лонга и шорта",
}
RANDOM_REPS, RANDOM_SEED = 200, 20261209
BOOT = {"method": "stationary block bootstrap (Politis–Romano) of monthly net returns", "mean_block_months": 3,
        "reps": 2000, "seed": 7, "level": 0.95}
SELECTION = "в каждом семействе (A, B, BLS, D) — вариант с наибольшим чистым Sharpe (месячные доходности) на 70 %"
CRITERIA = (
    "Решение по ВЫБРАННОМУ варианту семейства. (1) первые 70 %: чистый Sharpe > 0 и нижняя граница 95 % ДИ Sharpe "
    "(блочный бутстреп месячных доходностей) > 0; (2) первые 70 %: чистый Sharpe выше 95-го перцентиля случайного "
    "контроля с тем же оборотом; (3) только лонг (B, D): чистый Sharpe выше, чем у равновесного контроля на тех же "
    "70 %; (4) вся история при издержках «стресс»: чистый Sharpe > 0; (5) последние 30 % (открываются ОДИН раз и "
    "только для выбранного варианта): чистый Sharpe > 0 и чистая годовая доходность > 0. "
    "Кандидат для проспективного Shadow (наблюдение на бумаге, без допуска и ордеров) — выполнены 1–5. "
    "Отклонено — чистый Sharpe на 70 % ≤ 0 или на последних 30 % ≤ 0. Иначе — не доказано. DSR (месячные чистые "
    "доходности, N = все испытания реестра после записи пакета; дисперсия SR — по 14 вариантам пакета на 70 %) и "
    "DSR при N = 14 сообщаются; кандидат с DSR < 0.95 помечается «не доказан против всего числа испытаний "
    "лаборатории». BLS — только исследование (шорт ETF не приоритет), кандидатом для Shadow не объявляется.")


def definition() -> dict:
    return {"title": TITLE, "tf": TF, "mt5_fx": MT5_FX, "mt5_metals": MT5_METALS, "etf_all": ETF_ALL,
            "etf_cache": ETF_CACHE, "crypto_quote": CRYPTO_QUOTE, "crypto_exclude": CRYPTO_EXCLUDE_BASES,
            "crypto_tokenized_max_groups": CRYPTO_TOKENIZED_MAX_GROUPS, "segment_gap_days": SEGMENT_GAP_DAYS,
            "crypto_elig": CRYPTO_ELIG, "execution": EXECUTION, "costs": COSTS, "a_groups": A_GROUPS,
            "a_rule": A_RULE, "a_consts": [A_SIGMA_TARGET, A_VOL_BARS, A_VOL_FLOOR, A_CRYPTO_TOP],
            "b_rule": B_RULE, "d_consts": [D_UNIVERSE_TOP, D_K], "families": FAMILIES, "eval_start": EVAL_START,
            "dev_share": DEV_SHARE, "controls": CONTROLS, "random": [RANDOM_REPS, RANDOM_SEED], "boot": BOOT,
            "selection": SELECTION, "criteria": CRITERIA}


def definition_sha() -> str:
    return hashlib.sha256(json.dumps(definition(), sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()[:16]
