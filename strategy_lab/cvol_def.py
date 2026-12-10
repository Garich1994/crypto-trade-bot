"""Портфель BTC/ETH (только спот, без плеча) с управлением волатильностью — ПРЕДРЕГИСТРАЦИЯ пакета cvol (2026-12-09).

Этот файл — только определения (данные, варианты, исполнение, издержки, статистика, правило решения). Он
фиксируется в git ДО любого расчёта доходностей вариантов и после коммита не меняется; хеш `definition_sha()`
записывается в docs/RESEARCH_CRYPTO_STRUCTURE.md и в реестр. Механизм: движок портфеля `strategy_lab/portfolio.py`
(тот же, что в пакете pmom), реализация — `strategy_lab/cvol.py`, запуск — `scripts/research_crypto_vol.py`.

Экономика. Волатильность криптоактивов сильно кластеризуется и предсказуема на горизонте дней–недель, а средняя
доходность с ней почти не растёт; поэтому снижение доли рискового актива в периоды высокой ожидаемой волатильности
может улучшить отношение доходности к риску и сократить просадки (Moreira, Muir 2017 «Volatility-Managed
Portfolios»; Harvey et al. 2018 «The Impact of Volatility Targeting»; для криптовалют — Liu, Tsyvinski 2021 о
факторах риска и волатильности). Плечо не используется: доля ограничена 100 %, остаток — деньги.

Это НЕ проверка на независимой выборке: вся история BTCUSDT/ETHUSDT 2017–2026 уже использовалась другими правилами
реестра (xinst2, mrpairs, pmom) и общеизвестна. Отложенного отрезка нет; результат — описание на увиденной истории.
"""
from __future__ import annotations

import hashlib
import json

TITLE = "Volatility-managed BTC/ETH spot portfolio (cvol) 2026-12-09"
NOTE_TAG = "cvol"
TF = "1d"

# ------------------------------------------------------------------------------------------------ данные
#: Повторно используется кэш пакета pmom (новая загрузка не нужна): публичное зеркало Binance
#: data-api.binance.vision, источник `binance` в market_data/source_policy.py (collect/store/research, только spot).
#: Файлы BTCUSDT-p*.json и ETHUSDT-p*.json, хеши SHA-256 сверяются с manifest.json кэша. Только закрытые свечи D1
#: (время закрытия < времени загрузки). Атрибуция: «Market data: Binance Vision (CC BY-NC-SA 4.0)».
DATA = {"cache": "~/cp-private/research/portfolio-20261209-165422/data", "source": "binance-vision:spot",
        "market": "crypto_spot", "symbols": ("BTCUSDT", "ETHUSDT"), "bar": "1d (UTC day, close)",
        "attribution": "Market data: Binance Vision (CC BY-NC-SA 4.0)",
        "not_used": "фьючерсы USDT-M, funding и open interest Binance (в т. ч. файлы data.binance.vision) — "
                    "запрещены Source Policy (рынок linear) и не загружаются"}
SYMBOLS = ("BTCUSDT", "ETHUSDT")
#: Окно оценки: 2018-01-01 … 2026-11-30 включительно (последний полный месяц до конца данных 2026-12-08) —
#: 107 месяцев. Бары с 2017-08-17 — только для разогрева оценки волатильности.
EVAL_START = "2018-01-01"
EVAL_END = "2026-11-30"

# ------------------------------------------------------------------------------------------------ исполнение
#: Решение — по закрытию последней даты периода (неделя ISO пн–вс или календарный месяц) по данным ≤ этой даты.
#: Исполнение — по закрытию следующего дневного бара (сдвиг на одну сессию). Между решениями веса дрейфуют с
#: ценами. Деньги вне позиций приносят 0 % (без доходности T-bill: консервативно для вариантов с меньшей долей
#: риска). Плеча, шортов и деривативов нет: сумма весов ≤ 1, каждый вес ≥ 0.
EXECUTION = {"decision": "close of the last day of the period (ISO week / calendar month)",
             "lag": "next daily bar close", "drift": True, "cash_rate": 0.0, "leverage": "none (Σw ≤ 1, w ≥ 0)",
             "stale_days": 7, "stale_cost_mult": 3.0}

