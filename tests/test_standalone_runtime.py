"""Режим без Telegram (TELEGRAM_ENABLED=0): веб-платформа, фоновые задачи и входящие работают без бота.

Сеть не нужна: веб-сервер слушает только 127.0.0.1 на свободном порту, Telegram не вызывается
(любая попытка создать aiogram Bot или открыть URL — ошибка теста), котировки и движок paper подменяются.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import io
import importlib.util
import os
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TEST_BOT_TOKEN, fresh_env

import aiohttp

import core.config as cfg
from agents.alerts_agent import alerts as al
from core import data_policy, health, jobs, notify, runtime
from core.db import CORE_DB
from miniapp import server

ROOT = Path(__file__).resolve().parent.parent
U = 8101


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _hit(symbol, need_klines):
    return {"price": 90000.0, "change24h": 1.0}


def _alert_status(aid: int) -> str:
    with al._connect() as con:
        return con.execute("SELECT status FROM alerts WHERE id = ?", (aid,)).fetchone()["status"]


def _no_network(*a, **kw):
    raise AssertionError("тест не должен обращаться к сети")


class _NoBot:
    def __init__(self, *a, **kw):
        raise AssertionError("в режиме без Telegram aiogram Bot не создаётся")


class InboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env()

    async def test_stores_and_reads_newest_first(self):
        inbox = notify.InboxNotifier()
        self.assertIsInstance(inbox, notify.Notifier)
        self.assertTrue(await inbox.send(U, "первое"))
        self.assertTrue(await inbox.send(U, "второе"))
        self.assertTrue(await inbox.send(U + 1, "чужое"))
        got = notify.recent(U, 10)
        self.assertEqual([r["text"] for r in got], ["второе", "первое"])
        self.assertEqual([r["text"] for r in notify.recent(U + 1)], ["чужое"])
        self.assertEqual(notify.recent(U, 1)[0]["text"], "второе")

    async def test_bounded_size(self):
        inbox = notify.InboxNotifier(max_rows=5)
        for i in range(12):
            await inbox.send(U, f"m{i}")
        self.assertEqual(notify.count(), 5)
        self.assertEqual([r["text"] for r in notify.recent(U, 50)], [f"m{i}" for i in range(11, 6, -1)])
        self.assertEqual(notify.INBOX_MAX_ROWS, 2000)

    async def test_send_returns_false_on_error(self):
        class Broken(notify.InboxNotifier):
            async def deliver(self, user_id, text):
                raise sqlite3.OperationalError("database is locked")
        with self.assertLogs(level="ERROR"):
            self.assertFalse(await Broken().send(U, "x"))

    async def test_telegram_notifier_wraps_send_message(self):
        class B:
            sent = []

            async def send_message(self, uid, text):
                self.sent.append((uid, text))
        tg = notify.TelegramNotifier(B())
        self.assertTrue(await tg.send(U, "привет"))
        self.assertEqual(B.sent, [(U, "привет")])
        self.assertEqual([m["text"] for m in notify.recent(U, 5)], ["привет"])   # копия на платформе

        class Fail:
            async def send_message(self, uid, text):
                raise ConnectionError("timeout")
        with self.assertLogs(level="ERROR"):
            self.assertFalse(await notify.TelegramNotifier(Fail()).send(U, "x"))
        self.assertEqual(len(notify.recent(U, 5)), 1, "неотправленное в копию не попадает")
        self.assertTrue(tg.is_permanent_error(Exception("Forbidden: bot was blocked by the user")))
        self.assertFalse(notify.InboxNotifier().is_permanent_error(Exception("chat not found")))


class InboxDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env()
        self.a = al.add_alert(U, "BTCUSDT", "price_above", 80000)["id"]

    async def test_alert_delivered_to_inbox_is_fired(self):
        ev = (await al.run_check(_hit))[0]
        await jobs.deliver_alert(notify.InboxNotifier(), ev)
        self.assertEqual(_alert_status(self.a), "fired")
        self.assertEqual(len(notify.recent(U)), 1)

    async def test_inbox_failure_is_never_permanent(self):
        class Broken(notify.InboxNotifier):
            async def deliver(self, user_id, text):
                raise sqlite3.OperationalError("chat not found")   # текст «постоянной» ошибки Telegram
        ev = (await al.run_check(_hit))[0]
        await jobs.deliver_alert(Broken(), ev)
        self.assertEqual(_alert_status(self.a), "pending")          # повтор, подписка не отменена


class PaperCheckWithInboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env()
        self._policy = data_policy.override(data_policy.permissive_for_tests())
        self._policy.__enter__()

    async def asyncTearDown(self):
        self._policy.__exit__(None, None, None)

    async def test_alerts_tick_runs_paper_engine_and_writes_inbox(self):
        closed = {"user_id": U, "id": 7, "symbol": "BTCUSDT", "side": "long", "reason": "stop",
                  "entry_price": 80000.0, "exit_price": 79000.0, "pnl_usdt": -10.0, "pnl_pct": -1.25,
                  "balance_after": 9990.0}
        fill = {"user_id": U, "orderId": 3, "side": "buy", "symbol": "BTCUSDT", "qty": 0.01,
                "fill_price": 80000.0}
        paper_check = mock.AsyncMock(return_value=[closed])
        limit_check = mock.AsyncMock(return_value=[fill])
        with mock.patch.object(jobs, "run_check", mock.AsyncMock(return_value=[])), \
                mock.patch.object(jobs, "run_limit_check", limit_check), \
                mock.patch.object(jobs, "run_paper_check", paper_check):
            await jobs.alerts_tick(notify.InboxNotifier())
        paper_check.assert_awaited_once()
        limit_check.assert_awaited_once()
        texts = [r["text"] for r in notify.recent(U)]
        self.assertEqual(len(texts), 2)
        self.assertIn("Закрыта виртуальная позиция №7", texts[0])
        self.assertIn("Лимитный ордер №3 исполнен", texts[1])



class PaperCheckProductionPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env()

    async def test_reference_disallowed_skips_paper_engine(self):
        self.assertFalse(data_policy.reference_allowed())            # production-политика: эталон не разрешён
        paper_check = mock.AsyncMock(return_value=[])
        with mock.patch.object(jobs, "run_paper_check", paper_check),                 mock.patch.object(jobs, "run_limit_check", mock.AsyncMock(return_value=[])),                 mock.patch.object(jobs, "run_check", mock.AsyncMock(return_value=[])):
            await jobs.alerts_tick(notify.InboxNotifier())
        paper_check.assert_not_awaited()


class StandaloneRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env(BACKUP_ENABLED="0", TELEGRAM_ENABLED="0")
        os.environ["BOT_TOKEN"] = ""
        cfg._BOT_TOKEN = ""
        self._auto = server.AUTO_REFRESH
        server.AUTO_REFRESH = False

    async def asyncTearDown(self):
        server.AUTO_REFRESH = self._auto
        os.environ.pop("TELEGRAM_ENABLED", None)
        os.environ.pop("BACKUP_ENABLED", None)
        os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
        cfg._BOT_TOKEN = TEST_BOT_TOKEN

    async def test_web_and_jobs_without_telegram(self):
        # Пульс polling от прежнего процесса с ботом, давно устаревший: без очистки /healthz был бы 503.
        health.beat("polling")
        with CORE_DB.connect() as con:
            con.execute("UPDATE heartbeats SET ts = ? WHERE name = 'polling'", (time.time() - 10_000,))
        self.assertFalse(health.liveness()[0])

        port = _free_port()
        start = functools.partial(server.start_miniapp, host="127.0.0.1", port=port)
        stop = asyncio.Event()
        with mock.patch.object(server, "start_miniapp", start), \
                mock.patch("aiogram.Bot", _NoBot), \
                mock.patch.object(runtime, "run_telegram", side_effect=AssertionError("Telegram не нужен")), \
                mock.patch("urllib.request.urlopen", _no_network):
            task = asyncio.create_task(runtime.run(stop=stop))      # режим — по TELEGRAM_ENABLED=0
            try:
                status, body = None, None
                async with aiohttp.ClientSession() as http:
                    for _ in range(100):
                        try:
                            async with http.get(f"http://127.0.0.1:{port}/healthz") as r:
                                status, body = r.status, await r.json()
                                if status == 200 and {"alerts", "brief", "push", "maintenance"} <= set(health.ages()):
                                    break
                        except aiohttp.ClientConnectionError:
                            pass
                        self.assertFalse(task.done(), "процесс завершился раньше времени")
                        await asyncio.sleep(0.1)
                self.assertEqual(status, 200, body)
                self.assertTrue(body["ok"])
                self.assertNotIn("polling_age_sec", body)
                ages = health.ages()
                for name in ("alerts", "brief", "push", "maintenance"):  # фоновые задачи отработали итерацию
                    self.assertIn(name, ages)
                self.assertNotIn("polling", ages)
                names = {t.get_name() for t in asyncio.all_tasks() if not t.done()}
                self.assertTrue({"jobs.alerts", "jobs.brief", "jobs.push", "jobs.maintenance",
                                 "jobs.metrics"} <= names)
            finally:
                stop.set()
                await asyncio.wait_for(task, 10)
        await asyncio.sleep(0)
        self.assertFalse({t.get_name() for t in asyncio.all_tasks() if not t.done()} & {"jobs.alerts", "jobs.metrics"})
        from core import audit
        self.assertTrue(audit.recent(10, "system.recover"))            # восстановление после старта выполнено

    async def test_telegram_enabled_without_token_fails_like_before(self):
        os.environ["TELEGRAM_ENABLED"] = "1"
        start_jobs = mock.Mock()
        with mock.patch.object(jobs, "start_jobs", start_jobs):
            with self.assertRaisesRegex(RuntimeError, "BOT_TOKEN не задан"):
                await runtime.run()
            import bot.main as bm
            with self.assertRaisesRegex(RuntimeError, "BOT_TOKEN не задан"):
                await bm.main()
        start_jobs.assert_not_called()

    async def test_bot_main_and_image_follow_telegram_enabled(self):
        # замечание аудита: bot.main раньше всегда запускал режим с Telegram; образ запускал bot.main
        os.environ["TELEGRAM_ENABLED"] = "0"
        import bot.main as bm
        with mock.patch.object(runtime, "run_standalone", mock.AsyncMock()) as sa,                 mock.patch.object(runtime, "run_telegram", mock.AsyncMock()) as tg:
            await bm.main()
        sa.assert_awaited_once()
        tg.assert_not_awaited()
        root = Path(__file__).resolve().parent.parent
        self.assertIn('CMD ["python", "-m", "core.runtime"]', (root / "Dockerfile").read_text(encoding="utf-8"))

    async def test_default_is_telegram(self):
        os.environ.pop("TELEGRAM_ENABLED", None)
        self.assertTrue(cfg.telegram_enabled())
        for off in ("0", "false", "no", "off", " 0 "):
            os.environ["TELEGRAM_ENABLED"] = off
            self.assertFalse(cfg.telegram_enabled())
        os.environ["TELEGRAM_ENABLED"] = "1"
        self.assertTrue(cfg.telegram_enabled())


class NoAiogramImportTests(unittest.TestCase):
    def test_runtime_modules_do_not_import_aiogram(self):
        code = ("import sys, core.runtime, core.jobs, core.notify, miniapp.server; "
                "print('aiogram' in sys.modules)")
        env = dict(os.environ, CRYPTOPILOT_NO_DOTENV="1", PYTHONIOENCODING="utf-8", BOT_TOKEN="",
                   TELEGRAM_ENABLED="0")
        r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(r.stdout.strip().splitlines()[-1], "False")


class VerifyDeployStandaloneTests(unittest.TestCase):
    def setUp(self):
        fresh_env(DOMAIN="example.test")
        spec = importlib.util.spec_from_file_location("verify_deploy_sa", ROOT / "scripts" / "verify_deploy.py")
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def tearDown(self):
        os.environ.pop("DOMAIN", None)
        os.environ.pop("TELEGRAM_ENABLED", None)
        os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
        cfg._BOT_TOKEN = TEST_BOT_TOKEN

    def test_mode_detection(self):
        os.environ["TELEGRAM_ENABLED"] = "0"
        self.assertFalse(self.mod.telegram_enabled())
        os.environ.pop("TELEGRAM_ENABLED")
        self.assertTrue(self.mod.telegram_enabled())

    def test_telegram_checks_skipped_not_passed(self):
        self.mod.TELEGRAM = False
        os.environ["BOT_TOKEN"] = ""
        cfg._BOT_TOKEN = ""
        health.beat("alerts")
        with mock.patch("urllib.request.urlopen", _no_network), contextlib.redirect_stdout(io.StringIO()):
            self.mod.check_settings()
            self.mod.check_telegram()
        res = {name: status for status, name, _ in self.mod._results}
        self.assertEqual(res["Обязательные настройки"], "OK")           # без BOT_TOKEN — не FAIL
        self.assertEqual(res["BOT_TOKEN"], "SKIP")
        self.assertEqual(res["Telegram API (getMe, webhook)"], "SKIP")
        self.assertEqual(res["Бот принимает сообщения"], "SKIP")
        self.assertEqual(res["Фоновые задачи работают"], "OK")
        self.assertTrue(self.mod._no_bot_token())

    def test_telegram_mode_still_requires_token(self):
        self.mod.TELEGRAM = True
        os.environ["BOT_TOKEN"] = ""
        with contextlib.redirect_stdout(io.StringIO()):
            self.mod.check_settings()
        status, name, detail = self.mod._results[0]
        self.assertEqual((status, name), ("FAIL", "Обязательные настройки"))
        self.assertIn("BOT_TOKEN", detail)
        self.assertFalse(self.mod._no_bot_token())


if __name__ == "__main__":
    unittest.main()
