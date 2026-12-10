"""Пакет «SEC EDGAR и фундаментальные факторы»: клиент SEC (без сети — подменённый транспорт), выборка «как было
известно», ценовые факторы и оценка (ранговый IC, Newey–West, квинтили с издержками)."""
from __future__ import annotations

import gzip
import io
import json
import math
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from urllib.error import HTTPError

import numpy as np

from strategy_lab import fundamental_factors as F
from strategy_lab import sec_edgar as S
from strategy_lab import validation as V

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")
GOOD_UA = "Example Research admin@example.org"


class FakeResp:
    def __init__(self, body: bytes, status=200, enc=""):
        self._b, self.status = body, status
        self.headers = {"Content-Encoding": enc} if enc else {}

    def read(self, n=-1):
        return self._b


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, req, timeout):
        self.calls.append((req.full_url, dict(req.header_items())))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def http_error(code, title="SEC.gov | Request Rate Threshold Exceeded"):
    body = f"<html><head><title>{title}</title></head></html>".encode()
    return HTTPError("https://www.sec.gov/x", code, "x", {}, io.BytesIO(body))


class UserAgent(unittest.TestCase):
    def test_software_only_and_browser_strings_rejected(self):
        self.assertTrue(S.check_user_agent("CryptoPilot-Research/0.1"))          # именно эта строка получила 403
        self.assertTrue(S.check_user_agent("Mozilla/5.0 (Windows NT 10.0) x@y.com"))
        self.assertTrue(S.check_user_agent("admin@example.org"))                 # контакт без названия
        self.assertTrue(S.check_user_agent(""))
        self.assertEqual(S.check_user_agent(GOOD_UA), [])

    def test_missing_or_bad_file_is_not_configured_and_never_echoes_value(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(S.SecNotConfigured):
                S.load_user_agent(Path(d) / "sec.env")
            p = Path(d) / "sec.env"
            p.write_text("# владелец\nSEC_USER_AGENT=SecretOwnerName/1.0\n", encoding="utf-8")
            with self.assertRaises(S.SecNotConfigured) as cm:
                S.load_user_agent(p)
            self.assertNotIn("SecretOwnerName", str(cm.exception))
            p.write_text(f'SEC_USER_AGENT="{GOOD_UA}"\n', encoding="utf-8")
            self.assertEqual(S.load_user_agent(p), GOOD_UA)

    def test_client_refuses_unconfigured_agent_and_fast_rate(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(S.SecNotConfigured):
                S.SecClient("CryptoPilot-Research/0.1", d, opener=FakeOpener([]))
            with self.assertRaises(ValueError):
                S.SecClient(GOOD_UA, d, opener=FakeOpener([]), max_rps=5)


class Client(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.t = [0.0]
        self.slept = []

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, opener):
        def sleep(s):
            self.slept.append(s)
            self.t[0] += s
        return S.SecClient(GOOD_UA, self.dir, opener=opener, clock=lambda: self.t[0], sleep=sleep)

    def test_cache_gzip_headers_and_rate(self):
        body = json.dumps({"0": {"cik_str": 320193, "ticker": "aapl", "title": "Apple"}}).encode()
        op = FakeOpener([FakeResp(gzip.compress(body), enc="gzip"),
                         FakeResp(b'{"facts": {}}'), FakeResp(b'{"facts": {}}')])
        c = self.client(op)
        self.assertEqual(S.ticker_map(c.company_tickers()), {"AAPL": 320193})
        self.assertEqual(S.ticker_map(c.company_tickers()), {"AAPL": 320193})       # из кэша
        self.assertEqual(len(op.calls), 1)
        url, headers = op.calls[0]
        self.assertTrue(url.startswith("https://www.sec.gov/"))
        self.assertEqual(headers.get("User-agent"), GOOD_UA)
        c.companyfacts(320193)
        c.companyfacts(789019)
        self.assertEqual(len(op.calls), 3)
        self.assertTrue(all(s <= 0.5 + 1e-9 for s in self.slept))
        self.assertGreaterEqual(sum(self.slept), 1.0 - 1e-9)          # 3 запроса подряд → ≥ 2 паузы по 0.5 с
        self.assertTrue((self.dir / "companyfacts-CIK0000320193.json").is_file())
        log = (self.dir / "requests.log").read_text(encoding="utf-8")
        self.assertNotIn("example.org", log)                         # в журнале — только хеш User-Agent

    def test_403_is_final_for_this_agent(self):
        op = FakeOpener([http_error(403)])
        c = self.client(op)
        with self.assertRaises(S.SecBlocked):
            c.company_tickers()
        with self.assertRaises(S.SecBlocked):                          # повтора нет: транспорт не вызывается
            c.companyfacts(320193)
        self.assertEqual(len(op.calls), 1)
        marks = json.loads((self.dir / "BLOCKED.json").read_text(encoding="utf-8"))
        self.assertEqual(marks[0]["code"], 403)
        self.assertIn("Threshold", marks[0]["title"])
        self.assertNotIn("example.org", json.dumps(marks))
        other = S.SecClient("Another Org ops@example.net", self.dir, opener=FakeOpener([]))
        self.assertIsNone(other.blocked())                             # другой (объявленный владельцем) агент

    def test_451_blocks_every_agent_and_404_is_none(self):
        c = self.client(FakeOpener([http_error(404, "Not Found"), http_error(451, "x")]))
        self.assertIsNone(c.companyfacts(1))
        with self.assertRaises(S.SecBlocked):
            c.companyfacts(2)
        self.assertIsNotNone(S.SecClient("Another Org ops@example.net", self.dir, opener=FakeOpener([])).blocked())

    def test_hosts_policy_html_and_daily_cap(self):
        c = self.client(FakeOpener([FakeResp(b"<html>denied</html>")]))
        with self.assertRaises(S.SecPolicyDenied):
            c.get_json("https://example.com/x.json", "x.json")
        with self.assertRaises(S.SecPolicyDenied):
            c.get_json("https://data.sec.gov.evil.test/x.json", "x.json")
        with self.assertRaises(S.SecError):
            c.get_json("https://data.sec.gov/x.json", "x.json")         # HTML вместо JSON
        with self.assertRaises(ValueError):
            c.get_json("https://data.sec.gov/x.json", "../x.json")
        old = os.environ.get("MDE_POLICY_DENY")
        os.environ["MDE_POLICY_DENY"] = "bybit:*,sec:*"
        try:
            with self.assertRaises(S.SecPolicyDenied):
                c.get_json("https://data.sec.gov/y.json", "y.json")
        finally:
            if old is None:
                os.environ.pop("MDE_POLICY_DENY", None)
            else:
                os.environ["MDE_POLICY_DENY"] = old
        capped = S.SecClient(GOOD_UA, self.dir, opener=FakeOpener([]), daily_cap=1)
        with self.assertRaises(S.SecError):
            capped.get_json("https://data.sec.gov/z.json", "z.json")      # один запрос сегодня уже был


def fact(val, end, filed, accn, start=None, form="10-K"):
    e = {"val": val, "end": end, "accn": accn, "form": form, "filed": filed, "fy": 2020, "fp": "FY"}
    if start:
        e["start"] = start
    return e


def facts_doc():
    """Синтетический companyfacts: выручка FY2019 подана 2020-02-01 (100), пересчитана в отчёте 2021-02-01 (90)."""
    return {"facts": {
        "us-gaap": {
            "Revenues": {"units": {"USD": [
                fact(80, "2018-12-31", "2019-02-01", "a-18", "2018-01-01"),
                fact(100, "2019-12-31", "2020-02-01", "a-19", "2019-01-01"),
                fact(90, "2019-12-31", "2021-02-01", "a-20", "2019-01-01"),          # пересчёт прошлого года
                fact(120, "2020-12-31", "2021-02-01", "a-20", "2020-01-01"),
                fact(30, "2020-03-31", "2020-05-01", "q-20", "2020-01-01", "10-Q")]}},  # квартал — не годовой
            "GrossProfit": {"units": {"USD": [fact(40, "2019-12-31", "2020-02-01", "a-19", "2019-01-01")]}},
            "NetIncomeLoss": {"units": {"USD": [fact(10, "2019-12-31", "2020-02-01", "a-19", "2019-01-01")]}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                fact(15, "2019-12-31", "2020-02-01", "a-19", "2019-01-01")]}},
            "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
                fact(5, "2019-12-31", "2020-02-01", "a-19", "2019-01-01")]}},
            "Assets": {"units": {"USD": [fact(200, "2019-12-31", "2020-02-01", "a-19"),
                                         fact(210, "2020-03-31", "2020-05-01", "q-20", form="10-Q")]}},
            "Liabilities": {"units": {"USD": [fact(150, "2020-03-31", "2020-05-01", "q-20", form="10-Q")]}},
            "StockholdersEquity": {"units": {"USD": [fact(50, "2019-12-31", "2020-02-01", "a-19"),
                                                     fact(60, "2020-03-31", "2020-05-01", "q-20", form="10-Q")]}},
        },
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
            fact(10, "2020-01-20", "2020-02-01", "a-19"), fact(10, "2020-04-20", "2020-05-01", "q-20", form="10-Q")]}}},
    }}


