"""News Analyst: официальные пресс-релизы регуляторов и статистических ведомств (только разрешённые ленты).

Источники и их статус — corp/sources.py (проверка 2026-12-08, docs/DIRECTOR_AND_NEWS.md):
- Совет ФРС, все пресс-релизы — `press_all.xml` (fed_board, approved);
- EIA — пресс-релизы и Today in Energy (eia_press, approved); лента This Week in Petroleum не используется;
- ЕЦБ — пресс-лента `rss/press.html` (ecb_press, approved);
- BLS — календарь публикаций уже собирает corp/collectors/bls.py; здесь он только читается из MacroStore
  (по флагу `refresh_bls_calendar` — один запрос через тот же сборщик);
- Минфин США (treasury_press) — официальной RSS нет, только подписка по e-mail → не запрашивается;
- CFTC — сайт не открылся с этого ПК (DNS) → не запрашивается; SEC — нужен контакт владельца в
  User-Agent → не запрашивается (requires_owner_action).

Запрос возможен только через `Fetcher` (Source Policy, хосты, суточные лимиты). Ссылка записи, указывающая на
чужой хост, отбрасывается. Записи дедуплицируются по ссылке (или guid); время, когда система впервые увидела
запись, хранится как `known_ms` (время получения ленты), время из ленты — как `published_ms` (как сообщил
источник). Тексты документов не загружаются: только заголовок, дата, категория и ссылка.

Анализ — прозрачная таблица правил по ключевым словам (`RULES`). Результат — наблюдение: класс события,
затронутые классы активов, балл значимости и уровень «потенциального влияния на рынок» (low/medium/high) по
таблице, с указанием сработавших правил. Это не прогноз цен и не торговая рекомендация.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

from corp import sources

AGENT = "intelligence.news_analyst"
METHOD = "news-rules-1"
NOTE = ("классификация заголовков по таблице ключевых слов; уровень влияния — оценка значимости по правилам, "
        "не прогноз цен и не рекомендация; тексты документов не проверялись")


@dataclass(frozen=True)
class Feed:
    key: str
    source: str                 # ключ corp/sources.py
    url: str | None
    title: str
    note: str = ""


FEEDS: tuple[Feed, ...] = (
    Feed("fed_press_all", "fed_board", "https://www.federalreserve.gov/feeds/press_all.xml",
         "Federal Reserve Board — press releases (all)"),
    Feed("eia_press", "eia_press", "https://www.eia.gov/rss/press_rss.xml", "EIA — press releases"),
    Feed("eia_today", "eia_press", "https://www.eia.gov/rss/todayinenergy.xml", "EIA — Today in Energy"),
    Feed("ecb_press", "ecb_press", "https://www.ecb.europa.eu/rss/press.html", "ECB — press, speeches, statements"),
    Feed("treasury_press", "treasury_press", None, "U.S. Treasury — press releases",
         "официальной RSS-ленты нет (только подписка по e-mail)"),
    Feed("cftc_press", "cftc", "https://www.cftc.gov/RSS/RSSGP/rssgp.xml", "CFTC — general press releases",
         "адрес ленты не проверен: www.cftc.gov не разрешился с этого ПК 2026-12-08"),
    Feed("sec_press", "sec", "https://www.sec.gov/news/pressreleases.rss", "SEC — press releases",
         "SEC требует контакт владельца в User-Agent — без согласия владельца не запрашивается"),
)

#: классы событий
CLASSES = {"monetary_policy": "денежно-кредитная политика", "inflation_labor": "инфляция и рынок труда",
           "energy": "энергетика", "regulation_enforcement": "регулирование и надзор",
           "treasury_debt": "госдолг и казначейство", "other": "прочее"}
ASSET_CLASSES = ("crypto", "metals", "energy", "equities", "fx", "rates")
TIERS = ("low", "medium", "high")
TIER_POINTS = {"low": 20, "medium": 45, "high": 70}

#: Таблица правил: (id, класс, ключевые слова, классы активов, уровень). Порядок = приоритет класса.
#: Ключевое слово сопоставляется с начала слова; «*» в конце — допускается любое окончание (supervis* →
#: supervision), без «*» — слово или фраза целиком.
RULES: tuple[tuple, ...] = (
    ("mp.decision", "monetary_policy",
     ("fomc statement", "federal open market committee", "federal funds rate", "monetary policy decision*",
      "monetary policy statement", "key ecb interest rates", "interest rate decision*", "policy rate*"),
     ("rates", "fx", "equities", "crypto", "metals"), "high"),
    ("mp.communication", "monetary_policy",
     ("fomc", "minutes", "monetary policy", "beige book", "discount rate", "balance sheet", "quantitative",
      "asset purchase*", "summary of economic projections"),
     ("rates", "fx", "equities"), "medium"),
    ("data.inflation", "inflation_labor",
     ("consumer price index", "cpi", "inflation", "producer price index", "pce price*", "hicp"),
     ("rates", "fx", "equities", "metals"), "high"),
    ("data.labor", "inflation_labor",
     ("employment situation", "nonfarm payroll*", "payroll*", "unemployment", "jobless", "labor market",
      "labour market", "wage*"),
     ("rates", "fx", "equities"), "medium"),
    ("reg.crypto", "regulation_enforcement",
     ("crypto*", "digital asset*", "stablecoin*", "bitcoin", "ether", "ethereum", "tokeniz*", "blockchain",
      "virtual currenc*", "distributed ledger", "digital euro", "cbdc", "central bank digital currenc*"),
     ("crypto",), "high"),
    ("reg.enforcement", "regulation_enforcement",
     ("enforcement", "penalt*", "cease and desist", "civil money", "fine", "fined", "charges", "charged",
      "settles", "settled with", "settlement with", "fraud*", "termination of", "sanction*"),
     ("equities",), "low"),
    ("reg.banking", "regulation_enforcement",
     ("supervis*", "capital requirement*", "stress test*", "bank holding", "liquidity", "basel", "deposit insurance",
      "application by", "approval of application", "final rule", "proposed rule", "rule*", "regulat*"),
     ("equities", "rates"), "low"),
    ("treasury.debt", "treasury_debt",
     ("treasury bill*", "treasury note*", "treasury bond*", "auction*", "refunding", "debt limit", "debt ceiling",
      "federal debt", "borrowing estimate*", "deficit", "ofac"),
     ("rates", "fx"), "medium"),
    ("energy.outlook", "energy",
     ("short-term energy outlook", "steo", "storage forecast", "winter fuel*", "energy outlook"),
     ("energy",), "medium"),
    ("energy.market", "energy",
     ("crude", "petroleum", "oil", "gasoline", "diesel", "natural gas", "lng", "opec", "refiner*", "propane",
      "heating oil", "coal", "electricity", "power generation", "renewable*", "solar", "wind"),
     ("energy",), "low"),
)
#: дополнительные классы активов по словам (без смены класса события)
ASSET_WORDS = {"crypto": ("crypto*", "bitcoin", "stablecoin*", "digital asset*", "tokeniz*"),
               "metals": ("gold", "silver", "precious metal*", "copper"),
               "energy": ("oil", "crude", "natural gas", "gasoline", "energy"),
               "fx": ("exchange rate*", "dollar", "swap line*", "foreign exchange", "currenc*"),
               "rates": ("interest rate*", "yield*", "treasury", "bond*")}
#: модификаторы уровня: (id, слова, сдвиг уровня)
MODIFIERS = (("mod.speech", ("speech", "remarks", "testimony", "interview", "panel", "keynote", "lecture"), -1),
             ("mod.blog", ("blog", "explainer", "podcast"), -1))
#: модификаторы по адресу записи (у ЕЦБ речи лежат в /press/key/, а в заголовке слова «speech» нет)
URL_MODIFIERS = (("mod.speech_url", ("/press/key/",), -1),)
#: заголовок по умолчанию по источнику, если ни одно правило не сработало
SOURCE_DEFAULT = {"eia_press": ("src.eia_default", "energy", ("energy",)),
                  "fed_board": ("src.fed_default", "regulation_enforcement", ("rates",)),
                  "ecb_press": ("src.ecb_default", "monetary_policy", ("fx", "rates"))}


def _rx(word: str) -> re.Pattern:
    if word.endswith("*"):
        return re.compile(r"\b" + re.escape(word[:-1]))
    return re.compile(r"\b" + re.escape(word) + r"\b")


_RULES_RX = [(rid, cls, [(w, _rx(w)) for w in words], assets, tier) for rid, cls, words, assets, tier in RULES]
_ASSET_RX = {a: [_rx(w) for w in ws] for a, ws in ASSET_WORDS.items()}
_MOD_RX = [(mid, [(w, _rx(w)) for w in ws], shift) for mid, ws, shift in MODIFIERS]


def _shift(tier: str, n: int) -> str:
    return TIERS[max(0, min(len(TIERS) - 1, TIERS.index(tier) + n))]


def classify(title: str, *, source: str | None = None, category: str | None = None, url: str | None = None) -> dict:
    """Класс события, классы активов, балл и уровень потенциального влияния — по таблице правил.

    Возвращает также сработавшие правила и слова: результат объясним и воспроизводим."""
    text = f"{title} {category or ''}".lower()
    fired = []
    for rid, cls, words, assets, tier in _RULES_RX:
        hit = [w for w, rx in words if rx.search(text)]
        if hit:
            fired.append({"rule": rid, "class": cls, "tier": tier, "matched": hit[:5], "assets": list(assets)})
    if fired:
        primary = fired[0]
        event_class = primary["class"]
        tier = max((f["tier"] for f in fired), key=TIERS.index)
        assets = {a for f in fired for a in f["assets"]}
    else:
        rid, event_class, assets_t = SOURCE_DEFAULT.get(source or "", ("default.other", "other", ()))
        primary = {"rule": rid, "class": event_class, "tier": "low", "matched": [], "assets": list(assets_t)}
        fired = [primary]
        tier, assets = "low", set(assets_t)
    for a, rxs in _ASSET_RX.items():
        if any(rx.search(text) for rx in rxs):
            assets.add(a)
    mods = []
    for mid, words, shift in _MOD_RX:
        hit = [w for w, rx in words if rx.search(text)]
        if hit:
            mods.append({"rule": mid, "matched": hit[:3], "shift": shift})
            tier = _shift(tier, shift)
    for mid, parts, shift in URL_MODIFIERS:
        if url and any(x in url for x in parts) and not any(m["shift"] < 0 for m in mods):
            mods.append({"rule": mid, "matched": list(parts), "shift": shift})
            tier = _shift(tier, shift)
    score = TIER_POINTS[tier] + 8 * (len([f for f in fired if f["rule"] != primary["rule"]]))
    if "crypto" in assets:
        score += 10
    score = max(0, min(100, score))
    return {"event_class": event_class, "event_class_ru": CLASSES[event_class],
            "asset_classes": [a for a in ASSET_CLASSES if a in assets], "relevance": score,
            "impact_tier": tier, "rule": primary["rule"], "rules_fired": [f["rule"] for f in fired],
            "matched": {f["rule"]: f["matched"] for f in fired if f["matched"]},
            "modifiers": mods, "method": METHOD}


# ------------------------------------------------------------------ разбор лент
_ATOM = "{http://www.w3.org/2005/Atom}"


def _norm_url(link: str, base: str) -> str:
    link = (link or "").strip()
    if not link:
        return ""
    u = urlsplit(urljoin(base, link))
    scheme = "https" if u.scheme in ("http", "https") else u.scheme
    path = re.sub(r"/{2,}", "/", u.path)
    return urlunsplit((scheme, u.netloc.lower(), path, u.query, ""))


def _ts(value: str | None) -> int | None:
    if not value:
        return None
    v = value.strip()
    try:
        return int(parsedate_to_datetime(v).astimezone(timezone.utc).timestamp() * 1000)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if d.tzinfo is None:
            return None                              # время без пояса — не угадываем
        return int(d.timestamp() * 1000)
    except ValueError:
        return None


def parse_feed(raw: bytes, *, base_url: str) -> list[dict]:
    """RSS 2.0 / Atom → [{title, url, guid, published_ms, category}]. Записи без заголовка или ссылки пропускаются."""
    root = ET.fromstring(raw.lstrip(b"\xef\xbb\xbf").lstrip())
    out = []
    items = list(root.iter("item"))
    if items:
        for it in items:
            title = re.sub(r"\s+", " ", (it.findtext("title") or "")).strip()
            guid = (it.findtext("guid") or "").strip()
            link = (it.findtext("link") or "").strip() or (guid if guid.startswith("http") else "")
            cats = [c.text.strip() for c in it.findall("category") if c.text and c.text.strip()]
            out.append({"title": title, "url": _norm_url(link, base_url), "guid": guid,
                        "published_ms": _ts(it.findtext("pubDate") or it.findtext(
                            "{http://purl.org/dc/elements/1.1/}date")),
                        "category": "; ".join(cats)[:200]})
    else:
        for it in root.iter(_ATOM + "entry"):
            title = re.sub(r"\s+", " ", (it.findtext(_ATOM + "title") or "")).strip()
            link = ""
            for ln in it.findall(_ATOM + "link"):
                if ln.get("rel", "alternate") == "alternate" and ln.get("href"):
                    link = ln.get("href")
                    break
            cats = [c.get("term", "") for c in it.findall(_ATOM + "category") if c.get("term")]
            out.append({"title": title, "url": _norm_url(link, base_url), "guid": (it.findtext(_ATOM + "id") or ""),
                        "published_ms": _ts(it.findtext(_ATOM + "published") or it.findtext(_ATOM + "updated")),
                        "category": "; ".join(cats)[:200]})
    return [x for x in out if x["title"] and x["url"]]


def item_id(url: str, guid: str = "") -> str:
    return "nw_" + hashlib.sha256((url or guid).encode()).hexdigest()[:20]


# ------------------------------------------------------------------ хранилище
_SCHEMA = """
CREATE TABLE IF NOT EXISTS news_items (
    item_id TEXT PRIMARY KEY, feed TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
    guid TEXT, category TEXT, published_ms INTEGER, known_ms INTEGER NOT NULL, attribution TEXT NOT NULL,
    analysis TEXT NOT NULL, event_class TEXT NOT NULL, impact_tier TEXT NOT NULL, relevance INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_news_known ON news_items(known_ms);
CREATE TABLE IF NOT EXISTS news_fetches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, feed TEXT NOT NULL, source TEXT NOT NULL, url TEXT, ts_ms INTEGER NOT NULL,
    status TEXT NOT NULL, items_seen INTEGER NOT NULL DEFAULT 0, new_items INTEGER NOT NULL DEFAULT 0, reason TEXT
);
"""


class NewsStore:
    """SQLite с записями лент. Одно соединение на все потоки — каждое обращение под блокировкой."""

    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        if path != ":memory:":
            self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(_SCHEMA)

    def add(self, *, feed: str, source: str, item: dict, known_ms: int, attribution: str, analysis: dict) -> bool:
        """True — новая запись; повтор той же ссылки не создаёт дубля и не меняет known_ms."""
        with self._lock:
            cur = self._con.execute(
                "INSERT OR IGNORE INTO news_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item_id(item["url"], item.get("guid", "")), feed, source, item["title"][:500], item["url"],
                 item.get("guid") or None, item.get("category") or None, item.get("published_ms"), int(known_ms),
                 attribution, json.dumps(analysis, ensure_ascii=False), analysis["event_class"],
                 analysis["impact_tier"], int(analysis["relevance"])))
        return cur.rowcount == 1

    def log_fetch(self, *, feed: str, source: str, url: str | None, ts_ms: int, status: str, items_seen: int = 0,
                  new_items: int = 0, reason: str | None = None) -> None:
        with self._lock:
            self._con.execute("INSERT INTO news_fetches(feed, source, url, ts_ms, status, items_seen, new_items, "
                              "reason) VALUES (?,?,?,?,?,?,?,?)", (feed, source, url, int(ts_ms), status,
                                                                   int(items_seen), int(new_items),
                                                                   (reason or "")[:200] or None))

    def items(self, *, since_ms: int | None = None, limit: int = 50, min_tier: str = "low") -> list[dict]:
        tiers = TIERS[TIERS.index(min_tier):]
        sql = (f"SELECT * FROM news_items WHERE impact_tier IN ({','.join('?' * len(tiers))})"
               + (" AND known_ms >= ?" if since_ms is not None else "")
               + " ORDER BY COALESCE(published_ms, known_ms) DESC LIMIT ?")
        args = [*tiers] + ([int(since_ms)] if since_ms is not None else []) + [int(limit)]
        with self._lock:
            rows = [dict(r) for r in self._con.execute(sql, args)]
        for r in rows:
            r["analysis"] = json.loads(r["analysis"])
        return rows

    def last_fetches(self) -> dict:
        """Последняя попытка и последняя удачная загрузка по каждой ленте."""
        with self._lock:
            rows = [dict(r) for r in self._con.execute("SELECT * FROM news_fetches ORDER BY id")]
        out: dict = {}
        for r in rows:
            d = out.setdefault(r["feed"], {"last": None, "last_ok_ms": None})
            d["last"] = r
            if r["status"] == "ok":
                d["last_ok_ms"] = r["ts_ms"]
        return out

    def count(self) -> int:
        with self._lock:
            return int(self._con.execute("SELECT COUNT(*) FROM news_items").fetchone()[0])


# ------------------------------------------------------------------ сбор и анализ
def feed_status() -> list[dict]:
    out = []
    for f in FEEDS:
        s = sources.SOURCES.get(f.source)
        ok = bool(f.url) and sources.allowed(f.source, "collect", f.url)
        out.append({"feed": f.key, "title": f.title, "source": f.source, "url": f.url,
                    "status": s.status if s else "не описан", "fetched": ok,
                    "terms": list(s.terms) if s else [], "reason": None if ok else (f.note or (s.note if s else
                                                                                                "источник не описан"))})
    return out


def collect(fetcher, store: NewsStore, *, feeds: tuple = FEEDS, now_ms: int | None = None,
            max_items_per_feed: int = 50) -> dict:
    """Опросить разрешённые ленты (по одному запросу на ленту). Отказ ленты — пометка, а не исключение.

    Неразрешённый источник или адрес вне хостов источника не запрашивается (Source Policy)."""
    from corp.http import FetchError, QuotaExceeded, TemporaryFetchError
    report, new_total, seen_total = [], 0, 0
    for f in feeds:
        s = sources.SOURCES.get(f.source)
        if not f.url or not sources.allowed(f.source, "collect", f.url):
            reason = f.note or (s.note if s else "источник не описан")
            report.append({"feed": f.key, "source": f.source, "status": "skipped",
                           "policy_status": s.status if s else "не описан", "reason": reason})
            continue
        try:
            resp = fetcher.fetch(f.source, f.url, attempts=2)
            parsed = parse_feed(resp["body"], base_url=f.url)
        except (TemporaryFetchError, FetchError, QuotaExceeded, sources.SourceDenied, ET.ParseError) as e:
            ts = now_ms if now_ms is not None else int(fetcher.clock() * 1000)
            store.log_fetch(feed=f.key, source=f.source, url=f.url, ts_ms=ts, status="unavailable",
                            reason=f"{type(e).__name__}: {e}")
            report.append({"feed": f.key, "source": f.source, "status": "unavailable",
                           "reason": f"{type(e).__name__}: {str(e)[:150]}"})
            continue
        known = resp["fetched_ms"]
        new = foreign = 0
        for it in parsed[:max_items_per_feed]:
            if not any(it["url"] == h or it["url"].startswith(h + "/") for h in s.hosts):
                foreign += 1                                  # ссылка на чужой хост — запись не принимается
                continue
            a = classify(it["title"], source=f.source, category=it.get("category"), url=it["url"])
            new += store.add(feed=f.key, source=f.source, item=it, known_ms=known, attribution=s.attribution,
                             analysis=a)
        seen_total += len(parsed)
        new_total += new
        store.log_fetch(feed=f.key, source=f.source, url=f.url, ts_ms=known, status="ok", items_seen=len(parsed),
                        new_items=new)
        report.append({"feed": f.key, "source": f.source, "status": "ok", "url": f.url, "fetched_ms": known,
                       "items_seen": len(parsed), "new_items": new, "foreign_links_dropped": foreign,
                       "attribution": s.attribution})
    return {"feeds": report, "items_seen": seen_total, "new_items": new_total, "method": METHOD}


def _fmt(ms) -> str:
    if ms is None:
        return "дата не указана"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def observation(row: dict) -> str:
    a = row["analysis"]
    assets = ", ".join(a["asset_classes"]) or "не определены"
    return (f"{_fmt(row.get('published_ms'))} · {row['source']} · «{row['title']}» — {a['event_class_ru']}; "
            f"классы активов: {assets}; потенциальная значимость по таблице: {a['impact_tier']} "
            f"(правило {a['rule']}, балл {a['relevance']})")


def digest(store: NewsStore, now_ms: int, *, hours: int = 72, limit: int = 8, min_tier: str = "medium",
           calendar_store=None) -> dict:
    """Сводка для отчёта владельцу и для Директора: значимые записи за окно и ближайшие публикации BLS/FOMC."""
    since = int(now_ms) - hours * 3_600_000
    rows = store.items(since_ms=since, limit=limit, min_tier=min_tier)
    by_class: dict = {}
    for r in store.items(since_ms=since, limit=500):
        by_class[r["event_class"]] = by_class.get(r["event_class"], 0) + 1
    upcoming = []
    if calendar_store is not None:
        cal = calendar_store.calendar(int(now_ms), 7 * 86_400_000)
        upcoming = [{"title": e["title"], "source": e["source"], "kind": e["kind"], "scheduled_ms": e["scheduled_ms"],
                     "time_basis": e["time_basis"]} for e in cal["upcoming"]]
    fetches = store.last_fetches()
    return {"window_hours": hours, "items": [{k: r[k] for k in ("item_id", "source", "title", "url", "published_ms",
                                                                 "known_ms", "attribution")}
                                             | {"analysis": r["analysis"], "observation": observation(r)}
                                             for r in rows],
            "counts_by_class": by_class, "upcoming_releases": upcoming,
            "feeds_last_ok_ms": {k: v["last_ok_ms"] for k, v in fetches.items()},
            "feeds_last_status": {k: v["last"]["status"] for k, v in fetches.items() if v["last"]},
            "note": NOTE}


class NewsAnalyst:
    """Новостной аналитик: ленты → дедупликация → правила → наблюдения. Без LLM, без сети вне Source Policy."""

    def __init__(self, fetcher, store: NewsStore, *, calendar_store=None, clock=None):
        self.fetcher, self.store, self.calendar_store = fetcher, store, calendar_store
        self.clock = clock or fetcher.clock

    def run(self, *, as_of_ms: int | None = None, refresh_bls_calendar: bool = False, hours: int = 72) -> dict:
        now = int(as_of_ms if as_of_ms is not None else self.clock() * 1000)
        rep = collect(self.fetcher, self.store, now_ms=now)
        bls_cal = None
        if refresh_bls_calendar and self.calendar_store is not None:
            from corp.collectors import bls
            from corp.http import FetchError, QuotaExceeded, TemporaryFetchError
            try:
                bls_cal = bls.collect_calendar(self.fetcher, self.calendar_store)
            except (TemporaryFetchError, FetchError, QuotaExceeded, sources.SourceDenied) as e:
                bls_cal = {"status": "unavailable", "reason": str(e)[:200]}
        dg = digest(self.store, now, hours=hours, calendar_store=self.calendar_store)
        ok = [f for f in rep["feeds"] if f["status"] == "ok"]
        down = [f for f in rep["feeds"] if f["status"] == "unavailable"]
        skipped = [f for f in rep["feeds"] if f["status"] == "skipped"]
        status = "ok" if ok and not down else ("partial" if ok else "unavailable")
        lines = [f"Новостной аналитик · данные на {_fmt(now)} · лент опрошено {len(ok)}, недоступно {len(down)}, "
                 f"не опрашивались {len(skipped)}"]
        lines += [f"• {i['observation']}" for i in dg["items"]] or ["• значимых записей (medium/high) за окно нет"]
        if dg["upcoming_releases"]:
            lines += ["Ближайшие публикации (календарь):"] + [
                f"• {_fmt(e['scheduled_ms'])[:10] if e['time_basis'] == 'date_only' else _fmt(e['scheduled_ms'])}"
                f" — {e['title']} ({e['source']})" for e in dg["upcoming_releases"][:6]]
        lines.append(NOTE)
        return {"agent": AGENT, "status": status, "as_of_ms": now, "collect": rep, "digest": dg,
                "bls_calendar": bls_cal, "feeds_policy": feed_status(), "text": "\n".join(lines),
                "trading_permission": "none", "method": METHOD,
                "missing": [{"input": f["feed"], "reason": f["reason"]} for f in down + skipped]}


def analyst_for(runtime) -> NewsAnalyst:
    """Новостной аналитик для Runtime (создаётся один раз; база — news.db в CORP_DATA_DIR или в памяти)."""
    na = getattr(runtime, "news", None)
    if isinstance(na, NewsAnalyst):
        return na
    path = os.path.join(runtime.data_dir, "news.db") if getattr(runtime, "data_dir", None) else ":memory:"
    na = NewsAnalyst(runtime.fetcher, NewsStore(path), calendar_store=runtime.store, clock=runtime.clock)
    runtime.news = na
    return na


def make_handler(runtime):
    """Обработчик оркестратора для агента intelligence.news_analyst."""
    def h_news(ctx):
        na = analyst_for(runtime)
        out = na.run(as_of_ms=ctx.input.get("as_of_ms"),
                     refresh_bls_calendar=bool(ctx.input.get("refresh_bls_calendar")),
                     hours=int(ctx.input.get("hours") or 72))
        ctx.provenance = [{"source": f["source"], "url": f.get("url"), "fetched_ms": f.get("fetched_ms")}
                          for f in out["collect"]["feeds"] if f["status"] == "ok"]
        ctx.limitations = [NOTE] + [f"{m['input']}: {m['reason']}" for m in out["missing"]]
        ctx.confidence = out["status"]
        for i in out["digest"]["items"][:5]:
            if i["analysis"]["impact_tier"] == "high":
                ctx.emit("data.changed", payload={"kind": "news", "item_id": i["item_id"], "source": i["source"],
                                                  "title": i["title"][:200], "url": i["url"],
                                                  "event_class": i["analysis"]["event_class"],
                                                  "impact_tier": "high", "rule": i["analysis"]["rule"]})
        return out
    return h_news
