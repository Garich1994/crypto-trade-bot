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

#: Личные виды использования (только владелец, никаких третьих лиц) — разрешаются по отдельности и действуют
#: ТОЛЬКО внутри `owner_scope(user_id)`, где user_id проверен по OWNER_TELEGRAM_IDS:
#: - private_research  — личные исследования и автоматизированная аналитика владельца (Private Research,
#:                       Private Trading Intelligence); результаты не показываются другим пользователям;
#: - private_store     — хранение истории для личных исследований владельца;
#: - private_reference — эталонная цена ЛИЧНОЙ виртуальной торговли владельца (Private Paper Trading).
#: Коммерческие режимы (Commercial Analytics, Commercial Data Distribution) — это research/display/reference
#: выше; личное разрешение их НЕ даёт. Proprietary Trading (реальные сделки) платформа не выполняет.
PRIVATE_PURPOSES = ("private_research", "private_store", "private_reference")
PURPOSES = ("collect", "store", "research", "display", "reference", "diagnostic") + PRIVATE_PURPOSES
_PURPOSE: contextvars.ContextVar[str] = contextvars.ContextVar("mde_purpose", default="collect")
_OWNER: contextvars.ContextVar[int | None] = contextvars.ContextVar("mde_owner_scope", default=None)


def in_owner_scope() -> bool:
    return _OWNER.get() is not None


def owner_scope_allowed(user_id) -> bool:
    """Проверка без входа в личный режим: user_id — владелец из OWNER_TELEGRAM_IDS."""
    from core import roles
    try:
        return int(user_id) in roles.owner_ids()
    except (TypeError, ValueError):
        return False


@contextlib.contextmanager
def owner_scope(user_id: int):
    """Личный режим владельца. user_id должен быть проверенным id из OWNER_TELEGRAM_IDS (иначе отказ).
    Вне этого контекста личные виды использования и источники «только для владельца» запрещены."""
    from core import roles
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        uid = None
    if uid is None or uid not in roles.owner_ids():
        raise PolicyDenied("личный режим доступен только владельцу (OWNER_TELEGRAM_IDS)")
    tok = _OWNER.set(uid)
    try:
        yield uid
    finally:
        _OWNER.reset(tok)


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
    #: Источник «только для владельца»: ЛЮБОЕ использование (включая сбор) — только внутри owner_scope,
    #: и разрешены только личные виды использования и diagnostic.
    private_only: bool = False

    def to_dict(self) -> dict:
        return {"source": self.source, "status": self.status, "permissions": sorted(self.permissions),
                "markets": sorted(self.markets), "hosts": list(self.hosts), "basis": self.basis,
                "terms": list(self.terms), "reviewed": self.reviewed, "decided_by": self.decided_by,
                "notes": list(self.notes), "private_only": self.private_only}


#: Политика по умолчанию. Значения заполнены по результатам проверки условий (см. docs/DATA_SOURCES.md §0).
POLICIES: dict[str, SourcePolicy] = {}


def register(p: SourcePolicy) -> None:
    if p.status not in STATUSES:
        raise ValueError(f"неизвестный статус {p.status}")
    if not set(p.permissions) <= set(PURPOSES):
        raise ValueError(f"неизвестные виды использования {set(p.permissions) - set(PURPOSES)}")
    if p.status != "approved" and set(p.permissions) - {"diagnostic"}:
        raise ValueError(f"{p.source}: при статусе {p.status} допустима только diagnostic")
    if p.private_only and set(p.permissions) & {"store", "research", "display", "reference"}:
        raise ValueError(f"{p.source}: источник только для владельца не может иметь коммерческих разрешений")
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
    source="kraken", status="approved", private_only=True,
    permissions=frozenset({"collect", "diagnostic", "private_research", "private_reference"}),
    markets=frozenset({"spot"}), hosts=("https://api.kraken.com",),
    basis=("Документация Kraken (legacy, общий раздел): для некоммерческого личного использования данные "
           "публичных эндпоинтов доступны, для иного использования требуется предварительное разрешение "
           "(marketdata@kraken.com); Global Terms ограничивают скрипты и автоматизацию. Разрешение Kraken НЕ "
           "получено. Решение владельца 2026-12-21 (чат, после предупреждения об этом): Kraken — основной источник "
           "свечей и котировок ЛИЧНОГО демо владельца (виртуальные фьючерсы и их анализ), только в owner_scope; "
           "без показа другим пользователям, без хранения сырых данных, без коммерческого использования. "
           "Риск по условиям Kraken принят владельцем. OHLC отдаёт не более 720 последних интервалов."),
    terms=("https://docs-legacy.kraken.com/api/docs/guides/global-intro/",
           "https://www.kraken.com/legal"),
    reviewed="2026-12-21",
    decided_by="Владелец (чат 2026-12-21: «Kraken, моё решение»); до этого — Phase 04.1, только диагностика; "
               "владелец может сузить через MDE_POLICY_DENY=kraken",
    notes=("письменное разрешение marketdata@kraken.com не получено — решение владельца, CryptoPilot поставщикам не пишет",
           "сервер в Германии: 2026-12-21 api.kraken.com отвечал 200; ответ 451/403 geo — окончательный, обхода нет",
           "используется только фьючерсным контуром (signal_desk.kraken_public); R4 и paper-счёт Alpaca — на Alpaca"),
))

