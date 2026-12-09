"""Семейства-обёртки «HTF-фильтр»: старшие бары по серверным суткам/неделям, контекст только по ЗАКРЫТОМУ старшему
бару (mtf.htf_index), отсутствие заглядывания вперёд, отпечаток правила, неизменность прежних семейств,
предрегистрация пакета и прогон по протоколу на синтетической истории."""
from __future__ import annotations

import hashlib
import inspect
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from brokers.mt5 import desk
from brokers.mt5 import mtf as M
from brokers.mt5.research import discovery as D
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import htf2_families as H2
from brokers.mt5.research import htf_batch as HB
from brokers.mt5.research import lookahead as LA
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import FX
from brokers.mt5.servertime import ServerTZ
from strategy_lab.registry import Registry
from tests.test_mt5_quant_p0 import server_walk, ts, universe

TZ = ServerTZ("MetaQuotes-Demo")
HTF = [k for k in FAM.FAMILIES if k.startswith("htf_")]


def bars(n, tf="1h", tf_s=3600, seed=3, start=ts(2019, 1, 7), sigma=0.0015):
    return F.from_rows("EURUSD", tf, server_walk(n, tf_s=tf_s, seed=seed, start=start, sigma=sigma))


class ServerTime(unittest.TestCase):
    def test_vector_offset_and_conversion_match_servertz(self):
        rng = np.random.default_rng(5)
        t = np.sort(rng.integers(ts(2000, 1, 1), ts(2031, 1, 1), 4000))
        # точки рядом с переходами на летнее время ЕС (последнее воскресенье марта/октября, 01:00 UTC)
        edges = [ts(2019, 3, 31, 1), ts(2019, 10, 27, 1), ts(2024, 3, 31, 1), ts(2024, 10, 27, 1)]
        t = np.r_[t, [e + d for e in edges for d in (-3600, -1, 0, 1, 3600)]]
        np.testing.assert_array_equal(FAM._server_offset(t), [TZ.offset_at_utc(int(x)) for x in t])
        s = t + FAM._server_offset(t)
        np.testing.assert_array_equal(FAM._server_to_utc(s), [TZ.to_utc(int(x)) for x in s])


