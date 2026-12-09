"""Самостоятельный вход владельца: passkeys (WebAuthn) без собственной криптографии.

Проверку подписей, attestation и challenge выполняет библиотека py_webauthn (Duo Labs, `webauthn`), мы только
храним данные и применяем правила доступа:

- Учётная запись не создаётся заново: passkey привязывается к уже существующему владельцу (его числовой id —
  тот же, что в ролях, аудите, виртуальных счетах и корпорации). Права и данные не меняются.
- Публичной регистрации нет: добавить passkey может только роль owner — из действующей сессии (вход Telegram
  или другой passkey) или по одноразовой ссылке, которую владелец создаёт на сервере (`scripts/owner_access.py`).
- Восстановление: 10 одноразовых кодов (хранятся только хешами), выдаются один раз при первом passkey; после
  10 неудачных попыток за час вход по кодам блокируется на час. Плюс прежний вход Telegram и ссылка с сервера.
- Challenge одноразовый, живёт 5 минут; счётчик подписи растёт (защита от клонирования ключа).
- Все события — в журнал аудита (core.audit) вызывающей стороной.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from contextlib import contextmanager

from core.db import CORE_DB

CHALLENGE_TTL_S = 300
ENROLL_TTL_S = 900
RECOVERY_CODES = 10
LOCK_FAILS, LOCK_WINDOW_S = 10, 3600
RP_NAME = "CryptoPilot AI"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_passkeys (
    credential_id TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    public_key    BLOB NOT NULL,
    sign_count    INTEGER NOT NULL DEFAULT 0,
    transports    TEXT,
    label         TEXT,
    created_at    REAL NOT NULL,
    last_used     REAL,
    revoked_at    REAL
);
CREATE TABLE IF NOT EXISTS auth_challenges (
    challenge_hash TEXT PRIMARY KEY,
    kind           TEXT NOT NULL,
    user_id        INTEGER,
    challenge      BLOB NOT NULL,
    expires_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS owner_recovery_codes (
    code_hash  TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    created_at REAL NOT NULL,
    used_at    REAL
);
CREATE TABLE IF NOT EXISTS owner_enroll_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    expires_at REAL NOT NULL,
    used_at    REAL
);
CREATE TABLE IF NOT EXISTS auth_failures (
    ts   REAL NOT NULL,
    kind TEXT NOT NULL
);
"""


class PasskeyError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code, self.status = code, status
        super().__init__(message)


def _h(x: bytes | str) -> str:
    return hashlib.sha256(x if isinstance(x, bytes) else x.encode()).hexdigest()


def _con():
    con = CORE_DB.connect()
    con.executescript(_SCHEMA)
    return con


@contextmanager
def _atomic():
    """Транзакция с блокировкой записи с самого начала (BEGIN IMMEDIATE): проверка одноразовых данных и их
    расходование выполняются как одна операция — параллельный запрос ждёт и видит уже израсходованное."""
    con = _con()
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()


# ------------------------------------------------------------------ настройки RP
def rp_id(env=None) -> str | None:
    e = env if env is not None else os.environ
    v = (e.get("WEBAUTHN_RP_ID") or e.get("DOMAIN") or "").strip().lower()
    return v if v and v not in ("staging.invalid",) else None


def origins(env=None) -> list[str]:
    e = env if env is not None else os.environ
    raw = (e.get("WEBAUTHN_ORIGINS") or "").strip()
    if raw:
        return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    rid = rp_id(e)
    return [f"https://{rid}"] if rid else []


def enabled(env=None) -> bool:
    return bool(rp_id(env) and origins(env))


def _need_enabled():
    if not enabled():
        raise PasskeyError("passkey_not_configured", "Вход по passkey не настроен на сервере (WEBAUTHN_RP_ID).", 503)


# ------------------------------------------------------------------ challenge
def _put_challenge(kind: str, user_id: int | None, challenge: bytes, now: float) -> None:
    with _con() as con:
        con.execute("DELETE FROM auth_challenges WHERE expires_at < ?", (now,))
        con.execute("INSERT INTO auth_challenges VALUES (?,?,?,?,?)",
                    (_h(challenge), kind, user_id, challenge, now + CHALLENGE_TTL_S))


