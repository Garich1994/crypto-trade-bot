"""Защита веб-API: сессии, CSRF, rate limiting, тяжёлые расчёты, валидация, ошибки.

Всё проверяется на сервере. Фронтенд может прятать кнопки, но права и лимиты
определяются только здесь и в core.roles / Safety Engine.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import re
import secrets
import time
from collections import OrderedDict

from aiohttp import web

from core import auth, roles
from core.audit import audit

logger = logging.getLogger(__name__)

SESSION_COOKIE = "cp_session"
CSRF_HEADER = "X-CP-Request"
#: Браузер шлёт отчёты CSP без наших заголовков — этот путь освобождён от проверки CSRF
#: (ничего не изменяет, только пишет строку в лог; ограничен rate limit и размером).
CSP_REPORT_PATH = "/api/csp-report"


# ------------------------------------------------------------------ Content Security Policy

def csp_mode() -> str:
    """enforce (по умолчанию) | report-only (только отчёты, без блокировки) | off."""
    m = os.environ.get("CSP_MODE", "enforce").strip().lower()
    return m if m in ("enforce", "report-only", "off") else "enforce"


def build_csp(widget: bool) -> str:
    """Политика для страницы. Источники — только те, что реально использует index.html:
    скрипт Telegram WebApp (telegram.org), локальный график (/vendor), потоки котировок
    Binance (WebSocket) и, если включён вход через сайт, Telegram Login Widget.

    'unsafe-inline' нужен, пока страница использует обработчики onclick="…" и встроенный
    скрипт (дизайн на этом этапе не менялся). Widget Telegram вычисляет строку data-onauth
    через eval, поэтому 'unsafe-eval' добавляется ТОЛЬКО если задан BOT_USERNAME.
    Реальная защита здесь — connect-src (данные нельзя отправить на чужой сервер),
    frame-ancestors (защита от встраивания), base-uri/object-src/form-action.
    """
    script = ["'self'", "'unsafe-inline'", "https://telegram.org"]
    if widget:
        script.append("'unsafe-eval'")
    d = [
        "default-src 'self'",
        "script-src " + " ".join(script),
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        # Браузер подключается к WS-потокам Binance напрямую — это показ данных источника пользователю.
        # Пока Source Policy не разрешает показ, CSP запрещает такие подключения на уровне браузера.
        "connect-src 'self'" + (" wss://data-stream.binance.vision wss://stream.binance.com:9443"
                                if _display_allowed() else ""),
        "frame-src " + ("https://oauth.telegram.org https://telegram.org" if widget else "'none'"),
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
        "base-uri 'none'",
        "object-src 'none'",
        "form-action 'self'",
        f"report-uri {CSP_REPORT_PATH}",
    ]
    return "; ".join(d)


def _display_allowed() -> bool:
    from core import data_policy  # noqa: PLC0415 — без цикла импорта при старте
    return data_policy.display_allowed()


def apply_security_headers(request: web.Request, resp: web.StreamResponse) -> None:
    """Общие заголовки; CSP — только для HTML-страницы."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    if is_https(request):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=15552000")
    mode = csp_mode()
    # FileResponse узнаёт content-type лишь при отправке, поэтому смотрим на путь страницы.
    if mode != "off" and request.path in ("/", "/index.html", "/tg", "/lab"):
        widget_fn = request.app.get("csp_widget")
        policy = build_csp(bool(widget_fn() if callable(widget_fn) else False))
        name = "Content-Security-Policy" + ("-Report-Only" if mode == "report-only" else "")
        resp.headers[name] = policy


# ------------------------------------------------------------------ ошибки/ответы

class ApiError(Exception):
    """Ожидаемая ошибка API с HTTP-статусом и безопасным текстом для клиента."""

    def __init__(self, status: int, message: str, code: str | None = None, **extra):
        self.status = status
        self.message = message
        self.code = code
        self.extra = extra
        super().__init__(message)


def json_resp(data, status: int = 200, headers: dict | None = None) -> web.Response:
    import json
    return web.json_response(data, status=status, headers=headers,
                             dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str))


def internal_error(exc: BaseException, where: str) -> web.Response:
    """Неожиданная ошибка: подробности — только в лог, клиенту — id ошибки."""
    err_id = secrets.token_hex(4)
    logger.error("API %s: необработанная ошибка [%s]", where, err_id, exc_info=exc)
    return json_resp({"ok": False, "error": "Внутренняя ошибка сервера.", "error_id": err_id},
                     status=500)


# ------------------------------------------------------------------ валидация

_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,16}USDT$")
_TFS = ("15m", "1h", "4h", "1d")
_SIDES = ("long", "short")


def v_symbol(raw, default: str | None = "BTCUSDT") -> str:
    s = (raw if raw not in (None, "") else default) or ""
    s = str(s).strip().upper()
    if not _SYMBOL_RE.match(s):
        raise ApiError(400, "Некорректная пара (ожидается тикер вида BTCUSDT).", "bad_symbol")
    return s


