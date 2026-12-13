"""Точечный отзыв одного допуска (revoke-strategy) без остановки торгового отдела MT5 Demo."""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from brokers.mt5 import desk as D
from brokers.mt5 import revocation as RV
from brokers.mt5.research import families as FAM
from tests import test_mt5_desk as T

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")


class Base(T.Base):
    def setUp(self):
        super().setUp()
        self.reg = T.Reg([T.hyp("h1", "s1"), T.hyp("h2", "s2")],
                         {"s1": T.study(["USDJPY"]), "s2": T.study(["AUDUSD"])})
        self.admit()
        self.switch_on()
        self.ledger_path = Path(self.tmp.name) / "ledger.db"

    def active(self, store=None):
        return [a["hypothesis_id"] for a in (store or self.store).admissions()]

    def revoked_log(self, store=None):
        return [d for d in (store or self.store).decisions(limit=1000) if d["code"] == "ADMISSION_REVOKED"]

    def open_h1(self):
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual(rep["external_orders_sent"], 1)
        self.side.clear()
        return rep


class Revoke(Base):
    def test_revokes_one_and_keeps_the_other(self):
        self.assertEqual(self.active(), ["h1", "h2"])
        r = RV.revoke_strategy(self.store, "h1", typed_word="ДА")
        self.assertTrue(r["changed"])
        self.assertTrue(r["revoked"])
        self.assertEqual(self.active(), ["h2"])
        row = next(a for a in self.store.admissions(active_only=False) if a["hypothesis_id"] == "h1")
        self.assertEqual(row["revoked_by"], "owner")
        log = self.revoked_log()
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]["agent"], log[0]["outcome"], log[0]["hypothesis_id"], log[0]["stage"]),
                         ("owner", "revoked", "h1", "admission"))
        # остальные настройки владельца не меняются: исполнение включено, Risk Engine прежний
        self.assertEqual(self.store.setting("execution"), "experimental_on")
        self.assertIsNone(self.store.setting("risk_engine"))

    def test_idempotent(self):
        first = RV.revoke_strategy(self.store, "h1", typed_word="ДА")
        again = RV.revoke_strategy(self.store, "h1", typed_word="")          # без ДА — тоже без изменений
        self.assertFalse(again["changed"])
        self.assertEqual(again["revoked_at"], first["revoked_at"])
        self.assertEqual(len(self.revoked_log()), 1)
        self.assertEqual(self.active(), ["h2"])

    def test_wrong_word_changes_nothing(self):
        for w in ("", "да, наверное", "yes"):
            with self.assertRaises(RV.RevocationRefused):
                RV.revoke_strategy(self.store, "h1", typed_word=w)
        self.assertEqual(self.active(), ["h1", "h2"])
        self.assertEqual(self.revoked_log(), [])

    def test_unknown_id_refused(self):
        with self.assertRaises(RV.RevocationRefused) as cm:
            RV.revoke_strategy(self.store, "hy_nope", typed_word="ДА")
        self.assertIn("не найден", str(cm.exception))
        self.assertIn("h1", str(cm.exception))                              # подсказка: какие допуски есть
        self.assertEqual(self.active(), ["h1", "h2"])

    def test_preview_lists_open_positions_and_others(self):
        self.open_h1()
        intents = RV.ledger_intents_ro(self.ledger_path)                    # только чтение журнала исполнения
        pv = RV.preview(self.store, "h1", intents)
        self.assertFalse(pv["revoked"])
        self.assertEqual([p["symbol"] for p in pv["open_positions"]], ["USDJPY"])
        self.assertTrue(pv["open_positions"][0]["decision_id"].startswith("desk:experimental:h1:USDJPY:"))
        self.assertEqual([x["hypothesis_id"] for x in pv["others_active"]], ["h2"])
        self.assertEqual(RV.preview(self.store, "h2", intents)["open_positions"], [])
        self.assertEqual(RV.ledger_intents_ro(Path(self.tmp.name) / "missing.db"), [])
        r = RV.revoke_strategy(self.store, "h1", typed_word="ДА", intents=intents)
        self.assertEqual(r["open_positions"][0]["symbol"], "USDJPY")
        self.assertIn('"open_positions": 1', self.revoked_log()[0]["detail"])


