"""Вход владельца без Telegram: passkeys (WebAuthn), коды восстановления, одноразовая ссылка с сервера.

Все пути `/api/auth/*` идут через класс rate limit «auth» (10 в минуту, всплеск 5, по IP); изменяющие запросы —
через CSRF-проверку middleware. Каждый вход, отказ, регистрация и отзыв — в журнал аудита.
Сессия — та же серверная (`core.auth.create_session`) и тот же id владельца, что у входа через Telegram:
права, данные, виртуальные счета и корпорация не меняются.

Также: веб-кнопка аварийной остановки внутреннего брокерского контура (`killswitch.engage`, только владелец).
"""
from __future__ import annotations

import asyncio

from aiohttp import web

from core import auth as core_auth
from core import passkeys as PK
from core import roles
from core.audit import audit
from miniapp.security import SESSION_COOKIE, ApiError, client_ip, is_https, json_resp, require_perm


async def _body(request: web.Request) -> dict:
    try:
        b = await request.json()
    except web.HTTPException:
        raise
    except Exception:  # noqa: BLE001
        raise ApiError(400, "Тело запроса — JSON.", "bad_json")
    if not isinstance(b, dict):
        raise ApiError(400, "Тело запроса — JSON-объект.", "bad_json")
    return b


def _err(request, exc: PK.PasskeyError, action: str, uid=None):
    audit(action, actor_id=uid, channel="web", result=exc.code, ip=client_ip(request))
    return ApiError(exc.status, str(exc), exc.code)


def _session(request: web.Request, uid: int, method: str, extra: dict | None = None) -> web.Response:
    if roles.role_of(uid) != roles.OWNER:                 # passkey и коды есть только у владельца; на всякий случай
        audit("auth.fail", actor_id=uid, channel="web", result="not_owner", ip=client_ip(request),
              details={"method": method})
        raise ApiError(403, "Этот способ входа — только для владельца.", "forbidden")
    token = core_auth.create_session(uid, method)
    audit("auth.login", actor_id=uid, channel="web", result="ok", ip=client_ip(request), details={"method": method})
    resp = json_resp({"ok": True, "user": {"id": uid}, "role": roles.role_of(uid), "token": token,
                      "expires_in": core_auth.session_ttl(), **(extra or {})})
    resp.set_cookie(SESSION_COOKIE, token, max_age=core_auth.session_ttl(), httponly=True,
                    secure=is_https(request), samesite="Lax", path="/")
    return resp


def _owner_or_token(request: web.Request, body: dict, *, consume: bool) -> tuple[int, str]:
    """Кто регистрирует passkey: владелец из действующей сессии или по одноразовой ссылке с сервера."""
    uid = request.get("uid")
    if uid is not None and roles.role_of(uid) == roles.OWNER:
        return int(uid), "session"
    tok = str(body.get("enroll_token") or "")
    if not tok:
        audit("access.denied", actor_id=uid, channel="web", target=request.path, result="denied",
              ip=client_ip(request), details={"permission": "passkey.register"})
        raise ApiError(401 if uid is None else 403, "Добавить passkey может только владелец.", "forbidden")
    try:
        return (PK.consume_enroll_token(tok) if consume else PK.peek_enroll_token(tok)), "enroll_link"
    except PK.PasskeyError as e:
        raise _err(request, e, "auth.enroll_fail", uid) from None


# ------------------------------------------------------------------ handlers
async def status(request: web.Request) -> web.Response:
    """GET /api/auth/methods — какие способы входа включены на сервере (для страницы входа)."""
    # вход через Telegram проверяет подпись ключом бота — работает, пока задан BOT_TOKEN (даже без polling)
    return json_resp({"ok": True, "passkey": PK.enabled(), "telegram": _telegram_on(polling=False)})


async def login_options(request: web.Request) -> web.Response:
    try:
        opts = await asyncio.to_thread(PK.authentication_options)
    except PK.PasskeyError as e:
        raise ApiError(e.status, str(e), e.code) from None
    return json_resp({"ok": True, "options": opts})


async def login(request: web.Request) -> web.Response:
    body = await _body(request)
    try:
        uid = await asyncio.to_thread(PK.authenticate, body.get("credential") or {})
    except PK.PasskeyError as e:
        raise _err(request, e, "auth.fail") from None
    return _session(request, uid, "passkey")


async def register_options(request: web.Request) -> web.Response:
    body = await _body(request)
    uid, how = _owner_or_token(request, body, consume=False)
    try:
        opts = await asyncio.to_thread(PK.registration_options, uid)
    except PK.PasskeyError as e:
        raise ApiError(e.status, str(e), e.code) from None
    return json_resp({"ok": True, "options": opts, "via": how})


