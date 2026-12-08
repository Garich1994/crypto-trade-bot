"""News Analyst: официальные ленты (без сети: фикстуры в формате реальных лент ФРС, EIA, ЕЦБ)."""
from __future__ import annotations

import unittest
import urllib.error
from dataclasses import replace
from datetime import datetime, timezone

from corp import news, sources
from corp.http import Fetcher
from corp.orchestrator import TaskSpec
from corp.registry import CATALOG, AgentRegistry
from corp.runtime import Runtime
from tests.corp_fixtures import Clock

FED = (b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8" ?><rss version="2.0"><channel>'
       b'<title>FRB: Press Release - All Releases</title><link><![CDATA[https://www.federalreserve.gov/feeds/feeds.htm]]></link>'
       b'<item><title><![CDATA[Federal Reserve issues FOMC statement]]></title>'
       b'<link><![CDATA[https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm]]></link>'
       b'<guid><![CDATA[https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm]]></guid>'
       b'<pubDate><![CDATA[Wed, 28 Oct 2026 18:00:00 GMT]]></pubDate><category><![CDATA[Monetary Policy]]></category></item>'
       b'<item><title><![CDATA[Agencies issue statement on crypto-asset safekeeping by banks]]></title>'
       b'<link><![CDATA[https://www.federalreserve.gov/newsevents/pressreleases/bcreg20261120a.htm]]></link>'
       b'<pubDate><![CDATA[Fri, 20 Nov 2026 15:00:00 GMT]]></pubDate></item>'
       b'<item><title>Federal Reserve issues FOMC statement</title>'                      # дубль ссылки
       b'<link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm</link></item>'
       b'<item><title>Mirror of a release on another site</title>'                        # чужой хост
       b'<link>https://example.com/fed-copy.htm</link></item>'
       b'</channel></rss>')
EIA_PRESS = ('<?xml version="1.0" encoding="ISO-8859-1" ?>\n<?xml-stylesheet href="/rss/rss.xsl" type="text/xsl"?>'
             '<rss version="2.0"><channel><title>EIA: Press Releases</title><link>http://www.eia.gov/pressroom/</link>'
             '<item><title>EIA raises November natural gas storage forecast after warm start to month</title>'
             '<link>/pressroom/releases/press594.php</link><pubDate>Tue, 10 Nov 2026 12:00:00 EST</pubDate></item>'
             '<item><title>Caf\xe9 statistics workshop</title><link>http://www.eia.gov/pressroom/releases/press590.php</link>'
             '<pubDate>################### EST</pubDate></item>'
             '</channel></rss>').encode("iso-8859-1")
EIA_TODAY = (b'<?xml version="1.0" encoding="ISO-8859-1" ?><rss version="2.0"><channel><title>Today in Energy</title>'
             b'<item><title>Natural gas generation set summer record as renewables gained market share</title>'
             b'<link>https://www.eia.gov/todayinenergy/detail.php?id=68564</link>'
             b'<pubDate>Thu, 3 Dec 2026  09:00:00 EST</pubDate></item></channel></rss>')
ECB = ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
       '<title>ECB - European Central Bank</title><link>https://www.ecb.europa.eu/</link>'
       '<item><title>Monetary policy decisions</title>'
       '<link>https://www.ecb.europa.eu//press/pr/date/2026/html/ecb.mp261029~abc.en.html</link>'
       '<pubDate>Thu, 29 Oct 2026 14:15:00 +0100</pubDate></item>'
       '<item><title>Boris Vujčić: The AI opportunity for the euro area and the ECB</title>'
       '<link>https://www.ecb.europa.eu//press/key/date/2026/html/ecb.sp261204~b7c.en.html</link>'
       '<pubDate>Fri, 04 Dec 2026 09:15:00 +0100</pubDate></item></channel></rss>').encode("utf-8")
ATOM = (b'<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>X</title>'
        b'<entry><title>Treasury bill auction results</title><id>urn:x:1</id>'
        b'<link rel="alternate" href="https://home.treasury.gov/news/press-releases/x1"/>'
        b'<updated>2026-12-01T15:00:00Z</updated><category term="Debt"/></entry>'
        b'<entry><title>No time zone</title><id>urn:x:2</id><link href="https://home.treasury.gov/x2"/>'
        b'<updated>2026-12-01T15:00:00</updated></entry></feed>')


