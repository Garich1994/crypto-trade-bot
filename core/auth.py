"""Серверная авторизация: подпись Telegram + серверные сессии.

Ни одному user_id с фронтенда сервер не верит. Идентичность появляется только
из одной из двух ПРОВЕРЕННЫХ подписей:

1. Telegram Mini App initData (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app):
   secret = HMAC_SHA256(key="WebAppData", msg=BOT_TOKEN)
   hash   = HMAC_SHA256(key=secret, msg=data_check_string)
2. Telegram Login Widget (core.telegram.org/widgets/login#checking-authorization):
   secret = SHA256(BOT_TOKEN)
   hash   = HMAC_SHA256(key=secret, msg=data_check_string)

data_check_string — все поля, кроме hash, отсортированные, "k=v" через "\n".
Обе подписи дополнительно проверяются на срок (auth_date не старше
AUTH_MAX_AGE_SEC, по умолчанию сутки; из будущего — не более 60 с).

После проверки выдаётся серверная сессия: случайный токен 256 бит, в базе
хранится только его SHA-256 (утечка базы не даёт рабочих токенов). Сессия имеет
срок (SESSION_TTL_HOURS, по умолчанию 168 ч) и отзывается при выходе.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import parse_qsl

from core.db import CORE_DB

_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    method      TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    revoked_at  REAL,
    last_seen   REAL
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
"""

_FUTURE_SKEW = 60  # секунд допуска на рассинхрон часов


class AuthError(Exception):
    """Подпись/срок не прошли проверку. code — машинный код для тестов и аудита."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def max_auth_age() -> int:
    try:
        return max(60, int(os.environ.get("AUTH_MAX_AGE_SEC", "86400")))
    except ValueError:
        return 86400


def session_ttl() -> int:
    try:
        return max(300, int(float(os.environ.get("SESSION_TTL_HOURS", "168")) * 3600))
    except ValueError:
        return 168 * 3600


def _check_age(auth_date, now: float | None) -> int:
    try:
        ad = int(auth_date)
    except (TypeError, ValueError):
        raise AuthError("bad_auth_date", "Нет корректной даты авторизации.")
    now = time.time() if now is None else now
    if ad > now + _FUTURE_SKEW:
        raise AuthError("future_auth_date", "Дата авторизации из будущего.")
    if now - ad > max_auth_age():
        raise AuthError("expired", "Авторизационные данные устарели — войдите заново.")
    return ad


def _dcs(fields: dict) -> str:
    return "\n".join(f"{k}={fields[k]}" for k in sorted(fields) if k != "hash")


def verify_webapp_init_data(init_data: str, bot_token: str, now: float | None = None) -> dict:
    """Проверить initData Mini App. Вернуть {'user_id', 'user', 'auth_date'}."""
    if not bot_token:
        raise AuthError("not_configured", "Авторизация не настроена на сервере.")
    if not isinstance(init_data, str) or not init_data or len(init_data) > 4096:
        raise AuthError("bad_format", "Пустые или слишком длинные данные авторизации.")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise AuthError("bad_format", "Некорректный формат initData.")
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise AuthError("bad_format", "Повторяющиеся поля в initData.")
    received = fields.get("hash", "")
    if not received:
        raise AuthError("no_hash", "Нет подписи initData.")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, _dcs(fields).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received.lower()):
        raise AuthError("bad_signature", "Подпись initData не прошла проверку.")
    ad = _check_age(fields.get("auth_date"), now)
    try:
        user = json.loads(fields.get("user", ""))
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        raise AuthError("no_user", "В initData нет пользователя.")
    return {"user_id": uid, "user": user, "auth_date": ad}


_WIDGET_FIELDS = ("id", "first_name", "last_name", "username", "photo_url", "auth_date", "hash")


def verify_login_widget(data: dict, bot_token: str, now: float | None = None) -> dict:
    """Проверить данные Telegram Login Widget. Вернуть {'user_id', 'user', 'auth_date'}."""
    if not bot_token:
        raise AuthError("not_configured", "Авторизация не настроена на сервере.")
    if not isinstance(data, dict):
        raise AuthError("bad_format", "Некорректные данные входа.")
    fields = {k: str(v) for k, v in data.items() if k in _WIDGET_FIELDS and v is not None}
    received = fields.get("hash", "")
    if not received or "id" not in fields:
        raise AuthError("no_hash", "Нет подписи данных входа.")
    secret = hashlib.sha256(bot_token.encode()).digest()
    calc = hmac.new(secret, _dcs(fields).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received.lower()):
        raise AuthError("bad_signature", "Подпись данных входа не прошла проверку.")
    ad = _check_age(fields.get("auth_date"), now)
    try:
        uid = int(fields["id"])
    except ValueError:
        raise AuthError("no_user", "Некорректный id пользователя.")
    user = {k: fields[k] for k in ("first_name", "last_name", "username") if k in fields}
    user["id"] = uid
    return {"user_id": uid, "user": user, "auth_date": ad}


# ------------------------------------------------------------------ сессии

def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _con():
    con = CORE_DB.connect()
    con.executescript(_SCHEMA)
    return con


def create_session(user_id: int, method: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    token = secrets.token_urlsafe(32)
    with _con() as con:
        con.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, method, created_at, expires_at, "
            "last_seen) VALUES (?,?,?,?,?,?)",
            (_h(token), int(user_id), method, now, now + session_ttl(), now))
        # Уборка: протухшие сессии старше 30 дней удаляем (это не пользовательские данные).
        con.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now - 30 * 86400,))
    return token


def get_session(token: str | None, now: float | None = None) -> dict | None:
    """Активная сессия по токену или None (нет, просрочена, отозвана)."""
    if not token or not isinstance(token, str) or len(token) > 200:
        return None
    now = time.time() if now is None else now
    with _con() as con:
        row = con.execute("SELECT * FROM auth_sessions WHERE token_hash = ?",
                          (_h(token),)).fetchone()
        if row is None or row["revoked_at"] is not None or row["expires_at"] <= now:
            return None
        if not row["last_seen"] or now - row["last_seen"] > 60:
            con.execute("UPDATE auth_sessions SET last_seen=? WHERE token_hash=?",
                        (now, _h(token)))
    return {"user_id": int(row["user_id"]), "method": row["method"],
            "expires_at": row["expires_at"]}


def revoke_session(token: str | None) -> bool:
    if not token:
        return False
    with _con() as con:
        cur = con.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
            (time.time(), _h(token)))
    return cur.rowcount > 0


def revoke_all(user_id: int) -> int:
    with _con() as con:
        cur = con.execute(
            "UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
            (time.time(), int(user_id)))
    return cur.rowcount
