"""Binance.US — снимки стакана спота в USD для личного межбиржевого арбитража владельца. Без ключей, без торговли.

Условия (прочитаны 2026-12-08, docs/ARBITRAGE_SECOND_VENUE.md): Terms of Use (Last updated: December 2, 2026),
раздел Intellectual Property — данные, полученные через «BAM APIs», можно использовать «for your non-commercial
personal or internal business uses»; распространение, публичный показ, перепродажа и «derivative uses» не
разрешены. Поэтому в Source Policy Binance.US — источник ТОЛЬКО личного режима владельца: collect, diagnostic,
private_research. Хранение сырых стаканов, показ и эталон исполнения не разрешены.

REST https://api.binance.us: GET /api/v3/depth?symbol=BTCUSD&limit=N (security type NONE). Вес запроса: limit 1–100 → 5,
101–500 → 25; лимит 6000 веса/мин на IP. Адаптер берёт не больше 100 уровней и не чаще 1 запроса/с (≈ 300 веса/мин,
5 % лимита). REST-стакан Binance.US не содержит времени биржи (только lastUpdateId): время снимка — момент получения.

Ответ 451/403 geo — окончательный (транспорт не перебирает хосты, прокси/VPN/зеркала не используются).
"""
from __future__ import annotations

from market_data import source_policy as sp
from market_data.adapters.base import MarketDataAdapter
from market_data.errors import BadRequest, MarketDataError, SourceUnavailable
from market_data.models import OrderBook
from market_data.transport import SourceTransport

HOSTS = ("https://api.binance.us",)
NAME = "binance_us"
#: Символы CryptoPilot → Binance.US. Только рынки в USD (USD ≠ USDT ≠ USDC) — те же активы, что у Gemini.
SYMBOLS = {"BTCUSD": ("BTCUSD", "BTC", "USD"), "ETHUSD": ("ETHUSD", "ETH", "USD")}
#: Допустимые значения limit у /api/v3/depth (документация Binance.US); дальше 100 вес растёт в 5 раз.
_DEPTH_LIMITS = (5, 10, 20, 50, 100)
#: Базовый тариф https://www.binance.us/fees (проверено 2026-12-08): BTC/USD и ETH/USD — «all other pairs»
#: (Tier I): 0 % maker / 0,02 % taker; 0,01 % taker только при 30-дневном обороте от $500 млн; скидка 5 % за
#: оплату в BNB (0,019 %) не учитывается. Совпадает с economics.fees.BINANCE_US (проверяется тестом).
TAKER_FEE = {"BTCUSD": 0.0002, "ETHUSD": 0.0002}
MAKER_FEE = {"BTCUSD": 0.0, "ETHUSD": 0.0}


def classify(status: int, body, headers) -> MarketDataError | None:
    """Ошибка в теле при HTTP 200 ({"code": <0, "msg": ...}) или неожиданный формат."""
    if isinstance(body, dict) and isinstance(body.get("code"), int) and body["code"] < 0:
        return BadRequest(f"binance_us: {body.get('code')} {str(body.get('msg') or '')[:120]}")
    if not isinstance(body, dict):
        return SourceUnavailable("binance_us: неожиданный формат ответа")
    return None


def native(symbol: str) -> tuple[str, str, str]:
    s = symbol.upper().replace("/", "").replace("-", "")
    v = SYMBOLS.get(s)
    if v is None:
        raise BadRequest(f"binance_us: символ {symbol} не поддерживается (доступны {', '.join(SYMBOLS)})")
    return v


def _levels(rows) -> list[tuple[float, float]]:
    """[[цена, кол-во], ...] → [(float, float)]; уровни с нулевым количеством отбрасываются, ничего не додумывается."""
    out = []
    for r in rows or []:
        p, q = float(r[0]), float(r[1])
        if q > 0:
            out.append((p, q))
    return out


def parse_depth(body: dict, symbol: str, received_at: float) -> OrderBook:
    """Ответ /api/v3/depth → OrderBook (bids по убыванию, asks по возрастанию — как отдаёт биржа)."""
    _, b, q = native(symbol)
    if not isinstance(body, dict) or "bids" not in body or "asks" not in body:
        raise SourceUnavailable("binance_us: в ответе нет bids/asks")
    uid = body.get("lastUpdateId")
    return OrderBook(NAME, "spot", f"{b}{q}", _levels(body["bids"]), _levels(body["asks"]), exchange_ts=None,
                     received_at=received_at, update_id=int(uid) if isinstance(uid, int) else None)


def to_book(ob: OrderBook):
    """OrderBook Binance.US → economics.arbitrage.Book (BASE/QUOTE, время = получение снимка, synthetic=False).
    Некорректный или перекрещенный стакан — ValueError из Book (данные не исправляются)."""
    from economics.arbitrage import Book
    _, b, q = native(ob.symbol)
    return Book(NAME, f"{b}/{q}", tuple(ob.bids), tuple(ob.asks), int(ob.received_at * 1000),
                source="binance_us:/api/v3/depth", synthetic=False)


def leg_costs(symbol: str, *, latency_s: float = 0.5, withdraw_fee_base: float = 0.0):
    """LegCosts ноги Binance.US по базовому тарифу. Плата за вывод крипты у Binance.US динамическая (показывается
    только перед выводом в аккаунте) — по умолчанию 0: считайте с rebalance_by_transfer=False или передайте оценку."""
    from economics.arbitrage import LegCosts
    sym, _, _ = native(symbol)
    return LegCosts(taker_fee=TAKER_FEE[sym], withdraw_fee_base=withdraw_fee_base, latency_s=latency_s)


class BinanceUSAdapter(MarketDataAdapter):
    name = NAME
    version = "binance-us-rest-v3#1"
    capabilities = frozenset({("spot", "orderbook")})
    restricted_regions = ("обслуживает жителей США (Eligible Person); ответ 451/403 geo не обходится",)
    rate_limit_note = "6000 веса/мин на IP; depth ≤100 уровней = вес 5; адаптер — не больше 1 запроса/с"

    def __init__(self, transport: SourceTransport | None = None):
        super().__init__(transport or SourceTransport("binance_us.spot", HOSTS, capacity=2, rate=1.0,
                                                      classify=classify))

    async def orderbook(self, market: str, symbol: str, depth: int = 20) -> OrderBook:
        self._need(market, "orderbook")
        sym, _, _ = native(symbol)
        n = next((x for x in _DEPTH_LIMITS if x >= int(depth)), _DEPTH_LIMITS[-1])
        body, rcv = await self.t.get_json("/api/v3/depth", {"symbol": sym, "limit": n}, ttl=1)
        return parse_depth(body, symbol, rcv)

    async def arb_book(self, symbol: str, depth: int = 20):
        """Снимок стакана как economics.arbitrage.Book для ЛИЧНОГО исследования владельца.
        Source Policy (private_research в owner_scope) проверяется до сети; сбор — транспортом (collect)."""
        sp.check(NAME, "private_research", "spot")
        return to_book(await self.orderbook("spot", symbol, depth))