class FakeFeeds:
    def __init__(self, fail: dict | None = None):
        self.calls: list[str] = []
        self.fail = dict(fail or {})
        self.bodies = {"federalreserve.gov/feeds/press_all.xml": FED, "eia.gov/rss/press_rss.xml": EIA_PRESS,
                       "eia.gov/rss/todayinenergy.xml": EIA_TODAY, "ecb.europa.eu/rss/press.html": ECB}

    def __call__(self, req, timeout):
        url = req.full_url
        self.calls.append(url)
        assert "@" not in str(req.headers), "в заголовках не должно быть контактов"
        for key, codes in self.fail.items():
            if key in url and codes:
                raise urllib.error.HTTPError(url, codes.pop(0), "err", {}, None)
        for key, body in self.bodies.items():
            if key in url:
                return 200, {}, body
        raise AssertionError(f"запрос к неожиданному адресу {url}")


def mk(fail=None):
    clock = Clock()
    net = FakeFeeds(fail)
    return Fetcher(clock=clock, sleep=lambda s: None, opener=net), news.NewsStore(), net, clock


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


class Parsing(unittest.TestCase):
    def test_rss_cdata_bom_and_dates(self):
        items = news.parse_feed(FED, base_url="https://www.federalreserve.gov/feeds/press_all.xml")
        self.assertEqual(items[0]["title"], "Federal Reserve issues FOMC statement")
        self.assertEqual(items[0]["published_ms"], ms(2026, 10, 28, 18))
        self.assertEqual(items[0]["category"], "Monetary Policy")
        self.assertIsNone(items[2]["published_ms"])

    def test_eia_relative_http_links_and_bad_dates(self):
        items = news.parse_feed(EIA_PRESS, base_url="https://www.eia.gov/rss/press_rss.xml")
        self.assertEqual(items[0]["url"], "https://www.eia.gov/pressroom/releases/press594.php")
        self.assertEqual(items[0]["published_ms"], ms(2026, 11, 10, 17))              # 12:00 EST = 17:00 UTC
        self.assertEqual(items[1]["url"], "https://www.eia.gov/pressroom/releases/press590.php")
        self.assertIsNone(items[1]["published_ms"])                                   # «###» — без даты, не 0
        self.assertIn("Café", items[1]["title"])

    def test_ecb_double_slash_and_atom(self):
        items = news.parse_feed(ECB, base_url="https://www.ecb.europa.eu/rss/press.html")
        self.assertTrue(items[0]["url"].startswith("https://www.ecb.europa.eu/press/pr/"))
        atom = news.parse_feed(ATOM, base_url="https://home.treasury.gov/")
        self.assertEqual(atom[0]["published_ms"], ms(2026, 12, 1, 15))
        self.assertEqual(atom[0]["category"], "Debt")
        self.assertIsNone(atom[1]["published_ms"])                                    # время без пояса не угадывается


class CollectAndDedupe(unittest.TestCase):
    def test_dedupe_and_known_time(self):
        f, st, net, clock = mk()
        rep = news.collect(f, st)
        by = {r["feed"]: r for r in rep["feeds"]}
        self.assertEqual(by["fed_press_all"]["status"], "ok")
        self.assertEqual(by["fed_press_all"]["new_items"], 2)                 # дубль ссылки и чужой хост — нет
        self.assertEqual(by["fed_press_all"]["foreign_links_dropped"], 1)
        n = st.count()
        self.assertEqual(n, 2 + 2 + 1 + 2)
        first_known = {r["item_id"]: r["known_ms"] for r in st.items(limit=100)}
        clock.advance(3600)
        rep2 = news.collect(f, st)
        self.assertEqual(rep2["new_items"], 0)
        self.assertEqual(st.count(), n)
        self.assertEqual({r["item_id"]: r["known_ms"] for r in st.items(limit=100)}, first_known)
        self.assertTrue(all(r["url"].startswith(("https://www.federalreserve.gov/", "https://www.eia.gov/",
                                                 "https://www.ecb.europa.eu/")) for r in st.items(limit=100)))

    def test_feed_failure_is_marked_not_raised(self):
        f, st, net, clock = mk(fail={"ecb.europa.eu": [503, 503]})
        rep = news.collect(f, st)
        by = {r["feed"]: r for r in rep["feeds"]}
        self.assertEqual(by["ecb_press"]["status"], "unavailable")
        self.assertEqual(by["fed_press_all"]["status"], "ok")
        self.assertEqual(st.last_fetches()["ecb_press"]["last"]["status"], "unavailable")
        self.assertEqual(len([u for u in net.calls if "ecb" in u]), 2)                # 2 попытки, не бесконечно