#: RPC-доступ к публичным блокчейнам (Market Data Acquisition, 2026-12-08). PublicNode Terms (без даты на странице,
#: прочитаны 2026-12-08): «access the Endpoints by automated means, including scripts, bots, indexers and AI agents,
#: for development and production purposes»; «Blockchain data returned by the Endpoints is not Service Content.
#: You may use it in your own applications and services, including displaying it to your users», запрещена только
#: перепродажа доступа или самих данных отдельным продуктом. Лимиты не опубликованы и могут меняться без
#: уведомления; архивные запросы (глубже ~10 000 блоков Ethereum) требуют ключа Allnodes.
PUBLICNODE_TERMS = "https://www.publicnode.com/terms"
PUBLICNODE_HOSTS = ("https://ethereum-rpc.publicnode.com", "https://arbitrum-one-rpc.publicnode.com")
_MDA_REVIEWED = "2026-12-08"

register(SourcePolicy(
    source="gemini", status="approved", private_only=True,
    permissions=frozenset({"collect", "diagnostic", "private_research", "private_store", "private_reference"}),
    markets=frozenset({"spot"}), hosts=("https://api.gemini.com", "wss://ws.gemini.com"),
    basis=("Gemini Market Data Agreement (действующая версия, прочитана 2026-12-08): лицензия «receive, download, "
           "store, and copy Gemini Market Data only for your Permitted Use»; Permitted Use — «(i) personal and/or "
           "internal use; (ii) general informational purposes; or (iii) analysis of prices and markets». Запрещено: "
           "финансовые продукты, «financial benchmark, reference rate, or index», распространение кому-либо. API "
           "Agreement (12.10.2025): рыночные данные без ключа, «royalty-free limited license», до 120 запросов/мин. "
           "Поэтому — только личный режим владельца: исследования, хранение, эталон ЛИЧНОЙ виртуальной торговли "
           "(виртуальные сделки владельца — не финансовый продукт и не публикуемый эталон). Показ другим "
           "пользователям и коммерческое использование — только после письменного ответа bizdev@gemini.com."),
    terms=("https://www.gemini.com/legal/market-data-agreement", "https://www.gemini.com/legal/api-agreement",
           "https://developer.gemini.com/websocket/streams"),
    reviewed=_MDA_REVIEWED, decided_by="Market Data Acquisition: условия прочитаны, личный режим",
    notes=("рынки в USD (BTCUSD, ETHUSD, SOLUSD): USD ≠ USDT — эталон USDT-пар из Gemini не подставляется",
           "история API: 1m ≈ сутки, 1h ≈ 60 дней, 1d ≈ год; глубже — копится сбором вперёд (хранение разрешено)",
           "ликвидность ниже крупнейших бирж (≈ 12 сделок/мин по BTC и ETH в замере) — эталон, а не оценка объёма",
           "API Use Form на сайте Gemini — по желанию владельца (просьба, а не условие)"),
))
register(SourcePolicy(
    source="chainlink", status="approved", private_only=True,
    permissions=frozenset({"collect", "diagnostic", "private_research", "private_store", "private_reference"}),
    markets=frozenset({"oracle"}), hosts=PUBLICNODE_HOSTS,
    basis=("Chainlink Data Feeds (агрегированная цена оракула в USD), чтение публичных контрактов-прокси через RPC. "
           "Chainlink Terms of Service v6.0 (действуют с 18.08.2026): ограниченная лицензия «access and use… in "
           "accordance with their intended uses and using their designated public interfaces»; запрещено «resell, "
           "lease, lend, share, distribute or otherwise permit any third party to use». Поэтому — ТОЛЬКО личный режим "
           "владельца (никаких третьих лиц): исследования, хранение, эталон личной виртуальной торговли. Показ "
           "пользователям и коммерческое использование — только после письменного ответа legal@chain.link. "
           "Документация Chainlink сама описывает выгрузку истории раундов вне блокчейна (getRoundData)."),
    terms=("https://vault.pactsafe.io/s/e8308c3d-97af-4f76-8e65-6072d90342ea/legal.html",
           "https://docs.chain.link/data-feeds", PUBLICNODE_TERMS),
    reviewed=_MDA_REVIEWED, decided_by="Market Data Acquisition: условия прочитаны, личный режим",
    notes=("цена оракула — агрегат многих рынков, НЕ исполнимая котировка конкретной биржи",
           "Arbitrum ETH/USD, BTC/USD: отклонение 0.05 %, heartbeat 1755 с; Ethereum: 0.5 %, 3600 с",
           "«intended uses» в условиях не определены — консервативно только личное использование"),
))
register(SourcePolicy(
    source="uniswap_v3", status="approved",
    permissions=frozenset({"collect", "store", "research", "diagnostic",
                           "private_research", "private_store", "private_reference"}),
    markets=frozenset({"dex"}), hosts=PUBLICNODE_HOSTS,
    basis=("Собственные данные из публичного блокчейна: события Swap и состояние пулов Uniswap v3 (факты реестра; "
           "лицензионного слоя Uniswap на чтение событий нет), доступ через PublicNode, условия которого прямо "
           "разрешают автоматизированное использование в продакшене и показ пользователям. Свечи, объёмы и "
           "ликвидность строит CryptoPilot. Показ пользователям (display) технически и по условиям допустим, "
           "но включается только решением владельца с пометкой «цена DEX, USDC»."),
    terms=(PUBLICNODE_TERMS, "https://github.com/Uniswap/v3-core"),
    reviewed=_MDA_REVIEWED, decided_by="Market Data Acquisition: условия прочитаны",
    notes=("цена DEX в USDC/WETH — НЕ котировка централизованной биржи и не USD; эталоном исполнения CEX не является",
           "пулы подвержены wash-trading и MEV: для анализа — только ликвидные пулы, с проверкой качества",
           "перепродажа сырых логов как отдельного продукта запрещена условиями PublicNode"),
))

