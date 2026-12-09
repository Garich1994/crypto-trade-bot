"""Вход владельца по passkey (WebAuthn) без Telegram, коды восстановления, ссылка с сервера, веб-killswitch.

Проверку подписи выполняет библиотека py_webauthn; здесь — программный «ключ» (ES256, attestation none),
который подписывает так же, как настоящий: тест проверяет весь путь сервера, а не заглушку.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import unittest

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from tests.test_http import ADMIN, OWNER, A, W, HttpBase, bearer

RP, ORIGIN = "cp.test", "https://cp.test"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SoftKey:
    """Программный аутентификатор: одна пара ключей ES256, счётчик подписей."""

    def __init__(self, rp=RP, origin=ORIGIN):
        self.rp, self.origin = rp, origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cid = os.urandom(32)
        self.count = 0

    def _cdj(self, kind, challenge_b64):
        return json.dumps({"type": kind, "challenge": challenge_b64, "origin": self.origin,
                           "crossOrigin": False}).encode()

    def create(self, options: dict) -> dict:
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(self.rp.encode()).digest() + bytes([0x45]) + struct.pack(">I", self.count)
                + bytes(16) + struct.pack(">H", len(self.cid)) + self.cid + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64u(self.cid), "rawId": b64u(self.cid), "type": "public-key",
                "response": {"clientDataJSON": b64u(self._cdj("webauthn.create", options["challenge"])),
                             "attestationObject": b64u(att), "transports": ["internal"]}}

    def get(self, options: dict, *, cid: bytes | None = None) -> dict:
        self.count += 1
        auth = hashlib.sha256(self.rp.encode()).digest() + bytes([0x05]) + struct.pack(">I", self.count)
        cdj = self._cdj("webauthn.get", options["challenge"])
        sig = self.key.sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        cid = self.cid if cid is None else cid
        return {"id": b64u(cid), "rawId": b64u(cid), "type": "public-key",
                "response": {"clientDataJSON": b64u(cdj), "authenticatorData": b64u(auth), "signature": b64u(sig),
                             "userHandle": None}}


class PasskeyBase(HttpBase):
    extra_env = {"WEBAUTHN_RP_ID": RP, "WEBAUTHN_ORIGINS": ORIGIN, "RATE_LIMIT_SCALE": "100"}

    async def post(self, path, body=None, tok=None, status=200):
        h = bearer(tok, write=True) if tok else dict(W)
        r = await self.client.post(path, json=body or {}, headers=h)
        data = await r.json()
        self.assertEqual(r.status, status, data)
        return data

    async def enroll_with_session(self, key: SoftKey, tok: str) -> dict:
        opts = (await self.post("/api/auth/passkey/register/options", tok=tok))["options"]
        self.assertEqual(opts["rp"]["id"], RP)
        self.assertEqual(opts["authenticatorSelection"]["userVerification"], "required")
        return await self.post("/api/auth/passkey/register", {"credential": key.create(opts), "label": "ноутбук"},
                               tok=tok)

    async def passkey_login(self, key: SoftKey, status=200, **kw):
        opts = (await self.post("/api/auth/passkey/login/options"))["options"]
        return await self.post("/api/auth/passkey/login", {"credential": key.get(opts, **kw)}, status=status)


class Enroll(PasskeyBase):
    async def test_owner_adds_passkey_then_logs_in_without_telegram(self):
        tok = await self.login(OWNER)                    # прежний вход Telegram остаётся и работает
        key = SoftKey()
        res = await self.enroll_with_session(key, tok)
        self.assertEqual(len(res["recovery_codes"]), 10)  # первый passkey → коды восстановления (один раз)
        r = await self.passkey_login(key)
        self.assertEqual((r["user"]["id"], r["role"]), (OWNER, "owner"))
        me = await (await self.client.get("/api/me", headers=bearer(r["token"]))).json()
        self.assertEqual((me["user_id"], me["role"]), (OWNER, "owner"))   # тот же владелец, те же права
        key2 = SoftKey()
        res2 = await self.enroll_with_session(key2, tok)
        self.assertIsNone(res2["recovery_codes"], "второй passkey не перевыпускает коды")
        from core import audit
        acts = [x["action"] for x in audit.recent(200)]
        self.assertIn("auth.passkey_register", acts)
        def det(x):
            d = x.get("details") or {}
            return json.loads(d) if isinstance(d, str) else d
        self.assertTrue(any(x["action"] == "auth.login" and det(x).get("method") == "passkey"
                            for x in audit.recent(200)))

    async def test_no_public_registration(self):
        await self.post("/api/auth/passkey/register/options", status=401)
        for who in (A, ADMIN):
            await self.post("/api/auth/passkey/register/options", tok=await self.login(who), status=403)
        await self.post("/api/auth/passkey/register/options", {"enroll_token": "guess"}, status=401)

    async def test_server_enroll_link_is_one_time_and_logs_in(self):
        from core import passkeys as PK
        link = PK.new_enroll_token(OWNER)
        key = SoftKey()
        opts = (await self.post("/api/auth/passkey/register/options", {"enroll_token": link}))["options"]
        r = await self.post("/api/auth/passkey/register", {"credential": key.create(opts), "enroll_token": link})
        self.assertEqual((r["user"]["id"], r["role"]), (OWNER, "owner"))
        self.assertIn("cp_session", {c.key for c in self.client.session.cookie_jar})
        self.client.session.cookie_jar.clear()               # повтор той же ссылки — без сессии
        await self.post("/api/auth/passkey/register/options", {"enroll_token": link}, status=401)


class LoginSecurity(PasskeyBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = SoftKey()
        self.codes = (await self.enroll_with_session(self.key, await self.login(OWNER)))["recovery_codes"]

    async def test_wrong_origin_wrong_key_and_replayed_challenge_are_refused(self):
        bad = SoftKey(origin="https://evil.test")
        bad.key, bad.cid = self.key.key, self.key.cid
        await self.passkey_login(bad, status=401)
        await self.passkey_login(SoftKey(), status=401)                     # чужой ключ — не зарегистрирован
        opts = (await self.post("/api/auth/passkey/login/options"))["options"]
        cred = self.key.get(opts)
        await self.post("/api/auth/passkey/login", {"credential": cred})
        await self.post("/api/auth/passkey/login", {"credential": cred}, status=401)   # challenge одноразовый

    async def test_revoked_passkey_cannot_log_in(self):
        tok = (await self.passkey_login(self.key))["token"]
        keys = (await (await self.client.get("/api/owner/passkeys", headers=bearer(tok))).json())["passkeys"]
        await self.post("/api/owner/passkeys/revoke", {"credential_ref": keys[0]["credential_ref"]}, tok=tok)
        await self.passkey_login(self.key, status=401)

    async def test_recovery_code_is_single_use_and_bruteforce_locks(self):
        r = await self.post("/api/auth/recovery", {"code": self.codes[0].lower()})
        self.assertEqual((r["user"]["id"], r["recovery_left"]), (OWNER, 9))
        await self.post("/api/auth/recovery", {"code": self.codes[0]}, status=401)
        for _ in range(9):
            await self.post("/api/auth/recovery", {"code": "AAAAA-BBBBB-CCCCC-DDDDD"}, status=401)
        await self.post("/api/auth/recovery", {"code": self.codes[1]}, status=429)   # блок на час

    async def test_codes_and_hashes_only_in_db(self):
        from core.db import CORE_DB
        with CORE_DB.connect() as con:
            dump = "\n".join(con.iterdump())
        for c in self.codes:
            self.assertNotIn(c, dump)
            self.assertNotIn(c.replace("-", ""), dump)


def race(n, fn):
    """n потоков стартуют одновременно (барьер); результат — список (ok, value|код ошибки)."""
    import threading
    from core import passkeys as PK
    bar, out, lock = threading.Barrier(n), [], threading.Lock()

    def run(i):
        bar.wait()
        try:
            v = (True, fn(i))
        except PK.PasskeyError as e:
            v = (False, e.code)
        with lock:
            out.append(v)
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    return out


class Concurrency(PasskeyBase):
    """Одноразовые данные расходуются ровно один раз при параллельных запросах (настоящий файл SQLite)."""
    N = 12

    async def test_recovery_code_used_once_under_race(self):
        from core import passkeys as PK
        code = PK.new_recovery_codes(OWNER)[0]
        res = race(self.N, lambda i: PK.use_recovery_code(code))
        self.assertEqual(sum(ok for ok, _ in res), 1, res)
        self.assertLessEqual({v for ok, v in res if not ok}, {"bad_code", "locked"})   # повтор кода = неудача

    async def test_bruteforce_counter_cannot_be_outrun(self):
        from core import passkeys as PK
        from core.db import CORE_DB
        PK.new_recovery_codes(OWNER)
        res = race(30, lambda i: PK.use_recovery_code(f"WRONG-{i:05d}-XXXXX-YYYYY"))
        with CORE_DB.connect() as con:
            n = con.execute("SELECT COUNT(*) FROM auth_failures WHERE kind='recovery'").fetchone()[0]
        self.assertEqual(n, PK.LOCK_FAILS, "ровно 10 попыток проверено, остальные — блок")
        self.assertEqual(sum(v == "locked" for _, v in res), 30 - PK.LOCK_FAILS)

    async def test_enroll_token_consumed_once_under_race(self):
        from core import passkeys as PK
        tok = PK.new_enroll_token(OWNER)
        res = race(self.N, lambda i: PK.consume_enroll_token(tok))
        self.assertEqual([v for ok, v in res if ok], [OWNER])

    async def test_one_link_registers_one_passkey_under_race(self):
        # каждый поток прошёл «параметры регистрации» по одной ссылке и отправляет свой ключ одновременно
        from core import passkeys as PK
        tok = PK.new_enroll_token(OWNER)
        jobs = []
        for _ in range(self.N):
            self.assertEqual(PK.peek_enroll_token(tok), OWNER)
            k = SoftKey()
            jobs.append(k.create(PK.registration_options(OWNER)))
        res = race(self.N, lambda i: PK.register(OWNER, jobs[i], "race", enroll_token=tok))
        self.assertEqual(sum(ok for ok, _ in res), 1, res)
        self.assertEqual(len([k for k in PK.list_passkeys(OWNER) if not k["revoked"]]), 1)
        self.assertEqual({v for ok, v in res if not ok}, {"bad_enroll_token"})

    async def test_login_challenge_used_once_under_race(self):
        from core import passkeys as PK
        key = SoftKey()
        await self.enroll_with_session(key, await self.login(OWNER))
        cred = key.get(PK.authentication_options())
        res = race(self.N, lambda i: PK.authenticate(cred))
        self.assertEqual(sum(ok for ok, _ in res), 1, res)

    async def test_parallel_http_recovery_logs_in_once(self):
        import asyncio
        from core import passkeys as PK
        code = PK.new_recovery_codes(OWNER)[0]
        rs = await asyncio.gather(*[self.client.post("/api/auth/recovery", json={"code": code}, headers=W)
                                    for _ in range(8)])
        self.assertEqual(sorted(r.status for r in rs), [200] + [401] * 7)


class OwnerNeverLockedOut(PasskeyBase):
    """Новые способы входа не отнимают прежний: Telegram работает всегда, ссылка с сервера и unlock — запасные."""

    async def test_telegram_login_survives_passkeys_revocation_and_code_lockout(self):
        from core import passkeys as PK
        key = SoftKey()
        tok = await self.login(OWNER)
        await self.enroll_with_session(key, tok)
        for k in PK.list_passkeys(OWNER):
            PK.revoke(OWNER, k["credential_ref"])
        for i in range(PK.LOCK_FAILS):
            await self.post("/api/auth/recovery", {"code": f"BAD{i}"}, status=401)
        await self.post("/api/auth/recovery", {"code": "BAD"}, status=429)
        self.assertEqual((await self.client.get("/api/me", headers=bearer(await self.login(OWNER)))).status, 200)
        # ссылка с сервера даёт новый passkey и новые коды даже после блокировки кодов
        link = PK.new_enroll_token(OWNER)
        k2 = SoftKey()
        opts = (await self.post("/api/auth/passkey/register/options", {"enroll_token": link}))["options"]
        self.client.session.cookie_jar.clear()
        r = await self.post("/api/auth/passkey/register", {"credential": k2.create(opts), "enroll_token": link})
        self.assertEqual(len(r["recovery_codes"]), 10)
        self.assertGreaterEqual(PK.unlock("recovery"), PK.LOCK_FAILS)
        await self.post("/api/auth/recovery", {"code": r["recovery_codes"][0]})

    async def test_schema_migration_keeps_existing_sessions_and_login(self):
        # таблицы passkeys создаются при первом обращении и не трогают auth_sessions: прежняя сессия действует
        tok = await self.login(OWNER)
        from core import passkeys as PK
        PK.list_passkeys(OWNER)
        PK.new_recovery_codes(OWNER)
        me = await (await self.client.get("/api/me", headers=bearer(tok))).json()
        self.assertEqual((me["user_id"], me["role"]), (OWNER, "owner"))


class OwnerKillswitch(PasskeyBase):
    async def test_web_killswitch_owner_only(self):
        from agents.broker_agent import broker
        await self.post("/api/owner/killswitch", tok=await self.login(A), status=403)
        await self.post("/api/owner/killswitch", tok=await self.login(ADMIN), status=403)
        self.assertFalse(broker.is_killed())
        r = await self.post("/api/owner/killswitch", tok=await self.login(OWNER))
        self.assertEqual((r["killswitch"], r["scope"]), ("on", "internal"))
        self.assertTrue(broker.is_killed())


class OwnerInbox(PasskeyBase):
    async def test_inbox_owner_only_and_own_messages(self):
        from core import notify
        notify.store(OWNER, "Сторож: условие выполнено")
        notify.store(A, "чужое")
        r = await self.client.get("/api/owner/inbox", headers=bearer(await self.login(A)))
        self.assertEqual(r.status, 403)
        r = await self.client.get("/api/owner/inbox?limit=abc", headers=bearer(await self.login(OWNER)))
        d = await r.json()
        self.assertEqual([m["text"] for m in d["items"]], ["Сторож: условие выполнено"])
        self.assertIn(d["channel"], ("inbox", "telegram+inbox"))


class NotConfigured(HttpBase):
    async def test_passkey_off_without_rp_id(self):
        r = await self.client.get("/api/auth/methods")
        self.assertFalse((await r.json())["passkey"])
        r = await self.client.post("/api/auth/passkey/login/options", json={}, headers=W)
        self.assertEqual(r.status, 503)


if __name__ == "__main__":
    unittest.main()