class Policy(unittest.TestCase):
    def test_unapproved_sources_never_requested(self):
        f, st, net, clock = mk()
        rep = news.collect(f, st)
        by = {r["feed"]: r for r in rep["feeds"]}
        for k, pol in (("sec_press", "requires_owner_action"), ("cftc_press", "unconfirmed"),
                       ("treasury_press", "unavailable")):
            self.assertEqual(by[k]["status"], "skipped")
            self.assertEqual(by[k]["policy_status"], pol)
        hosts = {u.split("/")[2] for u in net.calls}
        self.assertEqual(hosts, {"www.federalreserve.gov", "www.eia.gov", "www.ecb.europa.eu"})
        with self.assertRaises(sources.SourceDenied):
            f.fetch("sec", "https://www.sec.gov/news/pressreleases.rss")
        with self.assertRaises(sources.SourceDenied):
            f.fetch("treasury_press", "https://home.treasury.gov/news/press-releases")

    def test_foreign_host_for_approved_source_refused(self):
        f, st, net, clock = mk()
        bad = (news.Feed("x", "eia_press", "https://eia.example.org/rss.xml", "подмена хоста"),
               news.Feed("y", "fed_board", "http://www.federalreserve.gov/feeds/press_all.xml", "не https"))
        rep = news.collect(f, st, feeds=bad)
        self.assertTrue(all(r["status"] == "skipped" for r in rep["feeds"]))
        self.assertEqual(net.calls, [])

    def test_source_keys_unique_in_file(self):
        """Дубль ключа в кортеже SOURCES молча перезаписал бы запись (dict) — проверяем текст файла."""
        import ast
        import pathlib
        tree = ast.parse(pathlib.Path(sources.__file__).read_text(encoding="utf-8"))
        keys = [n.args[0].value for n in ast.walk(tree) if isinstance(n, ast.Call)
                and getattr(n.func, "id", None) == "OfficialSource" and n.args and isinstance(n.args[0], ast.Constant)]
        self.assertEqual(len(keys), len(set(keys)), sorted(k for k in keys if keys.count(k) > 1))
        for k in ("eia_press", "ecb_press", "treasury_press"):
            self.assertIn(k, keys)

    def test_source_entries(self):
        for k in ("eia_press", "ecb_press"):
            s = sources.SOURCES[k]
            self.assertEqual(s.status, "approved")
            self.assertTrue(s.terms and s.attribution and s.limits.get("requests_per_day"))
        self.assertEqual(sources.SOURCES["treasury_press"].status, "unavailable")
        self.assertFalse(sources.allowed("treasury_press", "collect"))
        st = {r["feed"]: r for r in news.feed_status()}
        self.assertTrue(st["fed_press_all"]["fetched"] and not st["sec_press"]["fetched"])