class HTFBars(unittest.TestCase):
    def _check(self, b, htf):
        hb = FAM.htf_bars(b, htf)
        srv = np.array([TZ.to_server(int(x)) for x in b.t])
        day = srv // 86400
        g = day if htf == "1d" else day - (day + 4) % 7
        keys = np.unique(g)
        self.assertEqual(len(hb), len(keys))
        for k, key in enumerate(keys):
            m = g == key
            self.assertEqual(TZ.to_server(int(hb.t[k])), int(key) * 86400)        # начало суток/недели сервера
            self.assertEqual(hb.o[k], b.o[m][0])
            self.assertEqual(hb.c[k], b.c[m][-1])
            self.assertEqual(hb.h[k], b.h[m].max())
            self.assertEqual(hb.l[k], b.l[m].min())
        if htf == "1w":
            self.assertTrue(np.all(((hb.t + FAM._server_offset(hb.t)) // 86400 + 4) % 7 == 0))   # воскресенье

    def test_daily_from_h1_h4_m30_across_dst(self):
        # ряд с переходами на летнее время ЕС внутри (март и октябрь 2019)
        self._check(bars(7000, "1h", 3600), "1d")
        self._check(bars(2200, "4h", 14400), "1d")
        self._check(bars(9000, "30m", 1800), "1d")

    def test_weekly_from_h4(self):
        self._check(bars(3000, "4h", 14400), "1w")

    def test_unsupported_htf(self):
        with self.assertRaises(ValueError):
            FAM.htf_bars(bars(300), "4h")


class Context(unittest.TestCase):
    def test_only_closed_htf_bars_are_used(self):
        """Свойство: контекст рабочего бара i — старший бар, ВСЕ рабочие бары которого ≤ i; следующий старший
        бар к закрытию бара i ещё не закрыт."""
        for tf, tf_s, n, htf in (("1h", 3600, 6000, "1d"), ("4h", 14400, 3000, "1w"), ("30m", 1800, 6000, "1d")):
            b = bars(n, tf, tf_s, seed=8)
            hb = FAM.htf_bars(b, htf)
            j = M.htf_index(b.t, tf, hb.t, htf)
            grp = np.searchsorted(hb.t, b.t, side="right") - 1          # к какому старшему бару относится бар
            last_member = np.array([np.flatnonzero(grp == k).max() for k in range(len(hb))])
            close_i = b.t + tf_s
            for i in range(len(b)):
                if j[i] >= 0:
                    self.assertLessEqual(last_member[j[i]], i, (tf, i))
                if j[i] + 1 < len(hb):
                    self.assertGreater(hb.t[j[i] + 1] + M.TF_SECONDS[htf], close_i[i], (tf, i))
            self.assertTrue((j >= 0).any() and (j < grp).any())             # текущий старший бар не используется

    def test_warmup_and_uptrend(self):
        b = F.from_rows("EURUSD", "1h", server_walk(4000, seed=2, sigma=0.0004))
        for i in range(len(b)):                                            # устойчивый рост: тренд вверх
            b.o[i] = b.o[i] * (1 + 0.0004 * i)
            b.c[i] = b.c[i] * (1 + 0.0004 * i)
            b.h[i] = max(b.h[i] * (1 + 0.0004 * i), b.o[i], b.c[i])
            b.l[i] = min(b.l[i] * (1 + 0.0004 * i), b.o[i], b.c[i])
        ctx = FAM.htf_trend(b, "1d")
        hb = FAM.htf_bars(b, "1d")
        j = M.htf_index(b.t, "1h", hb.t, "1d")
        self.assertTrue(np.all(ctx[j < FAM.HTF_EMA] == 0))                 # EMA не установилась — контекста нет
        self.assertTrue(np.all(ctx[j >= FAM.HTF_EMA + 5] == 1))
        lo, sh = FAM.htf_d1_donchian_breakout(b, {"n": 20})
        self.assertFalse(sh.any())
        self.assertTrue(lo.any())

    def test_filter_is_subset_of_base_rule_in_trend_direction(self):
        uni = universe("1h", 2600)
        for name in HTF:
            base, htf, _ = FAM.HTF_FAMILIES[name]
            fam, fn = FAM.FAMILIES[name]
            _, bfn = FAM.FAMILIES[base]
            for p in fam.combos():
                b = uni["EURUSD"]
                lo, sh = fn(b, p)
                blo, bsh = bfn(b, p)
                ctx = FAM.htf_trend(b, htf)
                np.testing.assert_array_equal(lo, blo & (ctx > 0), err_msg=name)
                np.testing.assert_array_equal(sh, bsh & (ctx < 0), err_msg=name)


class NoLookahead(unittest.TestCase):
    def _run(self, names, tf, tf_s, n):
        uni = universe(tf, n, tf_s)
        cuts = [n // 2, n // 2 + 137, n - 211, n - 3]
        fired = 0
        for name in names:
            for p in FAM.FAMILIES[name][0].combos():
                r = LA.check_family(uni, name, p, cuts, symbols=["EURUSD", "XAUUSD", "GBPJPY"])
                self.assertGreater(r["checked"], 0, name)
                self.assertEqual(r["mismatch"], 0, f"{tf} {name} {p}: {r['examples']}")
                lo, sh = FAM.FAMILIES[name][1](uni["EURUSD"], p)
                fired += int(lo.sum() + sh.sum())
        self.assertGreater(fired, 0, "проверка без условий была бы пустой")

    def test_truncated_history_h1_d1(self):
        self._run([k for k in HTF if k.startswith("htf_d1_")], "1h", 3600, 2600)

    def test_truncated_history_m30_d1(self):
        self._run([k for k in HTF if k.startswith("htf_d1_")], "30m", 1800, 4000)

    def test_truncated_history_h4_d1_w1(self):
        self._run(HTF, "4h", 14400, 2400)

    def test_future_perturbation_including_current_htf_bar(self):
        """Изменение баров ПОСЛЕ t — в том числе остатка текущих суток/недели — не меняет контекст и условия
        на 0..t."""
        for tf, tf_s, n in (("1h", 3600, 3000), ("4h", 14400, 2400)):
            b = bars(n, tf, tf_s, seed=12)
            for k in (n - 700, n - 413, n - 9):
                o, h, lo_, c = b.o.copy(), b.h.copy(), b.l.copy(), b.c.copy()
                for arr, f in ((o, 1.07), (c, 0.93), (h, 1.08), (lo_, 0.92)):
                    arr[k:] *= f
                h[k:] = np.maximum(h[k:], np.maximum(o[k:], c[k:]))
                lo_[k:] = np.minimum(lo_[k:], np.minimum(o[k:], c[k:]))
                alt = F.Bars(b.symbol, tf, b.t.copy(), o, h, lo_, c, b.spread.copy())
                for htf in ("1d", "1w"):
                    np.testing.assert_array_equal(FAM.htf_trend(b, htf)[:k], FAM.htf_trend(alt, htf)[:k])
                for name in HTF:
                    p = {kk: v[0] for kk, v in FAM.FAMILIES[name][0].grid.items()}
                    a1, s1 = FAM.FAMILIES[name][1](b, p)
                    a2, s2 = FAM.FAMILIES[name][1](alt, p)
                    np.testing.assert_array_equal(a1[:k], a2[:k], err_msg=f"{name} {k}")
                    np.testing.assert_array_equal(s1[:k], s2[:k], err_msg=f"{name} {k}")

    def test_planted_lookahead_in_context_is_caught(self):
        """Контроль самой проверки: контекст по ТЕКУЩЕМУ (незакрытому) старшему бару даёт расхождения."""
        uni = universe("1h", 2600)

        def cheat(b, p):
            hb = FAM.htf_bars(b, "1d")
            cur = np.searchsorted(hb.t, b.t, side="right") - 1          # текущие сутки, ещё не закрытые
            ctx = np.sign(hb.c[cur] - hb.o[cur])                        # направление ещё не закрытых суток
            v = F.valid(b)
            return v & (ctx > 0), v & (ctx < 0)
        FAM.FAMILIES["_cheat_htf"] = (FAM.Family("_cheat_htf", "t", "", {"n": (20,)}), cheat)
        try:
            r = LA.check_family(uni, "_cheat_htf", {"n": 20}, [1301, 1805, 2310], symbols=list(uni))
        finally:
            del FAM.FAMILIES["_cheat_htf"]
        # ловится там, где направление незакрытых суток на отсечении отличается от итогового
        self.assertGreater(r["mismatch"], 2)


class RuleIdentity(unittest.TestCase):
    def test_existing_rule_hashes_unchanged(self):
        """Отпечаток прежних семейств считается как раньше (исходник функции + признаки, симулятор, издержки)."""
        for name, (_, fn) in FAM.FAMILIES.items():
            if name in HTF or name in H2.SPECS or name.startswith("ic_"):        # HTF2 и intraday cost — свои тесты
                continue
            self.assertFalse(hasattr(fn, "rule_deps"), name)
            h = hashlib.sha256(inspect.getsource(fn).encode())
            for f in ("features.py", "simulator.py", "costs.py"):
                h.update((desk._RESEARCH_DIR / f).read_bytes())
            self.assertEqual(desk.rule_hash(name), h.hexdigest()[:16], name)

    def test_wrapper_hash_covers_base_rule_and_context(self):
        name = "htf_d1_volatility_breakout"
        h0 = desk.rule_hash(name)
        self.assertNotEqual(h0, desk.rule_hash("htf_d1_supply_demand"))
        self.assertNotEqual(h0, desk.rule_hash("htf_w1_volatility_breakout"))
        base0 = desk.rule_hash("volatility_breakout")

        def other(b, p):
            return FAM.donchian_breakout(b, {"n": 20})
        with mock.patch.object(FAM, "volatility_breakout", other):          # изменилось базовое правило
            self.assertNotEqual(desk.rule_hash(name), h0)
            self.assertEqual(desk.rule_hash("volatility_breakout"), base0)  # отпечаток базы — по своей функции
        with mock.patch.object(M, "trend_context", other):                  # изменился контекст
            self.assertNotEqual(desk.rule_hash(name), h0)
        self.assertEqual(desk.rule_hash(name), h0)


class GridsAndBatch(unittest.TestCase):
    def test_grids(self):
        self.assertEqual(len(HTF), 10)
        for name in HTF:
            fam = FAM.FAMILIES[name][0]
            base, htf, tfs = FAM.HTF_FAMILIES[name]
            self.assertEqual(fam.grid, FAM.FAMILIES[base][0].grid)                # исходная сетка, без новых значений
            self.assertEqual(fam.tfs, tfs)
            for c in FAM.combos(fam):
                self.assertGreaterEqual(c["rr"], 2.0)                           # R:R владельца не меньше 2
                self.assertIn(c["rr"], (2.0, 3.0))
            self.assertLessEqual(len(FAM.combos(fam)), D.MAX_GRID)
            self.assertNotIn("1d", fam.tfs)
        for name, (fam, _) in FAM.FAMILIES.items():                             # прежние семейства — общая сетка выходов
            if name not in HTF and name not in H2.SPECS and not name.startswith("ic_"):
                self.assertIsNone(fam.exit_grid)
                self.assertTrue(all(c["rr"] in FAM.EXIT_GRID["rr"] for c in FAM.combos(fam)))

    def test_batch_preregistration(self):
        self.assertEqual(len(HB.BATCH), 20)
        self.assertEqual(len({h.key for h in HB.BATCH}), 20)
        self.assertEqual(HB.grid_points(), 224)
        for h in HB.BATCH:
            fam = FAM.FAMILIES[h.family][0]
            self.assertTrue(PR.tf_allowed(fam, h.tf), h.key)
            self.assertTrue(h.rationale)
        text = (HB.SERIES_RATIONALE + " ".join(h.rationale for h in HB.BATCH)).lower()
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text)


class ProtocolRun(unittest.TestCase):
    """Прогон пакета через существующий цикл (синтетическая история): регистрация до теста, IS/WF/OOS, итог."""

    def test_cycle_on_synthetic_history(self):
        from tests.test_mt5_research import make_hist
        h = make_hist(n=6000)
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            cache = {"4h": PR.Data(h, "4h", ["EURUSD", "GBPUSD"], fx=FX({}))}
            cat = tuple(x for x in HB.BATCH if x.tf == "4h")[:3]
            for x in cat:
                reg.catalog_upsert(x.key, family=x.family, tf=x.tf, rationale=x.rationale, status="registered",
                                   source="htf_batch", actor="market_research.quant_researcher")
            out = D.run_cycle(reg, h, catalog=cat, budget=D.Budget(max_studies=3, nice=False), data_cache=cache)
            self.assertEqual(len(out["tested"]), 3)
            for r in out["results"]:
                self.assertIn(r["status"], ("rejected_in_sample", "not_confirmed", "insufficient_sample",
                                            "confirmed_oos"))
                self.assertEqual(len(reg.grid(r["study_id"])), len(FAM.combos(FAM.FAMILIES[r["family"]][0])))
                self.assertIn(reg.catalog_item(f"{r['family']}|4h")["status"], ("tested", "rejected", "promising"))
            again, skipped = D.select(reg, cat)                                  # повтор запрещён базой знаний
            self.assertEqual(again, [])


if __name__ == "__main__":
    unittest.main()