class PointInTime(unittest.TestCase):
    def setUp(self):
        self.c = S.company_from_facts(facts_doc())

    def test_first_filed_value_kept_restatement_flagged(self):
        rev = [e for e in self.c["rows"]["revenue"] if e["end"] == date(2019, 12, 31)]
        self.assertEqual(len(rev), 1)
        self.assertEqual(rev[0]["val"], 100)                 # не пересчитанные 90
        self.assertTrue(rev[0]["restated"])
        self.assertEqual(rev[0]["n_reports"], 2)

    def test_not_known_on_filing_day_known_next_day(self):
        self.assertIsNone(S.fundamentals_asof(self.c, date(2020, 2, 1))["net_income"])
        f = S.fundamentals_asof(self.c, date(2020, 2, 2))
        self.assertEqual(f["net_income"], 10)
        self.assertEqual(f["assets_fy"], 200)

    def test_values_as_of_dates(self):
        f = S.fundamentals_asof(self.c, date(2020, 6, 30))
        self.assertEqual(f["revenue"], 100)
        self.assertEqual(f["revenue_prev"], 80)
        self.assertEqual(f["equity"], 60)                    # последний баланс (10-Q)
        self.assertEqual(f["equity_fy"], 50)                 # баланс на конец того же года, что и прибыль
        self.assertEqual(f["liabilities"], 150)
        self.assertEqual(f["fcf"], 10)
        g = S.fundamentals_asof(self.c, date(2021, 3, 1))
        self.assertEqual(g["revenue"], 120)
        self.assertEqual(g["revenue_prev"], 100)             # прошлый год — как первоначально подан, не 90
        self.assertIsNone(S.fundamentals_asof(self.c, date(2022, 6, 30))["net_income"])   # старше 15 месяцев

    def test_factor_values_and_negative_equity(self):
        f = S.fundamentals_asof(self.c, date(2020, 6, 30))
        v = S.factor_values(f, 1000.0)
        self.assertAlmostEqual(v["gp_assets"], 0.2)
        self.assertAlmostEqual(v["roa"], 0.05)
        self.assertAlmostEqual(v["roe"], 0.2)
        self.assertAlmostEqual(v["low_leverage"], -2.5)
        self.assertAlmostEqual(v["rev_growth"], 0.25)
        self.assertAlmostEqual(v["fcf_yield"], 0.01)
        self.assertAlmostEqual(v["book_to_market"], 0.06)
        self.assertAlmostEqual(v["earnings_yield"], 0.01)
        neg = dict(f, equity=-5.0, equity_fy=-5.0)
        w = S.factor_values(neg, 1000.0)
        self.assertIsNone(w["roe"])
        self.assertIsNone(w["low_leverage"])
        self.assertIsNone(w["book_to_market"])

    def test_ambiguous_share_classes_excluded(self):
        doc = {"facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
            fact(7, "2020-01-20", "2020-02-01", "a-19"), fact(3, "2020-01-20", "2020-02-01", "a-19")]}}}}}
        rows = S.share_rows(doc)
        self.assertTrue(rows[0]["ambiguous"])
        self.assertIsNone(S.instant_asof(rows, date(2020, 3, 1)))

    def test_market_cap_split_adjustment_has_no_lookahead(self):
        splits = [(date(2020, 8, 31), 4.0)]
        # акции на 2020-07-20: 1000 шт.; 2020-07-31 нескорректированная цена 400 → в ряду с поправкой на сплит — 100
        self.assertAlmostEqual(S.market_cap(100.0, 1000, "2020-07-20", splits), 400_000.0)
        # после сплита: цена 110 уже на новой базе, акции из отчёта до сплита ×4
        self.assertAlmostEqual(S.market_cap(110.0, 1000, "2020-07-20", splits), 440_000.0)
        self.assertAlmostEqual(S.market_cap(110.0, 4000, "2020-10-20", splits), 440_000.0)
        self.assertIsNone(S.market_cap(110.0, None, None, splits))