def _take_challenge(kind: str, client_data_b64: str, now: float) -> dict:
    """Challenge берётся из clientDataJSON ответа и тут же удаляется (одноразовый)."""
    from webauthn.helpers import base64url_to_bytes
    try:
        cd = json.loads(base64url_to_bytes(client_data_b64))
        ch = base64url_to_bytes(cd["challenge"])
    except Exception:  # noqa: BLE001
        raise PasskeyError("bad_credential", "Ответ ключа не распознан.") from None
    with _atomic() as con:
        row = con.execute("SELECT kind, user_id, challenge, expires_at FROM auth_challenges WHERE challenge_hash=?",
                          (_h(ch),)).fetchone()
        taken = con.execute("DELETE FROM auth_challenges WHERE challenge_hash=?", (_h(ch),)).rowcount == 1
    if not row or not taken or row[0] != kind or row[3] < now:
        raise PasskeyError("challenge_expired", "Запрос устарел или уже использован — начните вход заново.", 401)
    return {"user_id": row[1], "challenge": row[2]}


# ------------------------------------------------------------------ регистрация (только владелец)
def registration_options(user_id: int, display: str = "Владелец", now: float | None = None) -> dict:
    _need_enabled()
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                          ResidentKeyRequirement, UserVerificationRequirement)
    now = time.time() if now is None else now
    with _con() as con:
        existing = [r[0] for r in con.execute("SELECT credential_id FROM owner_passkeys WHERE user_id=? AND "
                                              "revoked_at IS NULL", (int(user_id),))]
    from webauthn.helpers import base64url_to_bytes
    opts = generate_registration_options(
        rp_id=rp_id(), rp_name=RP_NAME, user_id=hashlib.sha256(f"cp-owner:{int(user_id)}".encode()).digest(),
        user_name="owner", user_display_name=display,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(c)) for c in existing],
        timeout=CHALLENGE_TTL_S * 1000)
    _put_challenge("reg", int(user_id), opts.challenge, now)
    return json.loads(options_to_json(opts))


def register(user_id: int, credential: dict, label: str = "", now: float | None = None, *,
             enroll_token: str | None = None) -> dict:
    """Проверить ответ ключа и сохранить passkey. Первый passkey владельца выдаёт коды восстановления (один раз).
    Если передана ссылка с сервера (`enroll_token`), она расходуется В ТОЙ ЖЕ транзакции, что и запись passkey:
    два параллельных запроса с одной ссылкой не создадут два ключа."""
    _need_enabled()
    from webauthn import verify_registration_response
    from webauthn.helpers import bytes_to_base64url
    now = time.time() if now is None else now
    ch = _take_challenge("reg", ((credential or {}).get("response") or {}).get("clientDataJSON") or "", now)
    if ch["user_id"] != int(user_id):
        raise PasskeyError("challenge_mismatch", "Запрос регистрации выдан другой сессии.", 401)
    try:
        v = verify_registration_response(credential=credential, expected_challenge=ch["challenge"],
                                         expected_rp_id=rp_id(), expected_origin=origins(),
                                         require_user_verification=True)
    except Exception as exc:  # noqa: BLE001 — библиотека бросает разные классы ошибок
        raise PasskeyError("verification_failed", f"Ключ не прошёл проверку: {type(exc).__name__}", 401) from None
    cid = bytes_to_base64url(v.credential_id)
    transports = (credential.get("response") or {}).get("transports") or []
    codes = None
    with _atomic() as con:
        if enroll_token is not None:
            tok_uid = _consume_token_in(con, enroll_token, now)
            if tok_uid is None or tok_uid != int(user_id):
                bad_token = True
            else:
                bad_token = False
        else:
            bad_token = False
        if not bad_token:
            first = not con.execute("SELECT 1 FROM owner_passkeys WHERE user_id=? AND revoked_at IS NULL",
                                    (int(user_id),)).fetchone()
            con.execute("INSERT INTO owner_passkeys (credential_id, user_id, public_key, sign_count, transports, "
                        "label, created_at) VALUES (?,?,?,?,?,?,?)",
                        (cid, int(user_id), v.credential_public_key, int(v.sign_count), json.dumps(transports),
                         (label or "passkey")[:60], now))
            if first:
                codes = _new_codes_in(con, user_id, now)
    if bad_token:
        fail("enroll", now)
        raise PasskeyError("bad_enroll_token", "Ссылка недействительна, устарела или уже использована.", 401)
    return {"credential_id": cid, "recovery_codes": codes}