#: Вторая площадка для межбиржевого арбитража (2026-12-08, docs/ARBITRAGE_SECOND_VENUE.md). Условия прочитаны
#: в браузере (полный текст рендерится скриптом; PDF-копия условий Binance.US отдаёт 403 CloudFront и не читалась).
_ARB2_REVIEWED = "2026-12-08"

register(SourcePolicy(
    source="binance_us", status="approved", private_only=True,
    permissions=frozenset({"collect", "diagnostic", "private_research"}),
    markets=frozenset({"spot"}), hosts=("https://api.binance.us",),
    basis=("Binance.US Terms of Use (Last updated: December 2, 2026), раздел Intellectual Property: данные, "
           "полученные в т. ч. «through the BAM APIs», — «Materials»; лицензия «to access and use the Materials for "
           "your non-commercial personal or internal business uses»; НЕ разрешены перепродажа, «distribution, public "
           "performance, or public display», «modification or derivative uses», использование не по назначению. "
           "Условия обязательны и при простом доступе к «BAM APIs». Запрет роботов (Prohibited Use, «Introduce "
           "Harmful Code») касается «monitor or copy our Website», а не документированного публичного API; "
           "публичные эндпоинты рыночных данных документированы без ключа (security type NONE), лимит 6000 веса/мин "
           "на IP. Страница market-history: коммерческие торговые сервисы и трансляция данных — только с письменного "
           "согласия. Поэтому — ТОЛЬКО личный режим владельца (житель США): сбор снимков стакана и личные "
           "исследования (межбиржевой арбитраж, без торговли). Хранение сырых стаканов, показ кому-либо, эталон "
           "исполнения и коммерческое использование НЕ разрешены."),
    terms=("https://www.binance.us/terms-of-use", "https://www.binance.us/institutions/market-history",
           "https://docs.binance.us/", "https://www.binance.us/fees"),
    reviewed=_ARB2_REVIEWED,
    decided_by="Second venue research: лицензия ToU на некоммерческое личное использование; владелец может сузить "
               "через MDE_POLICY_DENY=binance_us",
    notes=("остаточная неясность: «derivative uses» в условиях не определены — расчёт личной статистики "
           "(спред после комиссий, длительность окон) трактуется как использование, а не производное произведение; "
           "результаты никому не показываются и не публикуются",
           "market-history: данные «for general informational purposes only» — наблюдение, не основание для сделок",
           "рынки в USD (BTCUSD, ETHUSD): USD ≠ USDT/USDC; комиссия BTC/USD, ETH/USD — 0 % maker / 0,02 % taker",
           "сервер в Германии: 2026-12-07 api.binance.us отвечал 200 (docs/DATA_SOURCES.md §1); ответ 451/403 geo — "
           "окончательный, обхода нет; оператор — житель США, сервер не используется для обхода его ограничений"),
))
register(SourcePolicy(
    source="bitstamp", status="unconfirmed", permissions=frozenset({"diagnostic"}),
    markets=frozenset({"spot"}), hosts=("https://www.bitstamp.net",),
    basis=("Terms of Use — Bitstamp USA Inc (Last Updated 23 July 2026): §16 запрещает «develop any third-party "
           "applications that interact with our Services without our prior written consent»; §17 — цены и сделки "
           "сайта не могут быть «scraped, collected or distributed… whether manual or automated», «Systematically "
           "download and store Site content» запрещено; лицензия на Materials — «personal, informational and/or "
           "non-commercial use» только для просмотра/скачивания копии с сайта. Запрет роботов §16 исключает "
           "«interface… provided by Bitstamp» (публичный API), но явной лицензии на автоматический сбор данных API "
           "для личных исследований нет; страница API говорит только о коммерческом Data License Agreement "
           "(partners@bitstamp.net). Допустимость не подтверждена — только разовая диагностика."),
    terms=("https://www.bitstamp.net/legal/terms-of-use/inc/", "https://www.bitstamp.net/api/",
           "https://www.bitstamp.net/fee-schedule/"),
    reviewed=_ARB2_REVIEWED, decided_by="Second venue research: правило «запрет при неподтверждённой допустимости»",
    notes=("для включения нужно письменное подтверждение Bitstamp (partners@bitstamp.net), что личный "
           "автоматический сбор публичных данных API допустим — решение владельца, CryptoPilot не пишет поставщикам",
           "лимит публичного API: 400 запросов/с, 10 000 запросов за 10 минут",
           "базовая комиссия 0,30 % maker / 0,40 % taker — почти не оставляет арбитражу шансов против Gemini 1,20 %"),
))


