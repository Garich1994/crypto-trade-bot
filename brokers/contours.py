"""Четыре независимых торговых контура. Балансы, позиции, комиссии и результаты не смешиваются.

- internal_paper — внутренний симулятор, основной контур (только допущенные владельцем стратегии): `private_paper` book main;
- experimental   — внутренний симулятор для новых стратегий: `private_paper` book experimental;
- mt5_demo       — внешняя демонстрационная площадка: демо-счёт владельца на сервере MetaQuotes-Demo;
- alpaca_paper   — внешняя симуляция акций и ETF США: Alpaca Paper (paper-api.alpaca.markets).

Внешние контуры — учебные: деньги не настоящие, но исполнение происходит у внешней стороны, поэтому каждое действие
проходит защитные проверки (`brokers.guards`) и требует явного включения владельцем.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Contour:
    contour_id: str
    title: str
    kind: str                   # internal | external_demo
    venue: str                  # где исполняется
    asset_classes: tuple[str, ...]
    ledger: str                 # где хранится учёт (отдельно для каждого контура)
    enable_env: str | None      # переменная, которой владелец включает внешнее исполнение; None — внутренний
    real_money: bool = False    # всегда False: реальных денег нет ни в одном контуре

    def to_dict(self) -> dict:
        return asdict(self)


CONTOURS: dict[str, Contour] = {c.contour_id: c for c in (
    Contour("internal_paper", "Внутренний симулятор (основной)", "internal", "private_paper",
            ("crypto",), "data/private_paper.db#main", None),
    Contour("experimental", "Экспериментальный симулятор", "internal", "private_paper",
            ("crypto",), "data/private_paper.db#experimental", None),
    Contour("mt5_demo", "MT5 Demo (MetaQuotes-Demo)", "external_demo", "mt5:MetaQuotes-Demo",
            # проверено 2026-12-08: форекс и металлы — поток в реальном времени; индексы — только котировки
            # (торговля выключена сервером); акции и фонды Nasdaq — поток задержан ≈15 мин (не для исполнения);
            # нефть, газ, криптовалюты — только через биржевые фонды (USO, UNG, IBIT…), CFD на сервере нет
            ("forex", "precious_metals", "indices", "equities", "etf"), "data/brokers/mt5_demo.db",
            "MT5_DEMO_EXECUTION"),
    Contour("alpaca_paper", "Alpaca Paper (акции и ETF США)", "external_demo", "alpaca:paper",
            ("equities", "etf"), "data/brokers/alpaca_paper.db", "ALPACA_PAPER_EXECUTION"),
)}


def contour(cid: str) -> Contour:
    if cid not in CONTOURS:
        raise KeyError(f"неизвестный контур {cid!r}; есть: {', '.join(CONTOURS)}")
    return CONTOURS[cid]


def assert_same_contour(a: str, b: str) -> None:
    """Учёт разных контуров не складывается: сравнение — только явным отчётом сверки."""
    if a != b:
        raise ValueError(f"контуры {a} и {b} ведут отдельный учёт — суммировать нельзя")
