"""Авторизация: подписи Telegram, сроки, сессии, выход."""
from __future__ import annotations

import time
import unittest

from tests.helpers import TEST_BOT_TOKEN, fresh_env, sign_init_data, sign_widget

from core import auth


class InitDataTests(unittest.TestCase):
    def setUp(self):
        fresh_env()

    def test_valid_init_data(self):
        v = auth.verify_webapp_init_data(sign_init_data(1001), TEST_BOT_TOKEN)
        self.assertEqual(v["user_id"], 1001)

    def test_forged_user_id_rejected(self):
        good = sign_init_data(1001)
        forged = good.replace("%22id%22%3A1001", "%22id%22%3A1002")
        self.assertNotEqual(good, forged)
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_webapp_init_data(forged, TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "bad_signature")

    def test_signed_with_other_token_rejected(self):
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_webapp_init_data(sign_init_data(1001, token="999:OTHER"), TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "bad_signature")

    def test_expired_init_data(self):
        old = int(time.time()) - 2 * 86400
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_webapp_init_data(sign_init_data(1001, auth_date=old), TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "expired")

    def test_future_init_data(self):
        fut = int(time.time()) + 3600
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_webapp_init_data(sign_init_data(1001, auth_date=fut), TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "future_auth_date")

    def test_missing_hash_and_garbage(self):
        for bad in ("", "user=%7B%22id%22%3A1%7D&auth_date=1", "%%%", "a" * 5000):
            with self.assertRaises(auth.AuthError):
                auth.verify_webapp_init_data(bad, TEST_BOT_TOKEN)

    def test_not_configured(self):
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_webapp_init_data(sign_init_data(1), "")
        self.assertEqual(cm.exception.code, "not_configured")


class WidgetTests(unittest.TestCase):
    def setUp(self):
        fresh_env()

    def test_valid_widget(self):
        self.assertEqual(auth.verify_login_widget(sign_widget(2002), TEST_BOT_TOKEN)["user_id"],
                         2002)

    def test_tampered_widget(self):
        d = sign_widget(2002)
        d["id"] = "2003"
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_login_widget(d, TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "bad_signature")

    def test_widget_expired(self):
        d = sign_widget(2002, auth_date=int(time.time()) - 3 * 86400)
        with self.assertRaises(auth.AuthError) as cm:
            auth.verify_login_widget(d, TEST_BOT_TOKEN)
        self.assertEqual(cm.exception.code, "expired")

    def test_widget_without_hash(self):
        d = sign_widget(2002)
        d.pop("hash")
        with self.assertRaises(auth.AuthError):
            auth.verify_login_widget(d, TEST_BOT_TOKEN)


class SessionTests(unittest.TestCase):
    def setUp(self):
        fresh_env()

    def test_session_roundtrip_and_revoke(self):
        tok = auth.create_session(3003, "webapp")
        self.assertEqual(auth.get_session(tok)["user_id"], 3003)
        self.assertTrue(auth.revoke_session(tok))
        self.assertIsNone(auth.get_session(tok))

    def test_expired_session(self):
        tok = auth.create_session(3003, "webapp")
        self.assertIsNone(auth.get_session(tok, now=time.time() + auth.session_ttl() + 1))

    def test_forged_token(self):
        auth.create_session(3003, "webapp")
        self.assertIsNone(auth.get_session("forged-token-value"))
        self.assertIsNone(auth.get_session(None))

    def test_token_not_stored_in_plaintext(self):
        from core.db import CORE_DB
        tok = auth.create_session(3003, "webapp")
        with CORE_DB.connect() as con:
            rows = [tuple(r) for r in con.execute("SELECT * FROM auth_sessions")]
        self.assertTrue(rows)
        self.assertFalse(any(tok in str(r) for r in rows))

    def test_revoke_all(self):
        t1 = auth.create_session(3003, "webapp")
        t2 = auth.create_session(3003, "widget")
        self.assertEqual(auth.revoke_all(3003), 2)
        self.assertIsNone(auth.get_session(t1))
        self.assertIsNone(auth.get_session(t2))


if __name__ == "__main__":
    unittest.main()
