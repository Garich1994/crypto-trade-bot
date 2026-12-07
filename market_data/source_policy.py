"""Source Policy — явное разрешение или запрет каждого источника рыночных данных и каждого вида использования.

Виды использования (разрешаются по отдельности):
- collect   — запрашивать данные у источника (REST и WebSocket, включая историю и резервный источник);
- store     — сохранять данные в хранилище истории;
- research  — использовать данные в Strategy Laboratory;
- display   — показывать данные и производную аналитику пользователям (сканер, графики, бот);
- reference — использовать как эталонную котировку для виртуального исполнения и Safety Engine;
- diagnostic — разовая проверка доступности и формата ответа оператором (без хранения, показа и исследований);
  запросы транспорта по умолчанию идут с целью collect, диагностика включается явно (`with purpose("diagnostic")`).

Правила:
1. Источник или вид использования, который не разрешён явно, ЗАПРЕЩЁН (в т. ч. неизвестный источник и
   статус «unconfirmed» — допустимость не подтверждена).
2. Допустимость оценивается по юрисдикции оператора и пользователей, а НЕ по стране сервера: сервер в Германии
   не используется, чтобы обойти ограничения, действующие для оператора (США).
3. Ответ биржи «недоступно из региона» (451/403 geo) — окончательный для источника: другие хосты и зеркала
   не перебираются, прокси/VPN не используются.
4. Переменная окружения `MDE_POLICY_DENY` может только СУЖАТЬ политику (например `bybit:*,coinbase:display`);
   расширить разрешения можно только изменением этого файла с обоснованием (через ревью кода).
5. Основание каждого решения, ссылки на условия и дата проверки — в `POLICIES` и `docs/DATA_SOURCES.md`.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
from dataclasses import dataclass, field

from market_data.errors import MarketDataError

PURPOSES = ("collect", "store", "research", "display", "reference", "diagnostic")
_PURPOSE: contextvars.ContextVar[str] = contextvars.ContextVar("mde_purpose", default="collect")


def current_purpose() -> str:
    return _PURPOSE.get()


@contextlib.contextmanager
def purpose(name: str):
    """Цель запросов транспорта в этом контексте (collect по умолчанию; diagnostic — разовые проверки)."""
    if name not in ("collect", "diagnostic"):
        raise ValueError("транспорт выполняет только сбор (collect) или диагностику (diagnostic)")
    tok = _PURPOSE.set(name)
    try:
        yield
    finally:
        _PURPOSE.reset(tok)
STATUSES = ("approved", "disabled", "unconfirmed")


class PolicyDenied(MarketDataError):
    code = "SOURCE_POLICY"
    retryable = False


@dataclass(frozen=True)
class SourcePolicy:
    source: str
    status: str                                   # approved | disabled | unconfirmed
    permissions: frozenset = frozenset()          # подмножество PURPOSES
    markets: frozenset = frozenset()              # разрешённые рынки: spot / linear
    hosts: tuple = ()                             # разрешённые хосты REST/WS (остальные — запрещены)
    basis: str = ""                               # основание решения (кратко)
    terms: tuple = ()                             # ссылки на условия
    reviewed: str = ""                            # дата проверки условий (UTC)
    decided_by: str = ""                          # кем принято решение
    notes: tuple = field(default_factory=tuple)   # ограничения и оговорки

    def to_dict(self) -> dict:
        return {"source": self.source, "status": self.status, "permissions": sorted(self.permissions),
                "markets": sorted(self.markets), "hosts": list(self.hosts), "basis": self.basis,
                "terms": list(self.terms), "reviewed": self.reviewed, "decided_by": self.decided_by,
                "notes": list(self.notes)}


#: Политика по умолчанию. Значения заполнены по результатам проверки условий (см. docs/DATA_SOURCES.md §0).
POLICIES: dict[str, SourcePolicy] = {}


def register(p: SourcePolicy) -> None:
    if p.status not in STATUSES:
        raise ValueError(f"неизвестный статус {p.status}")
    if not set(p.permissions) <= set(PURPOSES):
        raise ValueError(f"неизвестные виды использования {set(p.permissions) - set(PURPOSES)}")
    if p.status != "approved" and set(p.permissions) - {"diagnostic"}:
        raise ValueError(f"{p.source}: при статусе {p.status} допустима только diagnostic")
    POLICIES[p.source] = p


@contextlib.contextmanager
def override(*policies: SourcePolicy, replace: bool = False):
    """ТОЛЬКО для тестов: временно заменить политику источников (восстанавливается на выходе)."""
    saved = dict(POLICIES)
    try:
        if replace:
            POLICIES.clear()
        for p in policies:
            register(p)
        yield
    finally:
        POLICIES.clear()
        POLICIES.update(saved)


_REVIEWED = "2026-12-07"
_OPERATOR = ("оператор CryptoPilot находится в США (с машины оператора api.binance.com/fapi.binance.com "
             "отвечают 451); сервер в Германии не используется для обхода ограничений оператора")

register(SourcePolicy(
    source="binance", status="approved",
    permissions=frozenset({"collect", "store", "research", "diagnostic"}),
    markets=frozenset({"spot"}),
    hosts=("https://data-api.binance.vision", "https://data.binance.vision"),
    basis=("Только публичное зеркало рыночных данных data-api.binance.vision («serve only public market data», "
           "без аутентификации, географических условий на странице нет) и Binance Vision Dataset Terms "
           "(CC BY-NC-SA 4.0): некоммерческое внутреннее исследование оператора с указанием источника. "
           "Показ пользователям (display) и эталон исполнения (reference) НЕ подтверждены: Terms of Use "
           "Binance (cl. 2.1(f)) исключают жителей стран из List of Prohibited Countries (по копиям — "
           "включая США), Vision Terms 3.4/4.2/4.4 требуют отдельной лицензии для коммерческого использования, "
           "распространения сигналов и «commercial trading bot platforms». Решение — за владельцем."),
    terms=("https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only",
           "https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf",
           "https://www.binance.com/en/terms",
           "https://www.binance.com/en/legal/list-of-prohibited-countries"),
    reviewed=_REVIEWED, decided_by="Phase 04.1: правило «запрет при неподтверждённой допустимости»",
    notes=(_OPERATOR,
           "api.binance.com и fapi.binance.com (USDT-M) не используются: недоступны оператору из США",
           "атрибуция: «Market data: Binance Vision (CC BY-NC-SA 4.0)»",
           "страницы binance.com/en/terms и списка запрещённых стран из США не открываются (WAF) — "
           "список стран сверен по сторонним копиям, требуется подтверждение владельцем"),
))
register(SourcePolicy(
    source="bybit", status="disabled", permissions=frozenset(),
    basis=("Bybit не обслуживает пользователей из США (Service Restricted Countries, ToS §11.3); "
           "официальная документация API: IP из США получают 403. API Terms запрещают коммерческое "
           "использование и перепродажу Service Data. Адаптер сохранён, активное использование отключено."),
    terms=("https://www.bybit.com/en/terms-service",
           "https://bybit.com/en/help-center/article/Service-Restricted-Countries",
           "https://bybit-exchange.github.io/docs/v5/guide"),
    reviewed=_REVIEWED, decided_by="Phase 04.1",
    notes=(_OPERATOR, "ранее (Phase 03) живые проверки Bybit выполнялись с сервера в Германии — больше не "
                      "выполняются, включая диагностику"),
))
register(SourcePolicy(
    source="coinbase", status="disabled", permissions=frozenset({"diagnostic"}),
    markets=frozenset({"spot"}), hosts=("https://api.exchange.coinbase.com",),
    basis=("Coinbase Market Data Terms of Use (обновлены 7 авг 2026): лицензия только для личных или "
           "исследовательских целей, запрещено строить приложение для конечных пользователей, показывать "
           "данные и производную аналитику третьим лицам, создавать эталонные цены и использовать данные "
           "для разработки, валидации или бенчмаркинга алгоритмов и автоматизированных систем без "
           "письменного согласия. Разрешена только разовая диагностика доступности оператором."),
    terms=("https://www.coinbase.com/legal/market_data",),
    reviewed=_REVIEWED, decided_by="Phase 04.1",
    notes=("для сбора/исследования/показа нужно письменное согласие Coinbase",),
))
register(SourcePolicy(
    source="kraken", status="unconfirmed", permissions=frozenset({"diagnostic"}),
    markets=frozenset({"spot"}), hosts=("https://api.kraken.com",),
    basis=("Документация Kraken (legacy, общий раздел): для некоммерческого личного использования данные "
           "публичных эндпоинтов доступны, для иного использования требуется предварительное разрешение "
           "(marketdata@kraken.com). В текущей документации уведомления нет — допустимость не подтверждена. "
           "OHLC отдаёт не более 720 последних интервалов — для истории Kraken непригоден."),
    terms=("https://docs-legacy.kraken.com/api/docs/guides/global-intro/",
           "https://www.kraken.com/legal"),
    reviewed=_REVIEWED, decided_by="Phase 04.1",
    notes=("запрос разрешения у marketdata@kraken.com — решение владельца",),
))


def _denied_by_env() -> set[tuple[str, str]]:
    raw = os.environ.get("MDE_POLICY_DENY", "")
    out = set()
    for item in raw.split(","):
        item = item.strip().lower()
        if not item:
            continue
        src, _, purpose = item.partition(":")
        out.add((src, purpose or "*"))
    return out


def get(source: str) -> SourcePolicy | None:
    return POLICIES.get((source or "").lower())


def decision(source: str, purpose: str, market: str | None = None, host: str | None = None) -> tuple[bool, str]:
    """(разрешено, причина)."""
    src = (source or "").lower()
    if purpose not in PURPOSES:
        return False, f"неизвестный вид использования {purpose}"
    p = POLICIES.get(src)
    if p is None:
        return False, f"источник {src or '?'} не описан в Source Policy — запрещён"
    deny = _denied_by_env()
    if (src, "*") in deny or (src, purpose) in deny:
        return False, f"{src}: {purpose} запрещено MDE_POLICY_DENY"
    if p.status != "approved" and purpose != "diagnostic":
        return False, f"{src}: статус «{p.status}» — {purpose} не разрешено (см. Source Policy)"
    if purpose not in p.permissions:
        return False, f"{src}: «{purpose}» не разрешено политикой"
    if market is not None and market not in p.markets:
        return False, f"{src}: рынок {market} не разрешён политикой"
    if host is not None and p.hosts and not any(host.startswith(h) for h in p.hosts):
        return False, f"{src}: хост {host} не входит в разрешённые"
    return True, "ok"


def allowed(source: str, purpose: str, market: str | None = None, host: str | None = None) -> bool:
    return decision(source, purpose, market, host)[0]


def check(source: str, purpose: str, market: str | None = None, host: str | None = None) -> None:
    ok, why = decision(source, purpose, market, host)
    if not ok:
        raise PolicyDenied(why)


def sources_for(purpose: str, market: str | None = None) -> list[str]:
    return [s for s in POLICIES if allowed(s, purpose, market)]


def report() -> list[dict]:
    deny = sorted(f"{s}:{p}" for s, p in _denied_by_env())
    return [{**p.to_dict(), "env_deny": [d for d in deny if d.startswith(p.source + ":")],
             "effective": {pu: allowed(p.source, pu) for pu in PURPOSES}} for p in POLICIES.values()]