#: Вторая демоплощадка терминала (2026-12-11): криптовалюты Alpaca на paper-счёте владельца.
ALPACA_CRYPTO_HOSTS = ("https://data.alpaca.markets", "https://paper-api.alpaca.markets")
register(SourcePolicy(
    source="alpaca_crypto", status="approved", private_only=True,
    permissions=frozenset({"collect", "diagnostic", "private_research", "private_reference"}),
    markets=frozenset({"spot"}), hosts=ALPACA_CRYPTO_HOSTS,
    basis=("Собственный счёт владельца в Alpaca (paper, крипто: статус ACTIVE). Свечи и стакан Alpaca Crypto "
           "(data.alpaca.markets, v1beta3/crypto/us — площадка Alpaca) используются только для личной демоторговли "
           "владельца на его paper-счёте и личного показа владельцу; без распространения, без показа другим "
           "пользователям, без коммерческого использования. То же основание, что уже принято для данных IEX "
           "в контуре Alpaca Paper (брокерские данные клиента для его собственной торговли)."),
    terms=("https://docs.alpaca.markets/us/docs/crypto-trading", "https://docs.alpaca.markets/docs/paper-trading",
           "https://alpaca.markets/disclosures"),
    reviewed="2026-12-11",
    decided_by="Владелец (полное одобрение действий по платформе 2026-12-11): вторая демоплощадка с комиссией ниже "
               "Gemini; владелец может сузить через MDE_POLICY_DENY=alpaca_crypto",
    notes=("цены — площадка Alpaca Crypto (оборот заметно ниже крупных бирж: в замере 2026-12-11 больше $25 тыс. "
           "за сутки только у BTC, ETH, SOL, XRP); свечи есть только за интервалы со сделками",
           "доступ к крипто на счёте подтверждён статусом ACTIVE; список штатов Alpaca не уточняет Флориду",
           "хранение сырых данных не включено: свечи держатся в памяти процесса"),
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
    if purpose in PRIVATE_PURPOSES and not in_owner_scope():
        return False, f"{src}: {purpose} — личный режим, только в контексте владельца"
    if p.private_only and not in_owner_scope():
        return False, f"{src}: источник только для личного режима владельца"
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