#: Издержки на сторону (доля оборота), сделки только спот. База 0.30 %: комиссия тейкера 0.25 % (первый уровень
#: комиссий крипто Alpaca — исполнимая для оператора площадка) + 0.05 % спред/проскальзывание; так же, как в пакетах
#: xinst2 и pmom. Стресс — ×2 (0.60 %). Первая покупка в начале окна оплачивается всеми вариантами одинаково.
COSTS = {"one_way": 0.0030, "fee": 0.0025, "spread_slippage": 0.0005, "stress_one_way": 0.0060}

# ------------------------------------------------------------------------------------------------ варианты
#: Оценка волатильности: EWMA (RiskMetrics) дисперсии дневных лог-доходностей портфеля 50/50 (ежедневно
#: ребалансируемого — это тот же портфель, что и цель правила): σ²_t = λ·σ²_{t−1} + (1−λ)·r_t², старт — средний
#: квадрат первых 30 доходностей ряда (с 2017-08-18); годовая σ = sqrt(365·σ²_t) (крипто торгуется 365 дней).
#: Решение в дату t использует r ≤ t.
VOL_INIT_BARS = 30
ANN_DAYS = 365
#: Правило VT: доля риска s_t = min(1, σ*/σ_t); веса w_BTC = w_ETH = 0.5·s_t; остаток 1 − s_t — деньги.
VT_RULE = "s = min(1, target / sigma_ewma); w_BTC = w_ETH = 0.5 * s; cash = 1 - s"

#: Испытания (бюджет фиксирован: 8). Основной вариант VT — VT_t50_l94_W; четыре соседа — проверка устойчивости
#: (параметры не выбираются по результату, все пять сообщаются).
VARIANTS = (
    {"name": "BH_BTC", "kind": "buy_hold", "weights": {"BTCUSDT": 1.0}},
    {"name": "BH_ETH", "kind": "buy_hold", "weights": {"ETHUSDT": 1.0}},
    {"name": "EW_M", "kind": "equal_weight", "rebalance": "M"},
    {"name": "VT_t50_l94_W", "kind": "vol_target", "target": 0.50, "lam": 0.94, "rebalance": "W", "primary": True},
    {"name": "VT_t35_l94_W", "kind": "vol_target", "target": 0.35, "lam": 0.94, "rebalance": "W"},
    {"name": "VT_t65_l94_W", "kind": "vol_target", "target": 0.65, "lam": 0.94, "rebalance": "W"},
    {"name": "VT_t50_l97_W", "kind": "vol_target", "target": 0.50, "lam": 0.97, "rebalance": "W"},
    {"name": "VT_t50_l94_M", "kind": "vol_target", "target": 0.50, "lam": 0.94, "rebalance": "M"},
)
PRIMARY = "VT_t50_l94_W"
BASELINE = "EW_M"
NEIGHBOURS = ("VT_t35_l94_W", "VT_t65_l94_W", "VT_t50_l97_W", "VT_t50_l94_M")
N_TRIALS = len(VARIANTS)          # 8 испытаний в учёт реестра (record_trials), включая эталоны

#: Не проверяются: нет разрешённых Source Policy данных funding rate (см. docs/RESEARCH_CRYPTO_STRUCTURE.md, часть 1).
NOT_TESTED = {
    "FUND_FILTER": "фильтр funding: доля риска 0, если средний funding BTC/ETH за 7 дней выше порога — "
                   "не проверено: нет разрешённых данных funding",
    "FUND_VT": "funding-фильтр + VT — не проверено: нет разрешённых данных funding",
}

# ------------------------------------------------------------------------------------------------ статистика
#: Метрики по чистым (после издержек) рядам на всём окне: CAGR, годовая волатильность (дневная × √365),
#: Sharpe (месячные доходности × √12 — как в pmom; дневной — справочно), Sortino (дневной), Calmar = CAGR / |MaxDD|,
#: MaxDD (дневной путь), оборот Σ|Δw| в год, издержки в год, средняя доля риска.
#: Кризисы (сложная доходность, просадка внутри окна, средняя доля риска): 2018 = [2018-01-01, 2019-01-01),
#: 2020-03 = [2020-03-01, 2020-04-01), 2022 = [2022-01-01, 2023-01-01). Плюс доходность по календарным годам.
CRISES = {"2018": ("2018-01-01", "2019-01-01"), "2020-03": ("2020-03-01", "2020-04-01"),
          "2022": ("2022-01-01", "2023-01-01")}
