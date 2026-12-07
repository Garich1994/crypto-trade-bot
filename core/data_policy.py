"""Source Policy для текущего production-механизма рыночных данных (агенты `agents/data_agent`).

Решение владельца (Phase 05, «модифицированный вариант В», 2026-12-07):
- сбор, хранение и исследования — только там, где права подтверждены;
- публичный показ данных Binance и использование их как эталонной цены НЕ подтверждены;
- старый механизм не может служить обходом Source Policy (та же политика, что в `market_data/source_policy.py`
  ветки Phase 03).

Виды использования: collect, store, research, display, reference, diagnostic.
- display   — показ пользователям в любом виде: сайт, Telegram, графики, сканер, индекс, автопуши, алерты,
              а также производная аналитика по этим данным (анализ, бэктест, «идеи»);
- reference — эталонная цена для Paper Trading и Safety Engine (открытие, исполнение лимиток, автозакрытие);
- diagnostic — проверки оператора (selftest, verify_deploy), без показа пользователям.

Правила:
- источник/хост/рынок, не описанный здесь, запрещён;
- `DATA_POLICY_DENY=binance:display,...` может только СУЗИТЬ разрешения, расширить нельзя
  (расширение — только изменением кода с записанным основанием);
- проверка выполняется ДО кэша и сети: запрещённые данные не запрашиваются и не отдаются из кэша.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
from dataclasses import dataclass, field

PURPOSES = ("collect", "store", "research", "display", "reference", "diagnostic")


@dataclass(frozen=True)
class Policy:
    source: str
    status: str                      # approved | disabled | unconfirmed
    permissions: frozenset
    hosts: tuple
    markets: frozenset = field(default_factory=lambda: frozenset({"spot"}))
    basis: str = ""
    reviewed: str = ""


#: Единственный источник текущего прода. Основание: условия Binance (Terms of Use, API Terms) не дают явного
#: разрешения показывать рыночные данные пользователям стороннего продукта и использовать их как эталон;
#: публичное зеркало data-api.binance.vision предназначено для рыночных данных. Основной api.binance.com и
#: фьючерсы fapi.binance.com в политике не разрешены ни для чего (гео-ограничения не обходятся).
POLICIES = {
    "binance": Policy(
        source="binance", status="approved",
        permissions=frozenset({"collect", "store", "research", "diagnostic"}),
        hosts=("https://data-api.binance.vision",),
        basis="решение владельца 2026-12-07 (Phase 05, вариант В): показ и эталон не подтверждены; "
              "docs/DATA_SOURCES.md §0",
        reviewed="2026-12-07"),
    # Новостные RSS-ленты (Phase 07, решение владельца 2026-12-07): автоматическое получение и показ
    # материалов временно отключены, пока допустимость такого использования не подтверждена письменно.
    # Основание: условия CoinDesk и Cointelegraph разрешают личное некоммерческое использование материалов;
    # разрешения на автоматическое получение и показ пользователям продукта нет (docs/MACRO_NEWS_ONCHAIN_TERMS.md).
    # Подключение после разрешения — только изменением кода: status="approved", permissions={"collect",
    # "display"} и запись основания (дата, кто разрешил, на каких условиях).
    "coindesk": Policy(
        source="coindesk", status="disabled", permissions=frozenset(),
        hosts=("https://www.coindesk.com",), markets=frozenset({"news"}),
        basis="условия CoinDesk: только личное некоммерческое использование; письменного разрешения нет",
        reviewed="2026-12-07"),
    "cointelegraph": Policy(
        source="cointelegraph", status="disabled", permissions=frozenset(),
        hosts=("https://cointelegraph.com",), markets=frozenset({"news"}),
        basis="условия Cointelegraph: только личное некоммерческое использование; письменного разрешения нет",
        reviewed="2026-12-07"),
}

#: Новости: что видит пользователь, когда ленты отключены (без обещаний сроков).
NEWS_MESSAGE = ("Новостная лента временно отключена: права на автоматическое получение и показ материалов "
                "издателей не подтверждены (Source Policy). Новости можно читать на официальных сайтах.")
#: Обычные ссылки на официальные сайты издателей (без автоматического извлечения материалов).
NEWS_OFFICIAL_LINKS = (("CoinDesk", "https://www.coindesk.com/"),
                       ("Cointelegraph", "https://cointelegraph.com/"))

#: Текст для пользователя (без технических деталей и без обещаний сроков).
USER_MESSAGE = ("Показ рыночных данных временно отключён: права на показ котировок источника не подтверждены "
                "(Source Policy). Ваши данные, баланс и виртуальные позиции сохранены.")
REFERENCE_MESSAGE = ("Новые виртуальные операции временно недоступны: нет разрешённой эталонной котировки "
                     "(Source Policy). Существующие позиции сохранены и не закрываются по неподтверждённой цене.")

_PURPOSE: contextvars.ContextVar[str] = contextvars.ContextVar("cp_data_purpose", default="display")


class DataPolicyDenied(Exception):
    """Использование данных не разрешено Source Policy."""

    def __init__(self, source: str, purpose: str, detail: str = ""):
        self.source, self.purpose = source, purpose
        super().__init__(REFERENCE_MESSAGE if purpose == "reference" else USER_MESSAGE)
        self.detail = detail


@contextlib.contextmanager
def purpose(name: str):
    """Временно задать вид использования для запросов внутри блока (по умолчанию — display)."""
    if name not in PURPOSES:
        raise ValueError(f"неизвестный вид использования {name!r}")
    tok = _PURPOSE.set(name)
    try:
        yield
    finally:
        _PURPOSE.reset(tok)


@contextlib.contextmanager
def override(*policies: Policy):
    """ТОЛЬКО для тестов и диагностики оператора (selftest): временно заменить политики источников.
    Production-код этот контекст не использует; расширить права через окружение нельзя."""
    saved = dict(POLICIES)
    try:
        for p in policies:
            POLICIES[p.source] = p
        yield
    finally:
        POLICIES.clear()
        POLICIES.update(saved)


def permissive_for_tests(source: str = "binance") -> Policy:
    """Политика «всё разрешено» для проверки старой функциональности на синтетике/фикстурах."""
    return Policy(source=source, status="approved", permissions=frozenset(PURPOSES),
                  hosts=("https://data-api.binance.vision", "https://api.binance.com", "https://fapi.binance.com"),
                  markets=frozenset({"spot", "linear"}), basis="тест", reviewed="тест")


def current_purpose() -> str:
    return _PURPOSE.get()


def _denied_by_env() -> set[tuple[str, str]]:
    out = set()
    for item in os.environ.get("DATA_POLICY_DENY", "").split(","):
        src, _, pu = item.strip().lower().partition(":")
        if src and pu:
            out.add((src, pu))
    return out


def allowed(source: str, purpose_name: str, market: str = "spot", host: str | None = None) -> bool:
    p = POLICIES.get(source.lower())
    if p is None or purpose_name not in p.permissions or market not in p.markets:
        return False
    if p.status != "approved" and purpose_name != "diagnostic":
        return False
    if (source.lower(), purpose_name) in _denied_by_env() or (source.lower(), "*") in _denied_by_env():
        return False
    if host is not None and not any(host.rstrip("/") == h for h in p.hosts):
        return False
    return True


def check(source: str, purpose_name: str | None = None, market: str = "spot", host: str | None = None) -> None:
    pu = purpose_name or current_purpose()
    if not allowed(source, pu, market, host):
        raise DataPolicyDenied(source, pu, f"{source}/{market}/{host or '*'}: {pu} не разрешён")


def allowed_hosts(source: str, hosts, purpose_name: str | None = None, market: str = "spot") -> tuple:
    pu = purpose_name or current_purpose()
    return tuple(h for h in hosts if allowed(source, pu, market, h))


def display_allowed() -> bool:
    return allowed("binance", "display")


def reference_allowed() -> bool:
    return allowed("binance", "reference")


def news_allowed(source: str, host: str | None = None) -> bool:
    """Новостную ленту можно и получать, и показывать (единственное её использование — показ)."""
    return allowed(source, "collect", "news", host) and allowed(source, "display", "news", host)


def news_status() -> dict:
    """Статус новостей для API и бота: какие ленты включены, текст и официальные ссылки при отключении."""
    enabled = [s for s in ("coindesk", "cointelegraph") if news_allowed(s)]
    return {"enabled": bool(enabled), "sources": enabled,
            "message": None if enabled else NEWS_MESSAGE,
            "links": [{"source": n, "url": u} for n, u in NEWS_OFFICIAL_LINKS],
            "policy_reviewed": POLICIES["coindesk"].reviewed}


def public_status() -> dict:
    """Для /api/config и мониторинга: что разрешено (без секретов)."""
    return {"display": display_allowed(), "reference": reference_allowed(),
            "message": None if display_allowed() else USER_MESSAGE,
            "reference_message": None if reference_allowed() else REFERENCE_MESSAGE,
            "policy_reviewed": POLICIES["binance"].reviewed}