# ------------------------------------------------------------------ вход
def authentication_options(now: float | None = None) -> dict:
    """Вход без имени пользователя: браузер сам предлагает сохранённый passkey этого сайта."""
    _need_enabled()
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement
    now = time.time() if now is None else now
    opts = generate_authentication_options(rp_id=rp_id(), user_verification=UserVerificationRequirement.REQUIRED,
                                           timeout=CHALLENGE_TTL_S * 1000)
    _put_challenge("auth", None, opts.challenge, now)
    return json.loads(options_to_json(opts))


def authenticate(credential: dict, now: float | None = None) -> int:
    """Проверить подпись ключа; вернуть id владельца. Отозванный или неизвестный ключ — отказ."""
    _need_enabled()
    from webauthn import verify_authentication_response
    now = time.time() if now is None else now
    ch = _take_challenge("auth", ((credential or {}).get("response") or {}).get("clientDataJSON") or "", now)
    cid = str((credential or {}).get("id") or "")
    with _con() as con:
        row = con.execute("SELECT user_id, public_key, sign_count FROM owner_passkeys WHERE credential_id=? AND "
                          "revoked_at IS NULL", (cid,)).fetchone()
    if not row:
        fail("passkey", now)
        raise PasskeyError("unknown_credential", "Этот passkey не зарегистрирован или отозван.", 401)
    try:
        v = verify_authentication_response(credential=credential, expected_challenge=ch["challenge"],
                                           expected_rp_id=rp_id(), expected_origin=origins(),
                                           credential_public_key=row[1], credential_current_sign_count=row[2],
                                           require_user_verification=True)
    except Exception as exc:  # noqa: BLE001
        fail("passkey", now)
        raise PasskeyError("verification_failed", f"Подпись ключа не прошла проверку: {type(exc).__name__}",
                           401) from None
    with _con() as con:
        con.execute("UPDATE owner_passkeys SET sign_count=MAX(sign_count, ?), last_used=? WHERE credential_id=?",
                    (int(v.new_sign_count), now, cid))
    return int(row[0])


def list_passkeys(user_id: int) -> list[dict]:
    with _con() as con:
        rows = con.execute("SELECT credential_id, label, created_at, last_used, revoked_at FROM owner_passkeys "
                           "WHERE user_id=? ORDER BY created_at", (int(user_id),)).fetchall()
    return [{"id": r[0][:12], "credential_ref": _h(r[0])[:16], "label": r[1], "created_at": r[2], "last_used": r[3],
             "revoked": r[4] is not None} for r in rows]


