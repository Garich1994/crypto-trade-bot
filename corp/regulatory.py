"""Regulatory Intelligence (минимальный модуль): публикации регуляторов из ПОДТВЕРЖДЁННЫХ официальных лент.

Сейчас подтверждена только лента Совета ФРС (press_all.xml, общественное достояние). SEC требует контакт владельца
в User-Agent (без согласия владельца не передаётся), CFTC и ESMA не подтверждены, ЕЦБ недоступен — эти регуляторы
перечислены со статусом и не запрашиваются. Неподтверждённые RSS не используются.

Классификация — правила по ключевым словам. Это НЕ юридическое заключение: поле `classification_note` говорит об
этом в каждой записи, `confirmation_status` = "official_source_unreviewed" (заголовок из официальной ленты, текст
документа человеком не проверялся).
"""
from __future__ import annotations

import hashlib

from corp import sources
from corp.collectors import fed

REGULATORS = {
    "fed_board": {"regulator": "Board of Governors of the Federal Reserve System", "jurisdiction": "US",
                  "feed": "https://www.federalreserve.gov/feeds/press_all.xml"},
    "sec": {"regulator": "U.S. Securities and Exchange Commission", "jurisdiction": "US",
            "feed": "https://www.sec.gov/news/pressreleases.rss"},
    "cftc": {"regulator": "Commodity Futures Trading Commission", "jurisdiction": "US", "feed": None},
    "ecb": {"regulator": "European Central Bank", "jurisdiction": "EU (euro area)",
            "feed": "https://www.ecb.europa.eu/rss/press.html"},
    "esma": {"regulator": "European Securities and Markets Authority", "jurisdiction": "EU", "feed": None},
}
RULES = (  # (тип события, ключевые слова, значимость)
    ("monetary_policy", ("fomc", "federal funds", "monetary policy", "interest rate", "discount rate"), "high"),
    ("crypto_assets", ("crypto", "digital asset", "stablecoin", "bitcoin", "tokeniz", "blockchain"), "high"),
    ("enforcement", ("enforcement", "penalty", "cease and desist", "fine", "termination of"), "medium"),
    ("banking_supervision", ("supervis", "capital", "stress test", "bank holding", "liquidity"), "medium"),
    ("payments", ("payment", "fednow", "settlement"), "medium"),
)
ASSETS = {"BTC": ("bitcoin",), "ETH": ("ether", "ethereum"), "USDT": ("tether",), "USDC": ("usdc",),
          "stablecoins": ("stablecoin",)}
EXCHANGES = ("coinbase", "binance", "kraken", "okx", "bybit", "gemini")
NOTE = "классификация по ключевым словам; не является юридическим заключением"


def classify(title: str) -> dict:
    low = title.lower()
    etype, sig = "other", "low"
    for t, words, s in RULES:
        if any(w in low for w in words):
            etype, sig = t, s
            break
    return {"event_type": etype, "potential_significance": sig,
            "affected_assets": [a for a, ws in ASSETS.items() if any(w in low for w in ws)],
            "affected_exchanges": [e for e in EXCHANGES if e in low]}


def status() -> list[dict]:
    out = []
    for key, r in REGULATORS.items():
        s = sources.SOURCES.get(key)
        out.append({"key": key, **r, "status": s.status if s else "unconfirmed", "note": s.note if s else "",
                    "fetched": bool(s and s.status == "approved" and r["feed"])})
    return out


def scan(fetcher, *, limit: int = 30) -> dict:
    items, skipped = [], []
    for key, r in REGULATORS.items():
        if not (r["feed"] and sources.allowed(key, "collect", r["feed"])):
            skipped.append({"key": key, "reason": (sources.SOURCES[key].note if key in sources.SOURCES
                                                   else "источник не описан")})
            continue
        res = fed.collect_press(fetcher, r["feed"]) if key == "fed_board" else None
        for it in (res or {}).get("items", [])[:limit]:
            items.append({"item_id": "rg_" + hashlib.sha256(it["url"].encode()).hexdigest()[:16],
                          "regulator": r["regulator"], "jurisdiction": r["jurisdiction"],
                          "publication_ms": it["published_ms"], "title": it["title"], "original_link": it["url"],
                          "feed_category": it.get("category"), **classify(it["title"]),
                          "confirmation_status": "official_source_unreviewed", "classification_note": NOTE,
                          "fetched_ms": res["fetched_ms"], "attribution": res["attribution"]})
    return {"items": items, "skipped_regulators": skipped, "method": "keyword-rules-1", "legal_opinion": False}