class Classification(unittest.TestCase):
    def test_table_rules(self):
        c = news.classify("Federal Reserve issues FOMC statement", source="fed_board")
        self.assertEqual((c["event_class"], c["impact_tier"], c["rule"]), ("monetary_policy", "high", "mp.decision"))
        c = news.classify("Agencies issue statement on crypto-asset safekeeping by banks", source="fed_board")
        self.assertEqual(c["event_class"], "regulation_enforcement")
        self.assertIn("crypto", c["asset_classes"])
        self.assertIn("reg.crypto", c["rules_fired"])
        c = news.classify("EIA raises November natural gas storage forecast", source="eia_press")
        self.assertEqual((c["event_class"], c["rule"]), ("energy", "energy.outlook"))
        self.assertEqual(c["asset_classes"], ["energy"])
        c = news.classify("Consumer Price Index for November 2026")
        self.assertEqual((c["event_class"], c["impact_tier"]), ("inflation_labor", "high"))
        c = news.classify("Treasury bill auction results", source="treasury_press")
        self.assertEqual(c["event_class"], "treasury_debt")

    def test_word_boundaries_defaults_and_modifiers(self):
        c = news.classify("Federal Reserve Board finalizes guidance", source="fed_board")   # «fine» не в «finalizes»
        self.assertNotIn("reg.enforcement", c["rules_fired"])
        c = news.classify("Annual statistics workshop", source="eia_press")
        self.assertEqual((c["rule"], c["event_class"], c["impact_tier"]), ("src.eia_default", "energy", "low"))
        c = news.classify("Unrelated headline")
        self.assertEqual((c["event_class"], c["rule"]), ("other", "default.other"))
        hi = news.classify("Monetary policy decisions")
        sp = news.classify("Speech by Governor on monetary policy decisions")
        self.assertEqual(hi["impact_tier"], "high")
        self.assertEqual(sp["impact_tier"], "medium")
        self.assertEqual(sp["modifiers"][0]["rule"], "mod.speech")
        url = news.classify("Monetary policy decisions",
                            url="https://www.ecb.europa.eu/press/key/date/2026/html/x.en.html")
        self.assertEqual(url["impact_tier"], "medium")
        self.assertEqual(news.classify("Monetary policy decisions"), hi)                 # детерминированно

    def test_table_is_consistent(self):
        for rid, cls, words, assets, tier in news.RULES:
            self.assertIn(cls, news.CLASSES)
            self.assertIn(tier, news.TIERS)
            self.assertTrue(set(assets) <= set(news.ASSET_CLASSES), rid)
            self.assertTrue(words, rid)
        self.assertEqual(len({r[0] for r in news.RULES}), len(news.RULES))
        for t in ("Federal Reserve issues FOMC statement", "Bitcoin stablecoin crypto tokenization rule"):
            c = news.classify(t)
            self.assertTrue(0 <= c["relevance"] <= 100)


class Handler(unittest.TestCase):
    def _rt(self, fail=None):
        clock = Clock()
        net = FakeFeeds(fail)
        rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net))
        cat = tuple(replace(s, operational_status="active", enabled=True, implementation="corp.news:make_handler",
                            permissions=("data.fetch.public", "data.store", "events.write", "handoff.send"))
                    if s.agent_id == news.AGENT else s for s in CATALOG)
        reg = AgentRegistry(catalog=cat)
        rt.registry = rt.orch.registry = rt.coordinator.registry = reg
        rt.orch.handlers[news.AGENT] = news.make_handler(rt)
        return rt, net

    def test_handler_in_orchestrator(self):
        rt, net = self._rt(fail={"eia.gov/rss/todayinenergy": [404]})
        wf = rt.orch.submit("news_scan", [TaskSpec("news_scan", news.AGENT, max_attempts=1)],
                            owner_user_id=None)["workflow_id"]
        rt.drain(sleep=lambda s: None)
        w = rt.orch.workflow(wf)
        self.assertEqual(w["status"], "succeeded")
        out = rt.orch.result(wf, "news_scan")
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["trading_permission"], "none")
        self.assertTrue(any(m["input"] == "eia_today" for m in out["missing"]))
        self.assertTrue(any("FOMC" in i["title"] for i in out["digest"]["items"]))
        low = out["text"].lower()
        for w_ in ("покупай", "продавай", "входи", "сигнал", "прогноз цены:"):
            self.assertNotIn(w_, low)
        self.assertIn("не прогноз цен", out["text"])
        dg = news.digest(rt.news.store, int(rt.clock() * 1000), hours=72, min_tier="high")
        self.assertTrue(all(i["analysis"]["impact_tier"] == "high" for i in dg["items"]))


if __name__ == "__main__":
    unittest.main()