#: Парный блочный бутстреп разности «VT − EW_M» (те же индексы для обоих рядов): стационарный (Politis–Romano),
#: средняя длина блока — Politis–White по ряду разностей (strategy_lab/validation.py), 2000 повторов, seed 7, 95 %.
#: Основной — по месячным чистым доходностям: ΔSharpe, Δсреднее (год), Δволатильность, ΔMaxDD (месячный путь);
#: справочно — по дневным доходностям (ΔSharpe × √365).
BOOT = {"method": "paired stationary block bootstrap", "block": "Politis–White on the difference series",
        "reps": 2000, "seed": 7, "level": 0.95, "primary_freq": "monthly", "secondary_freq": "daily"}
#: DSR (Bailey, López de Prado 2014) основного варианта: N = ВСЕ испытания реестра после записи пакета (нижняя
#: граница), справочно N = 8; длина ряда — эффективное число месяцев (validation.neff_series); разброс Sharpe —
#: max(разброс 8 вариантов, 1/(T−1)).
DSR = {"n_trials": "registry total after recording", "n_grid": N_TRIALS, "series": "monthly net"}

# ------------------------------------------------------------------------------------------------ решение
#: Вопрос: годится ли основной VT как эталон (benchmark) управляемой по риску CORE-доли крипто, вместо простого
#: равновесного EW_M. Это НЕ заявка на альфу. Критерии (база — издержки 0.30 %, если не сказано иное):
#:  C1  Sharpe(VT основной) ≥ Sharpe(EW_M) (месячные, точечно);
#:  C2  MaxDD(VT основной) лучше MaxDD(EW_M) не менее чем на 10 п.п. (дневной путь);
#:  C3  при издержках «стресс» (0.60 %): Sharpe(VT основной) ≥ Sharpe(EW_M);
#:  C4  не менее 3 из 4 соседей: Sharpe ≥ Sharpe(EW_M);
#:  C5  в каждом кризисе (2018, 2020-03, 2022) доходность VT основного ≥ доходности EW_M.
#: «benchmark-worthy для CORE-доли» — выполнены C1–C5. «Улучшение Sharpe статистически подтверждено» — только если
#: дополнительно нижняя граница парного 95 % ДИ ΔSharpe (месячные) > 0 И DSR(N = все испытания) ≥ 0.95.
#: «rejected» — C1 и C2 не выполнены оба, ИЛИ верхняя граница парного 95 % ДИ ΔSharpe < 0. Иначе — «research-only».
CRITERIA = (
    "C1 Sharpe(VT_t50_l94_W) >= Sharpe(EW_M), monthly net, base costs; "
    "C2 MaxDD(VT_t50_l94_W) better than MaxDD(EW_M) by >= 10 pp (daily path); "
    "C3 stress costs 0.60%: Sharpe(VT_t50_l94_W) >= Sharpe(EW_M); "
    "C4 >= 3 of 4 neighbours Sharpe >= Sharpe(EW_M); "
    "C5 each crisis 2018, 2020-03, 2022: return(VT_t50_l94_W) >= return(EW_M). "
    "benchmark-worthy = C1..C5; 'Sharpe improvement supported' additionally needs paired 95% CI(dSharpe) lower > 0 "
    "and DSR(N = all registry trials) >= 0.95; rejected = (not C1 and not C2) or paired CI(dSharpe) upper < 0; "
    "otherwise research-only. Seen history, not out-of-sample.")
C2_MIN_DD_IMPROVEMENT = 0.10
C4_MIN_NEIGHBOURS = 3

#: Выходные файлы: месячные чистые доходности каждого варианта `date,ret` (date — последний день месяца) в
#: ~/cp-private/research/validation-input/crypto/; отчёты и дневные ряды — в ~/cp-private/research/cvol-<время>/.
OUTPUT = {"monthly": "~/cp-private/research/validation-input/crypto/<variant>.csv (date,ret)",
          "reports": "~/cp-private/research/cvol-<UTC time>/"}


def definition() -> dict:
    return {k: v for k, v in globals().items() if k.isupper()}


def definition_sha() -> str:
    """Хеш определения (JSON с сортировкой ключей) — фиксируется при предрегистрации."""
    s = json.dumps(definition(), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]
