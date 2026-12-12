"""Официальные тарифы бирж (спот) — единый справочник Exchange Economics Engine.

Правила:
- в справочник попадают только значения с официальной страницы биржи с датой проверки; непроверенное помечается
  `verified=False` и не используется в расчётах по умолчанию;
- уровень владельца = базовый (оборот $0), пока владелец сам не подтвердил свой 30-дневный оборот и (если биржа
  этого требует) баланс; льготный уровень по предположению не присваивается;
- оборот ради снижения комиссии не создаётся: модель только читает объём, который ей передали;
- тариф ≠ разрешение: наличие тарифа биржи в справочнике не разрешает ни использовать её рыночные данные,
  ни торговать на ней.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class FeeTier:
    min_30d_volume_usd: float
    maker: float                       # доля (0.006 = 0,60 %)
    taker: float
    alt_balance_usd: float | None = None   # альтернативный критерий: баланс активов (если биржа так считает)

    def to_dict(self) -> dict:
        return {"min_30d_volume_usd": self.min_30d_volume_usd, "maker_pct": round(self.maker * 100, 4),
                "taker_pct": round(self.taker * 100, 4), "alt_balance_usd": self.alt_balance_usd}


@dataclass(frozen=True)
class FeeSchedule:
    exchange: str
    product: str
    tiers: tuple[FeeTier, ...]
    url: str
    checked_on: str                    # дата проверки официальной страницы (UTC)
    effective_from: str | None
    volume_definition: str
    balance_criteria: str
    verified: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self):
        prev = -1.0
        for t in self.tiers:
            for v in (t.maker, t.taker):
                if not (math.isfinite(v) and -0.01 < v < 0.05):
                    raise ValueError(f"{self.exchange}: неправдоподобная ставка {v}")
            if t.min_30d_volume_usd <= prev:
                raise ValueError(f"{self.exchange}: уровни должны идти по возрастанию оборота")
            prev = t.min_30d_volume_usd
        if not self.tiers or self.tiers[0].min_30d_volume_usd != 0:
            raise ValueError(f"{self.exchange}: нет базового уровня $0")

    @property
    def base(self) -> FeeTier:
        return self.tiers[0]

    def tier_for(self, volume_30d_usd: float | None = None, balance_usd: float | None = None, *,
                 confirmed_by_owner: bool = False) -> FeeTier:
        """Уровень по объёму. Без подтверждения владельца — всегда базовый (не присваиваем льготу)."""
        if not confirmed_by_owner or volume_30d_usd is None:
            return self.base
        if not math.isfinite(volume_30d_usd) or volume_30d_usd < 0:
            raise ValueError("оборот должен быть конечным неотрицательным числом")
        best = self.base
        for t in self.tiers:            # по обороту ИЛИ по балансу (где биржа это допускает) — берётся высший
            by_vol = volume_30d_usd >= t.min_30d_volume_usd
            by_bal = t.alt_balance_usd is not None and balance_usd is not None and balance_usd >= t.alt_balance_usd
            if by_vol or by_bal:
                best = t
        return best

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tiers"] = [t.to_dict() for t in self.tiers]
        d["notes"] = list(self.notes)
        return d


def _t(vol, maker_pct, taker_pct, bal=None) -> FeeTier:
    return FeeTier(float(vol), maker_pct / 100.0, taker_pct / 100.0, bal)


GEMINI = FeeSchedule(
    exchange="gemini", product="ActiveTrader spot",
    tiers=(_t(0, 0.60, 1.20, 0), _t(10_000, 0.40, 0.80, 1_000_000), _t(25_000, 0.25, 0.50, 5_000_000),
           _t(75_000, 0.125, 0.25, 15_000_000), _t(250_000, 0.075, 0.15, 25_000_000), _t(500_000, 0.06, 0.125),
           _t(1_000_000, 0.05, 0.10), _t(5_000_000, 0.04, 0.085), _t(10_000_000, 0.025, 0.065),
           _t(20_000_000, 0.01, 0.05), _t(50_000_000, 0.0, 0.035), _t(100_000_000, 0.0, 0.025),
           _t(250_000_000, 0.0, 0.02)),
    url="https://www.gemini.com/fees/activetrader-fee-schedule", checked_on="2026-12-08",
    effective_from="2026-09-01 (дата под заголовком страницы)",
    volume_definition="суммарный оборот за скользящие 30 дней по всем книгам (спот и деривативы), без "
                      "стейблкоин-пар; не-USD сделки по цене последнего исполнения; пересчёт ежедневно ~02:00 UTC",
    balance_criteria="баланс активов в USD — альтернатива обороту (берётся более высокий уровень); для уровней "
                     "от $500K баланс не применяется",
    verified=True,
    notes=("Уровни $0–$1M совпадают с данными владельца; дополнительно уровень $500K и шесть уровней выше $1M.",
           "Стейблкоин-пары: RLUSD/USD, USDC/GUSD, GUSD/USD — 0%/0%; прочие — 0% maker / 0,01% taker.",
           "Ребейтов maker на споте нет. Изменения публикуются минимум за 3 календарных дня.",
           "Плата за рыночные данные отдельно не взимается."))

KRAKEN = FeeSchedule(
    exchange="kraken", product="Kraken Pro spot",
    tiers=(_t(0, 0.40, 0.80), _t(2_500, 0.30, 0.60), _t(10_000, 0.22, 0.38), _t(25_000, 0.20, 0.35),
           _t(50_000, 0.15, 0.30), _t(100_000, 0.12, 0.25), _t(250_000, 0.10, 0.22), _t(500_000, 0.08, 0.20),
           _t(1_000_000, 0.06, 0.18), _t(2_500_000, 0.04, 0.15), _t(5_000_000, 0.02, 0.12),
           _t(10_000_000, 0.0, 0.10), _t(50_000_000, 0.0, 0.09), _t(100_000_000, 0.0, 0.08),
           _t(250_000_000, 0.0, 0.07), _t(400_000_000, 0.0, 0.06), _t(500_000_000, 0.0, 0.05)),
    url="https://www.kraken.com/features/fee-schedule", checked_on="2026-12-08", effective_from=None,
    volume_definition="30-дневный спот-оборот; стейблкоин/FX-пары и покупки в приложении не учитываются",
    balance_criteria="альтернатива: оборот фьючерсов или активы на платформе (пороги по уровням); "
                     "в модели не используется",
    verified=True,
    notes=("Стейблкоин/FX-пары — отдельная симметричная шкала (0,20%/0,20% на входе).",
           "Страница не уточняет, какие пары и уровни доступны клиентам из США.",
           "Условия Kraken (§9) ограничивают автоматизацию — использование данных и торговля не разрешены."))

BINANCE_US = FeeSchedule(
    exchange="binance_us", product="Binance.US spot (все пары, кроме BNB/USD)",
    tiers=(_t(0, 0.0, 0.02), _t(500_000_000, 0.0, 0.01)),
    url="https://www.binance.us/fees", checked_on="2026-12-08", effective_from=None,
    volume_definition="30-дневный оборот, обновление ежедневно в 20:00 ET",
    balance_criteria="не указан",
    verified=True,
    notes=("Текст страницы: 0,02% taker (BNB/USD — 0,01%); таблица показывает 0,019%/0,0095% — это, по-видимому, "
           "та же ставка со скидкой 5% за оплату в BNB (скидка в модели не учитывается).",
           "Maker 0% на всех парах. Это сравнение тарифов, не разрешение использовать данные или торговать."))

BITSTAMP = FeeSchedule(
    exchange="bitstamp", product="Bitstamp spot",
    tiers=(_t(0, 0.30, 0.40), _t(10_000, 0.20, 0.30), _t(100_000, 0.10, 0.20), _t(500_000, 0.08, 0.18),
           _t(1_500_000, 0.06, 0.16), _t(5_000_000, 0.03, 0.12), _t(20_000_000, 0.02, 0.10),
           _t(50_000_000, 0.01, 0.08), _t(100_000_000, 0.0, 0.06), _t(250_000_000, 0.0, 0.05),
           _t(1_000_000_000, 0.0, 0.03)),
    url="https://www.bitstamp.net/fee-schedule/", checked_on="2026-12-08", effective_from="2026-12-01",
    volume_definition="30-дневный оборот по всем парам в USD по курсу на момент сделки; FX/стейблкоины — 20%, "
                      "RLUSD — 10%, USDT — 5% объёма; пороги «больше $X»",
    balance_criteria="нет",
    verified=True,
    notes=("Стейблкоин-пары дешевле (1/5, RLUSD 1/10, USDT 1/20 от стандартной ставки).",
           "Клиентов из США обслуживает Bitstamp USA, Inc."))

ALPACA_CRYPTO = FeeSchedule(
    exchange="alpaca_crypto", product="Alpaca Crypto spot (пары к USD)",
    tiers=(_t(0, 0.15, 0.25),),
    url="https://docs.alpaca.markets/us/docs/crypto-trading", checked_on="2026-12-11", effective_from=None,
    volume_definition="30-дневный оборот по крипто на счёте Alpaca",
    balance_criteria="нет",
    verified=True,
    notes=("Проверен только базовый уровень (оборот $0–100K): 0,15% maker / 0,25% taker. Уровни выше $100K не "
           "проверены — не используются.",
           "Демосчёт Alpaca (paper) исполняет заявки по живой котировке, без влияния на рынок; размер заявки не "
           "сверяется с ликвидностью — результат демо не равен результату реального счёта.",
           "Тариф ≠ разрешение: торговля только на демосчёте владельца (paper-api.alpaca.markets)."))

#: Не проверено по официальной странице (страница недоступна для чтения) — в расчётах не участвует.
NOT_VERIFIED = {
    "coinbase": "Coinbase Advanced: все страницы coinbase.com вернули HTTP 403 при проверке 2026-12-08",
    "crypto_com": "Crypto.com Exchange: страница тарифов не отображает содержимое без JavaScript (2026-12-08)",
    "okx_us": "OKX US: не проверялась",
}

SCHEDULES: dict[str, FeeSchedule] = {s.exchange: s for s in (GEMINI, KRAKEN, BINANCE_US, BITSTAMP, ALPACA_CRYPTO)}


def register(schedule: FeeSchedule) -> None:
    SCHEDULES[schedule.exchange] = schedule


def schedule(exchange: str, *, allow_unverified: bool = False) -> FeeSchedule:
    s = SCHEDULES.get(exchange)
    if s is None:
        raise KeyError(NOT_VERIFIED.get(exchange, f"тариф {exchange} не внесён в справочник"))
    if not s.verified and not allow_unverified:
        raise ValueError(f"тариф {exchange} не проверен по официальной странице — расчёт не выполняется")
    return s