class RunningDesk(Base):
    """Отдел работает отдельным процессом со своим соединением с базой, открытым ДО отзыва."""

    def revoke_from_other_process(self, hid="h1"):
        cli = D.DeskStore(Path(self.tmp.name) / "desk.db", clock=lambda: self.f.now)
        try:
            RV.revoke_strategy(cli, hid, typed_word="ДА")
        finally:
            cli.close()

    def test_running_connection_sees_revocation_on_next_read(self):
        self.assertEqual(self.active(), ["h1", "h2"])                       # соединение «работающего отдела»
        self.revoke_from_other_process()
        self.assertEqual(self.active(), ["h2"])
        self.assertEqual(len(self.revoked_log()), 1)

    def test_next_step_skips_revoked_and_keeps_others(self):
        self.revoke_from_other_process()
        self.side.update({"USDJPY": "buy", "AUDUSD": "buy"})
        rep = self.desk().step()
        self.assertEqual([a["hypothesis_id"] for a in rep["admitted"]], ["h2"])
        self.assertEqual([a["symbol"] for a in rep["actions"]], ["AUDUSD"])
        self.assertEqual(rep["external_orders_sent"], 1)
        self.assertEqual([p.symbol for p in self.f.positions], ["AUDUSD"])

    def test_open_position_of_revoked_strategy_kept_then_time_exit(self):
        self.open_h1()
        self.revoke_from_other_process()
        mx = FAM.MAX_BARS["1h"]
        with mock.patch.object(D.TradingDesk, "bars_held", return_value=mx - 1):
            rep = self.desk().step()
        self.assertEqual(len(self.f.positions), 1, "позиция отозванной стратегии остаётся под SL/TP")
        self.assertEqual(rep["mode"], "execute", "отдел не переходит в наблюдение")
        with mock.patch.object(D.TradingDesk, "bars_held", return_value=mx):
            self.desk().step()
        self.assertEqual(len(self.f.positions), 0, "выход по времени работает и после отзыва")


class Cli(Base):
    def run_cli(self, hid, word="ДА"):
        from scripts import mt5_trading as CLI
        out = io.StringIO()
        with redirect_stdout(out):
            code = CLI.revoke_cmd(self.store, hid, self.ledger_path, ask=lambda _p: word)
        return code, out.getvalue()

    def test_cli_flow(self):
        self.assertEqual(self.run_cli(None)[0], 2)
        self.assertEqual(self.run_cli("hy_nope")[0], 4)
        code, out = self.run_cli("h1", word="нет")
        self.assertEqual(code, 1)
        self.assertEqual(self.active(), ["h1", "h2"])
        code, out = self.run_cli("h1")
        self.assertEqual(code, 0)
        self.assertIn("остальные стратегии продолжают", out)
        self.assertIn("t_fam 1h (h2)", out)
        self.assertEqual(self.active(), ["h2"])
        code, out = self.run_cli("h1")
        self.assertEqual(code, 0)
        self.assertIn("Уже отозван", out)
        self.assertEqual(len(self.revoked_log()), 1)

    def test_cli_parser_accepts_command(self):
        from scripts import mt5_trading as CLI
        self.assertIn("revoke-strategy", CLI.__doc__)

    def test_no_forbidden_words(self):
        from scripts import mt5_trading as CLI
        root = Path(__file__).resolve().parent.parent
        texts = [CLI.__doc__, (root / "brokers/mt5/revocation.py").read_text(encoding="utf-8"),
                 (root / "docs/OWNER_ACTIVATE_RISK_V2.md").read_text(encoding="utf-8")]
        _, out = self.run_cli("h1")
        texts.append(out)
        for t in texts:
            for w in FORBIDDEN:
                self.assertNotIn(w, t.lower())


if __name__ == "__main__":
    unittest.main()