def revoke(user_id: int, credential_ref: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _con() as con:
        for (cid,) in con.execute("SELECT credential_id FROM owner_passkeys WHERE user_id=? AND revoked_at IS NULL",
                                  (int(user_id),)).fetchall():
            if _h(cid)[:16] == credential_ref:
                con.execute("UPDATE owner_passkeys SET revoked_at=? WHERE credential_id=?", (now, cid))
                return True
    return False


# ------------------------------------------------------------------ восстановление и одноразовые ссылки
def _code() -> str:
    raw = secrets.token_hex(10).upper()                       # 80 бит
    return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


def _norm(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def _new_codes_in(con, user_id: int, now: float) -> list[str]:
    codes = [_code() for _ in range(RECOVERY_CODES)]
    con.execute("DELETE FROM owner_recovery_codes WHERE user_id=? AND used_at IS NULL", (int(user_id),))
    con.executemany("INSERT INTO owner_recovery_codes VALUES (?,?,?,NULL)",
                    [(_h(_norm(c)), int(user_id), now) for c in codes])
    return codes


def new_recovery_codes(user_id: int, now: float | None = None) -> list[str]:
    """Новый набор кодов; прежние неиспользованные коды владельца перестают действовать."""
    now = time.time() if now is None else now
    with _atomic() as con:
        return _new_codes_in(con, user_id, now)


def fail(kind: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with _con() as con:
        con.execute("DELETE FROM auth_failures WHERE ts < ?", (now - 7 * 86400,))
        con.execute("INSERT INTO auth_failures VALUES (?,?)", (now, kind))


def locked(kind: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _con() as con:
        n = con.execute("SELECT COUNT(*) FROM auth_failures WHERE kind=? AND ts >= ?",
                        (kind, now - LOCK_WINDOW_S)).fetchone()[0]
    return n >= LOCK_FAILS


def use_recovery_code(code: str, now: float | None = None) -> int:
    """Проверка блокировки, проверка кода, его расходование и учёт неудачи — одна транзакция: параллельные
    запросы с одним кодом не войдут дважды, и перебор не обгонит счётчик неудач."""
    now = time.time() if now is None else now
    h = _h(_norm(code))
    uid, is_locked = None, False
    with _atomic() as con:
        n = con.execute("SELECT COUNT(*) FROM auth_failures WHERE kind='recovery' AND ts >= ?",
                        (now - LOCK_WINDOW_S,)).fetchone()[0]
        if n >= LOCK_FAILS:
            is_locked = True
        else:
            row = con.execute("SELECT user_id FROM owner_recovery_codes WHERE code_hash=? AND used_at IS NULL",
                              (h,)).fetchone()
            if row and con.execute("UPDATE owner_recovery_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                                   (now, h)).rowcount == 1:
                uid = int(row[0])
            else:
                con.execute("INSERT INTO auth_failures VALUES (?,?)", (now, "recovery"))
    if is_locked:
        raise PasskeyError("locked", "Слишком много неудачных попыток — вход по кодам временно заблокирован (1 час).",
                           429)
    if uid is None:
        raise PasskeyError("bad_code", "Код не подходит или уже использован.", 401)
    return uid


def unlock(kind: str | None = None) -> int:
    """Снять блокировку после перебора (команда владельца на сервере: owner_access.py unlock)."""
    with _atomic() as con:
        if kind:
            return con.execute("DELETE FROM auth_failures WHERE kind=?", (kind,)).rowcount
        return con.execute("DELETE FROM auth_failures").rowcount


def recovery_left(user_id: int) -> int:
    with _con() as con:
        return con.execute("SELECT COUNT(*) FROM owner_recovery_codes WHERE user_id=? AND used_at IS NULL",
                           (int(user_id),)).fetchone()[0]


def new_enroll_token(user_id: int, now: float | None = None) -> str:
    now = time.time() if now is None else now
    tok = secrets.token_urlsafe(24)
    with _con() as con:
        con.execute("DELETE FROM owner_enroll_tokens WHERE expires_at < ?", (now - 86400,))
        con.execute("INSERT INTO owner_enroll_tokens VALUES (?,?,?,NULL)", (_h(tok), int(user_id), now + ENROLL_TTL_S))
    return tok


def peek_enroll_token(tok: str, now: float | None = None) -> int:
    """Проверить ссылку (не расходуя): для выдачи параметров регистрации."""
    now = time.time() if now is None else now
    with _con() as con:
        row = con.execute("SELECT user_id, expires_at, used_at FROM owner_enroll_tokens WHERE token_hash=?",
                          (_h(str(tok or "")),)).fetchone()
    if not row or row[2] is not None or row[1] < now:
        fail("enroll", now)
        raise PasskeyError("bad_enroll_token", "Ссылка недействительна, устарела или уже использована.", 401)
    return int(row[0])


def _consume_token_in(con, tok: str, now: float) -> int | None:
    """Израсходовать ссылку внутри уже открытой транзакции: условное обновление — ровно один победитель."""
    h = _h(str(tok or ""))
    row = con.execute("SELECT user_id FROM owner_enroll_tokens WHERE token_hash=?", (h,)).fetchone()
    n = con.execute("UPDATE owner_enroll_tokens SET used_at=? WHERE token_hash=? AND used_at IS NULL AND expires_at>=?",
                    (now, h, now)).rowcount
    return int(row[0]) if row and n == 1 else None


def consume_enroll_token(tok: str, now: float | None = None) -> int:
    now = time.time() if now is None else now
    with _atomic() as con:
        uid = _consume_token_in(con, tok, now)
    if uid is None:
        fail("enroll", now)
        raise PasskeyError("bad_enroll_token", "Ссылка недействительна, устарела или уже использована.", 401)
    return uid