def v_tf(raw, default: str = "1h") -> str:
    t = str(raw or default).strip().lower()
    if t not in _TFS:
        raise ApiError(400, f"Неподдерживаемый таймфрейм. Доступны: {', '.join(_TFS)}.", "bad_tf")
    return t


def v_side(raw, default: str = "long") -> str:
    s = str(raw or default).strip().lower()
    if s not in _SIDES:
        raise ApiError(400, "Сторона должна быть long или short.", "bad_side")
    return s


def v_num(raw, name: str, *, lo: float = 0.0, hi: float = 1e12, optional: bool = False,
          default: float | None = None) -> float | None:
    if raw in (None, ""):
        if default is not None:
            return default
        if optional:
            return None
        raise ApiError(400, f"Нужен параметр {name}.", "missing_param")
    try:
        f = float(raw)
    except (TypeError, ValueError):
        raise ApiError(400, f"{name}: ожидается число.", "bad_number")
    if not math.isfinite(f) or f <= lo or f > hi:
        raise ApiError(400, f"{name}: значение вне допустимого диапазона.", "bad_range")
    return f


def v_int(raw, name: str, lo: int, hi: int, default: int) -> int:
    if raw in (None, ""):
        return default
    try:
        i = int(raw)
    except (TypeError, ValueError):
        raise ApiError(400, f"{name}: ожидается целое число.", "bad_number")
    return max(lo, min(hi, i))


# ------------------------------------------------------------------ клиент/сессия

def client_ip(request: web.Request) -> str:
    """IP клиента. X-Forwarded-For учитывается только от локального прокси (Caddy):
    наружу открыт лишь Caddy, бот-контейнер виден только во внутренней сети."""
    remote = request.remote or ""
    try:
        trusted = ipaddress.ip_address(remote).is_private or ipaddress.ip_address(remote).is_loopback
    except ValueError:
        trusted = False
    xff = request.headers.get("X-Forwarded-For", "")
    if trusted and xff:
        last = xff.split(",")[-1].strip()
        if last:
            return last[:64]
    return remote[:64] or "unknown"


def session_token(request: web.Request) -> str | None:
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        return h[7:].strip() or None
    return request.cookies.get(SESSION_COOKIE)


def is_https(request: web.Request) -> bool:
    return request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


def current_user(request: web.Request) -> int | None:
    return request.get("uid")


def require_user(request: web.Request) -> int:
    uid = request.get("uid")
    if uid is None:
        raise ApiError(401, "Нужен вход через Telegram.", "auth_required")
    return uid


def require_perm(request: web.Request, permission: str) -> int | None:
    uid = request.get("uid")
    if not roles.can(uid, permission):
        audit("access.denied", actor_id=uid, channel="web", target=request.path,
              result="denied", ip=client_ip(request), details={"permission": permission})
        if uid is None:
            raise ApiError(401, "Нужен вход через Telegram.", "auth_required")
        raise ApiError(403, "Недостаточно прав.", "forbidden")
    return uid


# ------------------------------------------------------------------ rate limiting

class RateLimiter:
    """Token bucket в памяти: ключ → (токены, время). Размер таблицы ограничен."""

    def __init__(self, max_keys: int = 20000):
        self._b: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._max = max_keys

    def hit(self, key: str, per_min: float, burst: float) -> tuple[bool, float]:
        now = time.monotonic()
        rate = per_min / 60.0
        tokens, last = self._b.get(key, (burst, now))
        tokens = min(burst, tokens + (now - last) * rate)
        if tokens >= 1.0:
            self._b[key] = (tokens - 1.0, now)
            self._b.move_to_end(key)
            ok, retry = True, 0.0
        else:
            self._b[key] = (tokens, now)
            ok, retry = False, (1.0 - tokens) / rate if rate > 0 else 60.0
        while len(self._b) > self._max:
            self._b.popitem(last=False)
        return ok, retry

    def reset(self) -> None:
        self._b.clear()


LIMITER = RateLimiter()


def _scale() -> float:
    try:
        return max(0.01, float(os.environ.get("RATE_LIMIT_SCALE", "1")))
    except ValueError:
        return 1.0


#: Класс запроса → (запросов в минуту, всплеск).
RATE_CLASSES = {
    "auth": (10, 5),
    "heavy": (6, 3),      # Монте-Карло
    "write": (20, 5),     # открытие позиций
    "api": (240, 60),
}


def rate_class(request: web.Request) -> str | None:
    p = request.path
    if not p.startswith("/api/"):
        return None
    if p.startswith("/api/auth/"):
        return "auth"
    if p == "/api/timemachine":
        return "heavy"
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        return "write"
    return "api"


_denied_logged: dict[str, float] = {}


