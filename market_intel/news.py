"""News Analyst: категории, дедупликация, связь с активами, тип события, факт/предположение, доверие, время.

Только детерминированные правила (без LLM, без тяжёлой инфраструктуры). Модуль НЕ загружает ленты: он
обрабатывает переданные элементы. Включение конкретной ленты — только при подтверждённых правах (`SOURCES`).

Условия RSS (проверено 2026-12-07, docs/MACRO_NEWS_ONCHAIN_TERMS.md):
- CoinDesk: контент «personal, informational, and non-commercial purposes only»; автоматический доступ
  («robot, spider, scraper, or other automated means») — только с письменного разрешения; RSS отдельно не разрешён.
- Cointelegraph: §3 запрещает «automated scraping, or creation of independent content pipelines» без письменного
  разрешения; §17 — «own personal non-commercial use»; цитирование — fair use со ссылкой.
→ Оба источника: `requires_consent` для автоматической обработки. Модуль проверяется на размеченных
  синтетических примерах; production-лента новостей (agents/news_agent) — отдельное решение владельца.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SOURCES = {
    "coindesk_rss": {"status": "requires_consent", "tier": "media",
                     "url": "https://www.coindesk.com/arc/outboundfeeds/rss/?outputType=xml",
                     "terms": "https://www.coindesk.com/terms/"},
    "cointelegraph_rss": {"status": "requires_consent", "tier": "media", "url": "https://cointelegraph.com/rss",
                          "terms": "https://cointelegraph.com/terms-and-privacy"},
}
#: уровни доверия по типу источника (первоисточник > регулятор/компания > СМИ > неизвестный)
TIERS = {"official": 0.9, "regulator": 0.9, "media": 0.6, "aggregator": 0.4, "social": 0.25, "unknown": 0.2}

ASSETS = {
    "BTC": ("bitcoin", "btc", "биткоин", "биткойн"), "ETH": ("ethereum", "ether", "eth", "эфириум"),
    "SOL": ("solana", "sol"), "XRP": ("xrp", "ripple"), "BNB": ("bnb", "binance coin"), "ADA": ("cardano", "ada"),
    "DOGE": ("dogecoin", "doge"), "USDT": ("tether", "usdt"), "USDC": ("usdc", "circle"),
    "LINK": ("chainlink", "link"), "AVAX": ("avalanche", "avax"), "TRX": ("tron", "trx"), "LTC": ("litecoin", "ltc"),
}
#: слова, совпадающие с обычными английскими словами — учитываются только в верхнем регистре (тикер)
_AMBIGUOUS = {"link", "sol", "ada", "circle", "ether"}

CATEGORIES = (
    ("security", ("hack", "exploit", "breach", "stolen", "drained", "взлом", "уязвимост")),
    ("regulation", ("sec ", "cftc", "regulat", "lawsuit", "court", "ban ", "banned", "license", "mica", "law ", "laws ", "регулятор",
                    "закон", "суд")),
    ("etf_institutional", ("etf", "blackrock", "fidelity", "institutional", "treasury", "fund")),
    ("macro", ("fed ", "fomc", "inflation", "cpi", "rate cut", "rate hike", "jobs report", "payrolls", "ставк",
               "инфляц")),
    ("listing", ("listing", "lists ", "delist", "листинг", "делистинг")),
    ("exchange_ops", ("outage", "halt", "withdrawals", "maintenance", "suspend", "приостанов")),
    ("technology", ("upgrade", "hard fork", "mainnet", "testnet", "protocol", "обновлени")),
    ("market_move", ("price", "rally", "surge", "plunge", "drop", "falls", "rises", "record high", "цена", "рост",
                     "падени")),
)
EVENT = {"security": "incident", "regulation": "regulatory", "etf_institutional": "capital_flow",
         "macro": "macro_release", "listing": "listing_change", "exchange_ops": "venue_operational",
         "technology": "protocol_change", "market_move": "price_report", "other": "other"}
SPECULATIVE = ("could", "may ", "might", "rumor", "rumour", "reportedly", "expects", "expected to", "predict",
               "forecast", "analyst says", "analysts say", "possible", "likely", "speculat", "would", "если",
               "может", "возможно", "прогноз", "слухи", "ожида")
FACTUAL = ("announced", "announces", "filed", "approved", "approves", "launched", "launches", "confirmed",
           "confirms", "completed", "released", "published", "signed", "объявил", "утвердил", "запустил")
FUTURE_SKEW_MS = 5 * 60_000


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s%$.-]", " ", s)).strip()


def canonical_url(u: str) -> str:
    p = urlsplit(u or "")
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_")]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), urlencode(q), ""))


def _parse_ts(v) -> int | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            d = datetime.strptime(str(v).strip(), fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return int(d.timestamp() * 1000)
        except ValueError:
            continue
    return None


def link_assets(title: str, summary: str = "") -> list[str]:
    raw = f"{title} {summary}"
    low = " " + _norm(raw) + " "
    found = set()
    for sym, names in ASSETS.items():
        for n in names:
            if n in _AMBIGUOUS or n == sym.lower():
                if re.search(r"(?<![A-Za-z$])\$?" + re.escape(n.upper()) + r"(?![A-Za-z])", raw):
                    found.add(sym)
            elif re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", low):
                found.add(sym)
    return sorted(found)


def _has(low: str, w: str) -> bool:
    """Совпадение с начала слова (основы вроде «regulat» допустимы; «ban » — только целое слово)."""
    return re.search(r"(?<!\w)" + re.escape(w), low) is not None


def categorize(title: str, summary: str = "") -> str:
    low = " " + _norm(f"{title} {summary}") + " "
    for cat, words in CATEGORIES:
        if any(_has(low, w) for w in words):
            return cat
    return "other"


def fact_or_speculation(title: str, summary: str = "") -> str:
    low = " " + _norm(f"{title} {summary}") + " "
    spec = any(_has(low, w) for w in SPECULATIVE) or title.strip().endswith("?")
    fact = any(_has(low, w) for w in FACTUAL)
    if spec and not fact:
        return "speculation"
    if fact and not spec:
        return "fact"
    return "unclear"


def credibility(source_tier: str, fact_kind: str) -> float:
    base = TIERS.get(source_tier, TIERS["unknown"])
    return round(base * (1.0 if fact_kind == "fact" else 0.8 if fact_kind == "unclear" else 0.6), 3)


def _tokens(s: str) -> set[str]:
    return {w for w in _norm(s).split() if len(w) > 2}


def process(items: list[dict], *, as_of_ms: int, source_tiers: dict | None = None,
            dedup_jaccard: float = 0.8) -> dict:
    """Элементы: {title, url, source, published, fetched_ms, summary?, label}. Видны только полученные к as_of."""
    tiers = source_tiers or {}
    seen_urls, kept, dups, rejected = {}, [], [], []
    for it in sorted(items, key=lambda x: (x.get("fetched_ms") or 0, x.get("title") or "")):
        pub = _parse_ts(it.get("published"))
        fetched = it.get("fetched_ms")
        if fetched is None or fetched > as_of_ms:
            continue                                  # о новости ещё не знали к as_of — point-in-time
        if it.get("label") not in ("historical", "synthetic"):
            rejected.append({"title": it.get("title"), "reason": "нет метки данных"})
            continue
        if pub is None:
            rejected.append({"title": it.get("title"), "reason": "нет или не разобрано время публикации"})
            continue
        flags = []
        if pub > fetched + FUTURE_SKEW_MS:
            flags.append("published_in_future")
        cu = canonical_url(it.get("url", ""))
        toks = _tokens(it.get("title", ""))
        dup_of = seen_urls.get(cu) if cu else None
        if dup_of is None:
            for k in kept:
                a, b = toks, k["_tokens"]
                if a and b and len(a & b) / len(a | b) >= dedup_jaccard:
                    dup_of = k["news_id"]
                    break
        if dup_of:
            dups.append({"title": it.get("title"), "duplicate_of": dup_of})
            continue
        cat = categorize(it.get("title", ""), it.get("summary", ""))
        fk = fact_or_speculation(it.get("title", ""), it.get("summary", ""))
        tier = tiers.get(it.get("source"), "unknown")
        nid = "nw_" + hashlib.sha256((cu or it.get("title", "")).encode()).hexdigest()[:16]
        rec = {"news_id": nid, "title": it.get("title"), "url": cu, "source": it.get("source"),
               "published_ms": pub, "fetched_ms": int(fetched), "category": cat, "event_type": EVENT[cat],
               "assets": link_assets(it.get("title", ""), it.get("summary", "")), "fact_kind": fk,
               "credibility": credibility(tier, fk), "source_tier": tier, "flags": flags,
               "label": it.get("label"), "is_trading_signal": False, "_tokens": toks}
        kept.append(rec)
        if cu:
            seen_urls[cu] = nid
    for k in kept:
        k.pop("_tokens", None)
    kept.sort(key=lambda r: r["published_ms"], reverse=True)
    return {"module": "news", "as_of_ms": int(as_of_ms), "items": kept, "duplicates": dups, "rejected": rejected,
            "method": "deterministic-rules-1"}