class Evaluation(unittest.TestCase):
    def test_rank_ic_and_minimum_cross_section(self):
        f = np.arange(30, dtype=float)
        self.assertAlmostEqual(F.rank_ic(f, f * 2)[0], 1.0)
        self.assertAlmostEqual(F.rank_ic(f, -f)[0], -1.0)
        g = f.copy()
        g[:15] = np.nan
        self.assertIsNone(F.rank_ic(g, f)[0])

    def test_newey_west(self):
        x = np.random.default_rng(3).normal(0.02, 0.1, 400)
        nw = F.newey_west(x)
        self.assertEqual(nw["lags"], F.nw_lags(400))
        self.assertAlmostEqual(nw["t"], x.mean() / (x.std() / math.sqrt(400)), delta=1.0)
        self.assertEqual(F.nw_lags(100, horizon=6), 5)
        ar = np.empty(2000)
        e = np.random.default_rng(4).normal(size=2000)
        ar[0] = e[0]
        for i in range(1, 2000):
            ar[i] = 0.7 * ar[i - 1] + e[i]
        naive = abs(ar.mean()) / (ar.std() / math.sqrt(2000))
        self.assertLess(abs(F.newey_west(ar, lags=20)["t"]), naive)    # автокорреляция → t меньше наивного
        self.assertAlmostEqual(F.p_two_sided(1.959963984540054), 0.05, places=6)

    def test_quintiles_and_costs(self):
        q = F.quintile_of(np.array([5, 1, 3, 2, 4, np.nan, 6, 7, 8, 9, 10], float))
        self.assertEqual(q[5], -1)
        self.assertEqual(sorted(int((q == k).sum()) for k in range(5)), [2, 2, 2, 2, 2])
        b = F.DriftBook(0.001)
        g, c, t = b.step({0: 0.5, 1: 0.5}, {0: 0.10, 1: -0.10})
        self.assertAlmostEqual(g, 0.0)
        self.assertAlmostEqual(c, 0.001)
        self.assertAlmostEqual(t, 1.0)
        g, c, t = b.step({0: 0.5, 1: 0.5}, {0: 0.0, 1: 0.0})           # дрейф 0.55/0.45 → оборот 0.1
        self.assertAlmostEqual(t, 0.1)
        self.assertAlmostEqual(c, 0.0001)

    def test_backtest_detects_real_effect_and_no_effect(self):
        rng = np.random.default_rng(11)
        dates = [f"{2010 + k // 12}-{1 + k % 12:02d}-28" for k in range(120)]
        ends = dates[1:] + ["2020-01-28"]
        fac, fwd_good, fwd_none = [], [], []
        for _ in range(120):
            f = rng.normal(size=30)
            fac.append(f)
            fwd_good.append(0.01 * f + rng.normal(0, 0.03, 30))
            fwd_none.append(rng.normal(0, 0.03, 30))
        ics = [F.rank_ic(f, r)[0] for f, r in zip(fac, fwd_good)]
        self.assertGreater(F.ic_summary(dates, ics)["t_nw"], 3)
        ics0 = [F.rank_ic(f, r)[0] for f, r in zip(fac, fwd_none)]
        self.assertLess(abs(F.ic_summary(dates, ics0)["t_nw"]), 3)
        bt = F.quintile_backtest(dates, ends, fac, fwd_good, cost_per_side=0.0011)
        sm = F.summarize_backtest(bt, n_trials=10, n_boot=300)
        self.assertGreater(sm["excess_net"]["mean"], 0)
        self.assertEqual(len(sm["excess_net_subperiods"]), 3)
        v = F.verdict(F.ic_summary(dates, ics), sm, p_holm=0.001)
        self.assertIn(v["code"], ("supported_exploratory", "not_proven"))
        txt = json.dumps(v, ensure_ascii=False)
        for w in FORBIDDEN:
            self.assertNotIn(w, txt)


