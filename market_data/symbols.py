"""Нормализация активов и правила сравнения котируемых валют.

USD (фиат), USDT и USDC (стейблкоины разных эмитентов) — РАЗНЫЕ активы. Курс между ними плавает
(в стрессовые дни отклонения доходили до процентов), поэтому:
- `same_quote()` истинно только для одинакового котируемого актива;
- межбиржевое сравнение BTC/USD и BTC/USDT допускается лишь с явной методологией
  (`comparable(..., allow_cross_quote=True)` + указание курса), автоматически — нет.
"""
from __future__ import annotations

#: Синонимы тикеров у разных бирж (Kraken: XBT/XXBT, ZUSD …). Только факты, без «похожих» замен.
ASSET_ALIASES = {
    "XBT": "BTC", "XXBT": "BTC", "XETH": "ETH", "ZUSD": "USD", "XDG": "DOGE", "XXDG": "DOGE",
}

FIAT = {"USD", "EUR", "GBP", "JPY", "TRY", "BRL", "AUD", "CAD", "CHF"}
STABLECOINS = {"USDT", "USDC", "FDUSD", "TUSD", "DAI", "USDE", "PYUSD", "USD1", "BUSD", "USDP", "RLUSD"}

#: Котируемые активы в порядке «длинные суффиксы раньше» — для разбора склеенных символов (BTCUSDT).
_QUOTE_SUFFIXES = sorted(STABLECOINS | {"BTC", "ETH", "BNB", "EUR", "TRY", "BRL", "USD"},
                         key=len, reverse=True)


def norm_asset(a: str) -> str:
    a = (a or "").strip().upper()
    return ASSET_ALIASES.get(a, a)


def quote_kind(asset: str) -> str:
    a = norm_asset(asset)
    if a in FIAT:
        return "fiat"
    if a in STABLECOINS:
        return "stablecoin"
    return "crypto"


def split_symbol(symbol: str) -> tuple[str, str] | None:
    """BTCUSDT → (BTC, USDT). None, если котируемый актив не распознан (не угадываем)."""
    s = (symbol or "").upper().replace("-", "").replace("/", "").replace("_", "")
    for q in _QUOTE_SUFFIXES:
        if s.endswith(q) and len(s) > len(q):
            return norm_asset(s[: -len(q)]), q
    return None


def same_quote(q1: str, q2: str) -> bool:
    return norm_asset(q1) == norm_asset(q2)


def comparable(inst_a, inst_b, allow_cross_quote: bool = False) -> tuple[bool, str]:
    """Можно ли сравнивать цены двух инструментов. Возвращает (да/нет, причина)."""
    if norm_asset(inst_a.base) != norm_asset(inst_b.base):
        return False, "разные базовые активы"
    if same_quote(inst_a.quote, inst_b.quote):
        return True, "одинаковый котируемый актив"
    if allow_cross_quote:
        return True, f"разные котируемые активы ({inst_a.quote}/{inst_b.quote}) — нужна явная поправка на курс"
    return False, f"разные котируемые активы {inst_a.quote} и {inst_b.quote} не считаются одинаковыми"
