"""Global Exchange Gateway — единый реестр бирж, региональных продуктов и прав на данные (Phase 06 §5).

Это РЕЕСТР и правила допуска, а не новые подключения. Сетевые адаптеры остаются в `market_data/` (MDE); новые
источники подключаются только после подтверждения прав (Source Policy + `docs/VENDOR_REQUESTS_PHASE06.md`).

Измерения разделены и не выводятся одно из другого:
| измерение                 | где хранится                         | пример                                 |
|---------------------------|--------------------------------------|----------------------------------------|
| биржа (бренд)             | `Venue.exchange`                     | okx                                    |
| юрлицо-оператор           | `Venue.operator_entity`              | OKX Europe Limited (Malta)             |
| региональный продукт      | `Venue.venue_id` / `regional_product`| okx_eea                                |
| юрисдикция пользователя   | аргумент `user_jurisdiction`         | заявленная/проверенная, НЕ язык        |
| юрисдикция оператора CP   | аргумент `operator_jurisdiction`     | US                                     |
| регион сервера            | аргумент `server_region`             | DE — на решение НЕ влияет              |
| тип рынка                 | `CAPABILITIES`                       | spot, perpetuals…                      |
| разрешённые функции       | `PURPOSES` + `TRADING_FUNCTIONS`     | research разрешено, execution — нет    |
| лицензия на данные        | `Venue.data_rights`                  | display: requires_consent              |

Правила допуска (`access`):
1. Торговые функции (исполнение, маржа, плечо, фьючерсы) ЗАПРЕЩЕНЫ всегда на этом этапе.
2. Источник без записи в Source Policy MDE или без явного права на вид использования — запрещён.
3. Ограничение по юрисдикции оператора CryptoPilot действует независимо от региона сервера (сервер в Германии
   не обходит ограничения для оператора из США). Неизвестный список ограничений — запрет.
4. Для функций, видимых пользователю (display), нужна ЗАЯВЛЕННАЯ юрисдикция пользователя. Язык интерфейса
   (ru/en) юрисдикцией не является и не используется.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from market_data import source_policy as sp

REVIEWED = "2026-12-07"
CAPABILITIES = ("spot", "margin", "futures", "perpetuals", "options", "funding", "open_interest", "order_book")
PURPOSES = sp.PURPOSES                                   # collect, store, research, display, reference, diagnostic
TRADING_FUNCTIONS = ("execution", "margin_trading", "leverage", "futures_trading", "testnet")
RIGHTS = ("approved", "requires_consent", "denied", "unconfirmed")
USER_FACING = ("display",)


@dataclass(frozen=True)
class Venue:
    venue_id: str
    exchange: str
    regional_product: str
    operator_entity: str | None                 # None — не подтверждено официальной страницей
    entity_evidence: str = ""
    serves: tuple = ()                          # кого обслуживает продукт (по условиям); () — не подтверждено
    restricted: tuple | None = None             # юрисдикции, где продукт недоступен; None — список не подтверждён
    restricted_evidence: str = ""
    api_hosts: tuple = ()
    offers: dict = field(default_factory=dict)  # capability → True/False/None (None — не проверено)
    data_rights: dict = field(default_factory=dict)   # purpose → RIGHTS
    policy_source: str | None = None            # ключ в market_data.source_policy
    terms: tuple = ()
    contact: str | None = None                  # официальный канал запроса прав (страница/форма)
    stage: str = "registry_only"                # research_source | registry_only | future
    notes: tuple = ()

    def to_dict(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


def _offers(**kw) -> dict:
    out = {c: None for c in CAPABILITIES}
    out.update(kw)
    return out


def _rights(**kw) -> dict:
    out = {p: "unconfirmed" for p in PURPOSES}
    out.update(kw)
    return out


_DERIV = dict(spot=True, margin=True, futures=True, perpetuals=True, options=True, funding=True, open_interest=True,
              order_book=True)
_SPOT_ONLY = dict(spot=True, margin=None, futures=False, perpetuals=False, options=False, funding=False,
                  open_interest=False, order_book=True)

VENUES: dict[str, Venue] = {}


def _reg(v: Venue) -> None:
    if set(v.offers) - set(CAPABILITIES):
        raise ValueError(f"{v.venue_id}: неизвестные возможности")
    if set(v.data_rights) - set(PURPOSES) or set(v.data_rights.values()) - set(RIGHTS):
        raise ValueError(f"{v.venue_id}: неверная запись прав")
    VENUES[v.venue_id] = v


_reg(Venue(
    "binance_global", "binance", "Binance (global) — биржа",
    operator_entity=None, entity_evidence="страницы binance.com/en/terms из США не читаются (WAF)",
    restricted=("US",), restricted_evidence="Terms of Use cl. 2.1(f) + List of Prohibited Countries (сверено по копиям)",
    api_hosts=("https://api.binance.com", "https://fapi.binance.com"),
    offers=_offers(**_DERIV), data_rights=_rights(**{p: "denied" for p in PURPOSES}),
    terms=("https://www.binance.com/en/terms",),
    contact="https://www.binance.com/en/vip-institutional-services",
    notes=("api.binance.com / fapi.binance.com не используются: недоступны оператору из США (451)",)))
_reg(Venue(
    "binance_vision", "binance", "Binance Vision — публичное зеркало рыночных данных (spot)",
    operator_entity=None, entity_evidence="юрлицо в Vision Terms не установлено (PDF читается частично)",
    restricted=(), restricted_evidence="на data-api.binance.vision географических условий нет (Phase 04.1)",
    api_hosts=("https://data-api.binance.vision", "https://data.binance.vision"),
    offers=_offers(spot=True, margin=False, futures=None, perpetuals=None, options=None, funding=None,
                   open_interest=None, order_book=False),
    data_rights=_rights(collect="approved", store="approved", research="approved", diagnostic="approved",
                        display="denied", reference="denied"),
    policy_source="binance",
    terms=("https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf",
           "https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only"),
    contact="https://www.binance.com/en/vip-institutional-services", stage="research_source",
    notes=("display/reference выключены решением владельца («модифицированный вариант В»)",
           "Vision Terms — некоммерческая лицензия (CC BY-NC-SA 4.0); коммерческое использование — отдельная лицензия",
           "order_book: снимков стакана нет — стакан по свечам не моделируется")))
_reg(Venue(
    "binance_us", "binance", "Binance.US",
    operator_entity="BAM Trading Services Inc.",
    entity_evidence="binance.us: «operated by BAM Trading Services specifically for U.S. residents»",
    serves=("US",), restricted=None, api_hosts=("https://api.binance.us",),
    offers=_offers(**_SPOT_ONLY),
    data_rights=_rights(display="requires_consent", reference="requires_consent"),
    terms=("https://www.binance.us/terms-of-use", "https://docs.binance.us/"),
    contact="https://www.binance.us/institutions",
    notes=("коммерческое использование — письменное согласие (Phase 05.1)", "REST требует ключ после KYC")))
_reg(Venue(
    "bybit_global", "bybit", "Bybit (global)", operator_entity=None,
    restricted=("US",), restricted_evidence="Service Restricted Countries, ToS §11.3 (Phase 04.1); IP из США — 403",
    api_hosts=("https://api.bybit.com",), offers=_offers(**_DERIV),
    data_rights=_rights(**{p: "denied" for p in PURPOSES}),
    policy_source="bybit",
    terms=("https://www.bybit.com/en/terms-service", "https://bybit-exchange.github.io/docs/v5/guide"),
    notes=("API Terms запрещают коммерческое использование и перепродажу Service Data",
           "страницы условий в Phase 06 не открылись (таймаут) — повторная проверка нужна")))
_reg(Venue(
    "bybit_eu", "bybit", "Bybit EU", operator_entity=None,
    entity_evidence="bybit.eu в Phase 06 не открылся (таймаут) — юрлицо и лицензия не подтверждены",
    restricted=None, offers=_offers(), data_rights=_rights(),
    terms=("https://www.bybit.eu/",),
    notes=("оператор CryptoPilot — в США; EU-продукт рассчитан на клиентов ЕЭЗ",)))
_reg(Venue(
    "okx_global", "okx", "OKX (global)",
    operator_entity="Aux Cayes FinTech Co. Ltd. (Seychelles)",
    entity_evidence="okx.com/en-us/help/terms-of-service: обслуживает пользователей вне ЕЭЗ и США",
    restricted=("US",), restricted_evidence="ToS: пользователи из США обслуживаются OKX INC. (Delaware) — вывод из перечня юрлиц",
    api_hosts=("https://www.okx.com",), offers=_offers(**_DERIV),
    data_rights=_rights(display="denied", reference="requires_consent", store="requires_consent",
                        research="requires_consent"),
    terms=("https://www.okx.com/en-us/help/okx-api-agreement", "https://www.okx.com/docs-v5/en/"),
    contact="https://www.okx.com/institutional",
    notes=("API Agreement §9.4: Market Data — только «personal, non-commercial»; запрет показывать третьим лицам; "
           "распространяется и на публичные эндпоинты", "§9.3: SaaS/коммерческий продукт — только с письменного одобрения")))
_reg(Venue(
    "okx_eea", "okx", "OKX Europe (my.okx.com)",
    operator_entity="OKX Europe Limited (Malta)",
    entity_evidence="okx.com/en-us/help/terms-of-service (перечень юрлиц)",
    serves=("EEA",), restricted=None, api_hosts=("https://eea.okx.com",),
    offers=_offers(spot=True), data_rights=_rights(display="denied"),
    terms=("https://www.okx.com/en-us/help/okx-api-agreement",),
    contact="https://www.okx.com/institutional",
    notes=("домен API eea.okx.com — из пересказа документации, не дословно", "§9.4 API Agreement действует")))
_reg(Venue(
    "okx_us", "okx", "OKX US",
    operator_entity="OKX INC. (Delaware)",
    entity_evidence="okx.com/en-us/help/terms-of-service: «approved operating locations within the United States»",
    serves=("US",), restricted=None, api_hosts=("https://us.okx.com",),
    offers=_offers(**_SPOT_ONLY), data_rights=_rights(display="denied"),
    terms=("https://www.okx.com/en-us/help/okx-api-agreement",),
    contact="https://www.okx.com/institutional",
    notes=("штаты обслуживания не перечислены в прочитанном тексте", "§9.4 API Agreement действует")))
_reg(Venue(
    "kraken", "kraken", "Kraken", operator_entity=None, restricted=None,
    api_hosts=("https://api.kraken.com",),
    offers=_offers(spot=True, margin=True, futures=True, perpetuals=True, options=None, funding=True,
                   open_interest=True, order_book=True),
    data_rights=_rights(diagnostic="approved"), policy_source="kraken",
    terms=("https://docs-legacy.kraken.com/api/docs/guides/global-intro/", "https://www.kraken.com/legal"),
    contact="https://www.kraken.com/institutions/exchange#contact",
    notes=("данные публичных эндпоинтов — для собственной некоммерческой пользы; иное — по разрешению",
           "OHLC — не более 720 последних интервалов")))
_reg(Venue(
    "coinbase", "coinbase", "Coinbase Exchange", operator_entity=None, restricted=None,
    api_hosts=("https://api.exchange.coinbase.com",), offers=_offers(**_SPOT_ONLY),
    data_rights=_rights(collect="denied", store="denied", research="denied", display="denied",
                        reference="denied", diagnostic="approved"),
    policy_source="coinbase",
    terms=("https://www.coinbase.com/legal/market_data", "https://docs.cdp.coinbase.com/exchange/docs/welcome"),
    notes=("Market Data Terms (Phase 04.1): личные/исследовательские цели; без приложений для конечных пользователей",
           "в Phase 06 страница условий отвечала 403 — повторная проверка нужна")))
for _vid, _ex in (("bitget", "bitget"), ("kucoin", "kucoin"), ("gateio", "gate.io"), ("mexc", "mexc"),
                  ("hyperliquid", "hyperliquid"), ("uniswap", "uniswap")):
    _reg(Venue(_vid, _ex, _ex, operator_entity=None, restricted=None, stage="future",
               offers=_offers(), data_rights=_rights(),
               notes=("будущая площадка: условия не проверялись, подключение запрещено",) +
                     (("DEX: данные — из блокчейна (market_intel.onchain); цена DEX ≠ котировка CEX",)
                      if _vid == "uniswap" else ())))


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reasons: tuple

    def __bool__(self) -> bool:
        return self.allowed


def access(venue_id: str, function: str, *, operator_jurisdiction: str, user_jurisdiction: str | None = None,
           server_region: str | None = None, market: str = "spot") -> Decision:
    """Можно ли использовать продукт `venue_id` для функции `function`. `server_region` в решении не участвует."""
    del server_region          # регион сервера никогда не расширяет и не сужает права (правило 3)
    why: list[str] = []
    v = VENUES.get(venue_id)
    if v is None:
        return Decision(False, (f"{venue_id}: нет в реестре",))
    if function in TRADING_FUNCTIONS:
        return Decision(False, (f"{function}: торговые функции на этом этапе выключены",))
    if function not in PURPOSES:
        return Decision(False, (f"{function}: неизвестная функция",))
    if v.stage == "future":
        why.append("будущая площадка: условия не проверены")
    if market not in CAPABILITIES:
        why.append(f"неизвестный тип рынка {market}")
    elif v.offers.get(market) is not True:
        why.append(f"{market}: продукт не предлагает или не проверено")
    oj = (operator_jurisdiction or "").upper()
    if not oj:
        why.append("юрисдикция оператора не задана")
    elif v.restricted is None:
        why.append("список ограниченных юрисдикций не подтверждён")
    elif oj in v.restricted:
        why.append(f"продукт недоступен для юрисдикции оператора {oj}")
    if v.serves and oj and oj not in v.serves:
        why.append(f"продукт обслуживает только {', '.join(v.serves)}")
    right = v.data_rights.get(function, "unconfirmed")
    if right != "approved":
        why.append(f"права на «{function}»: {right}")
    if v.policy_source is None:
        why.append("источник не описан в Source Policy MDE")
    else:
        ok, reason = sp.decision(v.policy_source, function, market=market)
        if not ok:
            why.append(reason)
    if function in USER_FACING:
        uj = (user_jurisdiction or "").upper()
        if not uj:
            why.append("юрисдикция пользователя не заявлена (язык интерфейса юрисдикцией не является)")
        elif v.restricted is None or uj in (v.restricted or ()):
            why.append(f"показ для юрисдикции пользователя {uj} не подтверждён")
    return Decision(not why, tuple(why) or ("ok",))


def user_jurisdiction(profile: dict) -> str | None:
    """Юрисдикция пользователя — только из явно заявленного/проверенного поля. Язык и локаль НЕ используются."""
    j = (profile or {}).get("jurisdiction")
    return j.upper() if isinstance(j, str) and j.strip() else None


def capability_matrix() -> list[dict]:
    """Матрица: что продукт предлагает (по документации) и что CryptoPilot реально использует."""
    out = []
    for v in VENUES.values():
        row = {"venue_id": v.venue_id, "exchange": v.exchange, "stage": v.stage}
        for c in CAPABILITIES:
            offered = v.offers.get(c)
            used = [p for p in ("collect", "store", "research")
                    if access(v.venue_id, p, operator_jurisdiction="US", market=c).allowed]
            row[c] = {"offered": offered, "used_by_cryptopilot": used, "trading": False}
        out.append(row)
    return out


def report() -> dict:
    return {"reviewed": REVIEWED, "venues": [v.to_dict() for v in VENUES.values()],
            "matrix": capability_matrix(), "trading_functions": {f: False for f in TRADING_FUNCTIONS}}