def chart(days, closes, adj=None, splits=None):
    ts = [d * 86400 + 14 * 3600 + 30 * 60 for d in days]
    doc = {"chart": {"result": [{"meta": {"symbol": "X"}, "timestamp": ts,
                                 "indicators": {"quote": [{"close": closes}],
                                                "adjclose": [{"adjclose": adj or closes}]}}]}}
    if splits:
        doc["chart"]["result"][0]["events"] = {"splits": {str(t): {"date": t, "numerator": n, "denominator": 1}
                                                          for t, n in splits}}
    return doc


class Prices(unittest.TestCase):
    def test_yahoo_cutoff_and_splits(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            p.write_text(json.dumps(chart([100, 101, 102, 103], [1.0, None, 2.0, 3.0],
                                          splits=[(101 * 86400, 4)])), encoding="utf-8")
            s = F.load_yahoo_chart(p, cutoff_s=103 * 86400 + 5)
            self.assertEqual(s["days"].tolist(), [100, 102])                 # None и день загрузки отброшены
            self.assertEqual(s["splits"][0][1], 4.0)

    def test_month_ends_skip_incomplete_month_and_price_factors_skip_decision_day(self):
        cal = np.arange(18262, 18362)                                         # 2020-01-01 … 2020-04-09
        idx = F.month_end_index(cal)
        self.assertEqual([F._date(cal[i]).isoformat() for i in idx], ["2020-01-31", "2020-02-29", "2020-03-31"])
        rng = np.random.default_rng(5)
        R = np.vstack([np.full(3, np.nan), rng.normal(0, [0.01, 0.02, 0.03], (299, 3))])
        lv = F.low_volatility(R, 290)
        self.assertEqual(int(np.argmax(lv)), 0)                              # самая низкая σ — наибольшее значение
        R2 = R.copy()
        R2[290:, 0] = 5.0                                                     # день решения и позже не влияют
        self.assertTrue(np.allclose(F.low_volatility(R2, 290), lv))
        M = rng.normal(0, 0.01, 300)
        M[0] = np.nan
        R3 = np.column_stack([0.5 * M, 1.5 * M + rng.normal(0, 0.001, 300)])
        lb = F.low_beta(R3, M, 290)
        self.assertAlmostEqual(lb[0], -0.5, places=3)
        self.assertAlmostEqual(lb[1], -1.5, places=1)

    def test_forward_returns_and_panel_csv(self):
        P = np.array([[1.0, 2.0], [1.1, 2.0], [1.21, 1.0]])
        fwd = F.forward_returns(P, [0, 1, 2])
        self.assertTrue(np.allclose(fwd[0], [0.1, 0.0]))
        self.assertTrue(np.allclose(fwd[1], [0.1, -0.5]))
        with tempfile.TemporaryDirectory() as d:
            n = F.write_panel(Path(d) / "p.csv", ["2020-01-31", "2020-02-28"], ["A", "B"],
                              [np.array([1.0, np.nan]), np.array([2.0, 3.0])])
            self.assertEqual(n, 3)
            self.assertEqual((Path(d) / "p.csv").read_text(encoding="utf-8").splitlines()[0], "date,asset,value")
            F.write_series(Path(d) / "s.csv", [{"end": "2020-02-28", "top_net": 0.01},
                                               {"end": "2020-03-31", "top_net": -0.02}], "top_net")
            r = V.read_csv(Path(d) / "s.csv")                                # краткая форма date,ret читается
            self.assertEqual(r["kind"], "returns")
            self.assertTrue(np.allclose(r["net"], [0.01, -0.02]))


class Definition(unittest.TestCase):
    def test_definition_text_hygiene(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("factor_study", Path(__file__).resolve().parent.parent /
                                                      "scripts" / "factor_study.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(len(m.UNIVERSE), 30)
        self.assertEqual(sum(p["trials"] for p in m.DEFINITION["packages"].values()), m.DEFINITION["trial_budget"])
        self.assertEqual(set(m.DEFINITION["packages"]["sec"]["factors"]), set(S.FUND_FACTORS))
        txt = json.dumps(m.DEFINITION, ensure_ascii=False)
        for w in FORBIDDEN:
            self.assertNotIn(w, txt)
        doc = (Path(__file__).resolve().parent.parent / "docs" / "FUNDAMENTAL_FACTORS.md").read_text(encoding="utf-8")
        for w in FORBIDDEN:
            self.assertNotIn(w, doc.lower())
        self.assertIn(m.definition_sha(), doc)                                # предрегистрация ссылается на хеш
        for src in ("strategy_lab/sec_edgar.py", "strategy_lab/fundamental_factors.py", "scripts/factor_study.py"):
            t = (Path(__file__).resolve().parent.parent / src).read_text(encoding="utf-8").lower()
            for w in FORBIDDEN:
                self.assertNotIn(w, t, src)


if __name__ == "__main__":
    unittest.main()