@web.middleware
async def security_middleware(request: web.Request, handler):
    # 1. Сессия → проверенный uid (или гость). Фронтенду не доверяем.
    sess = None
    tok = session_token(request)
    if tok:
        try:
            sess = auth.get_session(tok)
        except Exception:  # noqa: BLE001
            logger.exception("Сессия: ошибка чтения")
    request["uid"] = sess["user_id"] if sess else None
    request["role"] = roles.role_of(request["uid"])
    request["session_token"] = tok if sess else None

    ip = client_ip(request)
    # 2. Rate limiting: по IP и (если вошёл) по пользователю.
    cls = rate_class(request)
    if cls:
        per_min, burst = RATE_CLASSES[cls]
        per_min *= _scale()
        burst = max(1.0, burst * _scale())
        keys = [f"{cls}:ip:{ip}"] + ([f"{cls}:u:{request['uid']}"] if request["uid"] else [])
        for k in keys:
            ok, retry = LIMITER.hit(k, per_min, burst)
            if not ok:
                now = time.monotonic()
                last = _denied_logged.get(k)
                if last is None or now - last > 60:  # monotonic() может быть < 60 сразу после загрузки ОС
                    _denied_logged[k] = now
                    if len(_denied_logged) > 5000:
                        _denied_logged.clear()
                    audit("rate_limit", actor_id=request["uid"], channel="web",
                          target=request.path, result="429", ip=ip, details={"class": cls})
                return json_resp({"ok": False, "error": "Слишком много запросов — подождите.",
                                  "code": "rate_limited", "retry_after": math.ceil(retry)},
                                 status=429, headers={"Retry-After": str(math.ceil(retry))})

    # 3. CSRF: изменяющие запросы — только со своим заголовком и своего Origin.
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path != CSP_REPORT_PATH:
        origin = request.headers.get("Origin")
        if request.headers.get(CSRF_HEADER) != "1":
            return json_resp({"ok": False, "error": "Запрос отклонён (CSRF).", "code": "csrf"},
                             status=403)
        if origin:
            from urllib.parse import urlsplit
            if urlsplit(origin).netloc.lower() != (request.host or "").lower():
                return json_resp({"ok": False, "error": "Чужой Origin.", "code": "csrf"},
                                 status=403)

    # 4. Обработчик + безопасные ошибки.
    try:
        resp = await handler(request)
    except ApiError as e:
        body = {"ok": False, "error": e.message}
        if e.code:
            body["code"] = e.code
        body.update(e.extra)
        resp = json_resp(body, status=e.status)
    except web.HTTPException:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        resp = internal_error(exc, request.path)

    apply_security_headers(request, resp)
    return resp


# ------------------------------------------------------------------ тяжёлые расчёты

class HeavyGuard:
    """Ограничение Монте-Карло: не больше N одновременно, очередь не длиннее Q,
    одинаковые запросы (тот же ключ) не считаются дважды — ждут общий результат."""

    def __init__(self, max_concurrent: int, max_queue: int):
        self.max_concurrent = max(1, max_concurrent)
        self.max_queue = max(0, max_queue)
        self._sem: asyncio.Semaphore | None = None
        self._loop = None
        self._inflight: dict = {}
        self.active = 0  # выполняются + ждут

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._loop is not loop:
            self._sem = asyncio.Semaphore(self.max_concurrent)
            self._loop = loop
            self._inflight = {}
            self.active = 0
        return self._sem

    async def run(self, key, factory):
        sem = self._semaphore()
        fut = self._inflight.get(key)
        if fut is not None:  # такой же расчёт уже идёт — ждём его, не считаем заново
            return await asyncio.shield(fut), True
        if self.active >= self.max_concurrent + self.max_queue:
            raise ApiError(503, "Сервер занят расчётами — повторите через минуту.", "busy",
                           retry_after=30)
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        self.active += 1
        try:
            async with sem:
                result = await factory()
            fut.set_result(result)
            return result, False
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()  # пометить как полученное (без warning)
            raise
        finally:
            self.active -= 1
            self._inflight.pop(key, None)


class LRUCache:
    """Кэш с TTL и ограничением размера (контроль памяти)."""

    def __init__(self, max_items: int, ttl: float):
        self.max_items = max_items
        self.ttl = ttl
        self._d: OrderedDict = OrderedDict()

    def get(self, key):
        item = self._d.get(key)
        if item is None:
            return None
        ts, val = item
        if time.monotonic() - ts > self.ttl:
            self._d.pop(key, None)
            return None
        self._d.move_to_end(key)
        return val

    def set(self, key, val) -> None:
        self._d[key] = (time.monotonic(), val)
        self._d.move_to_end(key)
        while len(self._d) > self.max_items:
            self._d.popitem(last=False)

    def clear(self) -> None:
        self._d.clear()

    def __len__(self) -> int:
        return len(self._d)