async def register(request: web.Request) -> web.Response:
    body = await _body(request)
    uid, how = _owner_or_token(request, body, consume=False)
    tok = str(body.get("enroll_token")) if how == "enroll_link" else None
    try:
        # ссылка расходуется в той же транзакции, что и запись passkey (core.passkeys.register)
        res = await asyncio.to_thread(lambda: PK.register(uid, body.get("credential") or {},
                                                          str(body.get("label") or ""), enroll_token=tok))
    except PK.PasskeyError as e:
        raise _err(request, e, "auth.passkey_register_fail", uid) from None
    audit("auth.passkey_register", actor_id=uid, channel="web", result="ok", ip=client_ip(request),
          details={"via": how, "first": res["recovery_codes"] is not None})
    extra = {"recovery_codes": res["recovery_codes"]}
    if how == "enroll_link":                                  # ссылка с сервера → сразу вход новым ключом
        return _session(request, uid, "passkey_enroll", extra)
    return json_resp({"ok": True, **extra})


async def recovery(request: web.Request) -> web.Response:
    body = await _body(request)
    try:
        uid = await asyncio.to_thread(PK.use_recovery_code, str(body.get("code") or ""))
    except PK.PasskeyError as e:
        raise _err(request, e, "auth.recovery_fail") from None
    return _session(request, uid, "recovery_code", {"recovery_left": PK.recovery_left(uid)})


async def my_passkeys(request: web.Request) -> web.Response:
    uid = require_perm(request, "killswitch.engage")          # owner-only: то же право, что у владельца
    return json_resp({"ok": True, "passkeys": PK.list_passkeys(uid), "recovery_left": PK.recovery_left(uid),
                      "enabled": PK.enabled()})


async def revoke_passkey(request: web.Request) -> web.Response:
    uid = require_perm(request, "killswitch.engage")
    body = await _body(request)
    ok = PK.revoke(uid, str(body.get("credential_ref") or ""))
    audit("auth.passkey_revoke", actor_id=uid, channel="web", result="ok" if ok else "not_found",
          ip=client_ip(request))
    if not ok:
        raise ApiError(404, "Такой passkey не найден.", "not_found")
    return json_resp({"ok": True})


async def new_codes(request: web.Request) -> web.Response:
    uid = require_perm(request, "killswitch.engage")
    if not any(not p["revoked"] for p in PK.list_passkeys(uid)):
        raise ApiError(409, "Сначала добавьте passkey — коды восстановления выдаются к нему.", "no_passkey")
    codes = PK.new_recovery_codes(uid)
    audit("auth.recovery_codes_reissue", actor_id=uid, channel="web", result="ok", ip=client_ip(request))
    return json_resp({"ok": True, "recovery_codes": codes})


async def killswitch_engage(request: web.Request) -> web.Response:
    """POST /api/owner/killswitch — аварийная остановка внутреннего брокерского контура (виртуального).
    Торговый отдел MT5 работает на ПК владельца: его остановка — локальная команда (см. раздел Risk)."""
    uid = require_perm(request, "killswitch.engage")
    from agents.broker_agent import broker
    broker.engage_killswitch(uid)
    audit("killswitch.engage", actor_id=uid, channel="web", result="on", ip=client_ip(request))
    return json_resp({"ok": True, "killswitch": "on", "scope": "internal",
                      "note": "Внутренний контур остановлен. Снятие — BROKER_KILLSWITCH_RESET=1 в .env и перезапуск."})


async def killswitch_status(request: web.Request) -> web.Response:
    require_perm(request, "killswitch.engage")
    from agents.broker_agent import broker
    return json_resp({"ok": True, "internal": "on" if broker.is_killed() else "off",
                      "mt5_remote_stop": False,
                      "mt5_note": "Торговый отдел MT5 работает на ПК владельца; остановка — локальной командой."})


async def inbox(request: web.Request) -> web.Response:
    """GET /api/owner/inbox — уведомления владельца (Сторож, исполнение виртуальных позиций, дайджест) прямо на
    платформе: в режиме без Telegram — единственный канал, с Telegram — копия отправленного."""
    uid = require_perm(request, "killswitch.engage")
    try:
        limit = int(request.query.get("limit", "30"))
    except ValueError:
        limit = 30
    from core import notify
    items = await asyncio.to_thread(notify.recent, uid, max(1, min(limit, 100)))
    return json_resp({"ok": True, "items": items,
                      "channel": "telegram+inbox" if _telegram_on() else "inbox"})


def _telegram_on(polling: bool = True) -> bool:
    from core.config import require_bot_token, telegram_enabled
    if polling and not telegram_enabled():
        return False
    try:
        return bool(require_bot_token())
    except RuntimeError:
        return False


def setup(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/auth/methods", status)
    r.add_post("/api/auth/passkey/login/options", login_options)
    r.add_post("/api/auth/passkey/login", login)
    r.add_post("/api/auth/passkey/register/options", register_options)
    r.add_post("/api/auth/passkey/register", register)
    r.add_post("/api/auth/recovery", recovery)
    r.add_get("/api/owner/passkeys", my_passkeys)
    r.add_post("/api/owner/passkeys/revoke", revoke_passkey)
    r.add_post("/api/owner/recovery-codes", new_codes)
    r.add_get("/api/owner/killswitch", killswitch_status)
    r.add_get("/api/owner/inbox", inbox)
    r.add_post("/api/owner/killswitch", killswitch_engage)
