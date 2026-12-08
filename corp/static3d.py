"""Раздача 3D-штаб-квартиры под /3d/ на том же origin, что и API (предложение для основной команды; в вашем коде не менялось).

Куда положить: `corp/static3d.py`. Подключение — две строки в `miniapp/server.py::create_app`, внутри блока
`if os.environ.get("CORP_API_ENABLED") == "1":` после `corp_api.setup(app)`:

    from corp import static3d
    static3d.setup(app)                       # включается только если задан CP_3D_DIR и каталог существует

Каталог: `CP_3D_DIR=/app/3d` (том `./3d:/app/3d:ro` в docker-compose). Внутри — `current -> releases/<build>`
(так откат = переключить ссылку, см. INSTALL_ROLLBACK_10_RU.md); допускается и обычный каталог со сборкой.

Что делает:
  * только GET/HEAD; только владелец/пользователь с сессией cookie `cp_session` и правом `corp.read` (как /api/3d/finance);
    гость: навигация (Accept: text/html) -> 302 на `/`, остальное -> 401 JSON; нет права -> 403;
  * ни каталогов, ни скрытых файлов, ни выхода из корня (resolve() + проверка префикса), ни симлинков наружу;
  * заголовки: CSP (минимум для three.js + Draco/wasm + blob), nosniff, Referrer-Policy, frame-ancestors 'self', Permissions-Policy;
  * кэш: HTML/JSON/модели — `no-cache` + ETag (браузер перепроверяет, 304 — версии файлов всегда согласованы);
    `assets/*` (имя с хэшем содержимого) — `private, max-age=31536000, immutable` (общие кэши не хранят);
  * `/3d/` -> app.html; `/3d/build.json` — идентификатор сборки и контрольные суммы (для проверки версии);
  * ничего не пишет на диск, не обращается к сети, не читает секреты.
"""
from __future__ import annotations

import logging
import mimetypes
import os
from pathlib import Path

from aiohttp import web

from core import roles
from miniapp.security import audit, client_ip

logger = logging.getLogger(__name__)

PREFIX = "/3d"
CSP = "; ".join([
    "default-src 'self'", "script-src 'self' 'wasm-unsafe-eval'", "worker-src 'self' blob:", "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:", "media-src 'self' blob:", "font-src 'self' data:", "connect-src 'self' data: blob:",
    "frame-ancestors 'self'", "base-uri 'none'", "object-src 'none'", "form-action 'self'"])
_TYPES = {".js": "application/javascript", ".mjs": "application/javascript", ".wasm": "application/wasm", ".glb": "model/gltf-binary",
          ".json": "application/json", ".css": "text/css", ".html": "text/html", ".hdr": "application/octet-stream", ".webp": "image/webp",
          ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml", ".woff2": "font/woff2", ".jsonl": "application/x-ndjson"}
_HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()", "Cross-Origin-Resource-Policy": "same-origin"}
PERMISSION = "corp.read"


def root_dir(env=None) -> Path | None:
    p = (env if env is not None else os.environ).get("CP_3D_DIR", "").strip()
    if not p:
        return None
    d = Path(p)
    # Раскладка установки: CP_3D_DIR/current -> releases/<build> (атомарное переключение и откат ссылкой).
    # Ссылка разрешается при КАЖДОМ запросе (_safe_file → resolve), поэтому переключение не требует перезапуска.
    if (d / "current").is_dir():
        return d / "current"
    return d if d.is_dir() else None


def _safe_file(root: Path, rel: str) -> Path | None:
    """Файл внутри корня без скрытых частей; иначе None."""
    parts = [x for x in rel.split("/") if x]
    if any(x in (".", "..") or x.startswith(".") or "\\" in x or "\x00" in x or ":" in x for x in parts):
        return None
    # ссылка current разрешается ОДИН раз за запрос: при двух разрешениях переключение релиза между ними
    # давало ложный «вне корня» → 404 у открытой вкладки (тест под непрерывным чтением на Linux)
    real_root = root.resolve()
    cand = (real_root / Path(*parts)).resolve() if parts else real_root
    try:
        cand.relative_to(real_root)
    except ValueError:
        return None
    return cand if cand.is_file() else None


#: сколько последних релизов просматривать при поиске хэшированного файла уже открытой (старой) сборки
KEEP_RELEASES = 3


def _previous_release_asset(releases: Path | None, rel: str) -> Path | None:
    """Переключение current атомарно (rename), но вкладка, открытая на старой сборке, позже догружает её
    хэшированные assets/*-<hash>.*. Их имена определяются содержимым (неизменяемы), поэтому безопасно отдать
    файл из одного из последних релизов в CP_3D_DIR/releases. Только assets с хэшем в имени, те же проверки пути."""
    if releases is None or not rel.startswith("assets/") or "-" not in Path(rel).stem:
        return None
    try:
        dirs = sorted((d for d in releases.iterdir() if d.is_dir() and not d.name.startswith(".")),
                      key=lambda d: d.stat().st_mtime, reverse=True)[:KEEP_RELEASES]
    except OSError:
        return None
    for d in dirs:
        f = _safe_file(d, rel)
        if f is not None:
            return f
    return None


def _wants_html(request: web.Request) -> bool:
    return "text/html" in request.headers.get("Accept", "") and request.headers.get("Sec-Fetch-Dest", "document") in ("document", "iframe")


async def handle(request: web.Request) -> web.StreamResponse:
    root: Path = request.app["static3d_root"]
    uid = request.get("uid")
    if not roles.can(uid, PERMISSION):
        audit("access.denied", actor_id=uid, channel="web", target=request.path, result="denied", ip=client_ip(request), details={"permission": PERMISSION, "area": "3d"})
        if uid is None and _wants_html(request):
            raise web.HTTPFound("/", headers={"Cache-Control": "no-store"})
        status, code, msg = (401, "auth_required", "Нужен вход.") if uid is None else (403, "forbidden", "Недостаточно прав.")
        return web.json_response({"ok": False, "error": msg, "code": code}, status=status, headers={"Cache-Control": "no-store"})
    rel = request.match_info.get("path", "")
    if rel in ("", "index"):
        rel = "app.html"
    f = _safe_file(root, rel)
    if f is None and rel.startswith("assets/"):
        f = _previous_release_asset(request.app.get("static3d_releases"), rel)
    if f is None:
        return web.json_response({"ok": False, "error": "Не найдено.", "code": "not_found"}, status=404, headers={"Cache-Control": "no-store"})
    ext = f.suffix.lower()
    h = dict(_HEADERS)
    h["Content-Type"] = _TYPES.get(ext) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
    if ext in (".html", ".json", ".jsonl"):
        h["Content-Type"] += "; charset=utf-8"
    immutable = rel.startswith("assets/") and any(c in f.stem for c in "-") and ext in (".js", ".css", ".wasm")
    # Только кэш браузера владельца: «private» запрещает общим кэшам (прокси/CDN) хранить и отдавать файлы без входа.
    h["Cache-Control"] = "private, max-age=31536000, immutable" if immutable else "private, no-cache"
    h["Vary"] = "Cookie"
    return web.FileResponse(f, headers=h)


async def redirect(request: web.Request) -> web.StreamResponse:
    raise web.HTTPFound(PREFIX + "/")


def setup(app: web.Application, env=None) -> bool:
    root = root_dir(env)
    if root is None:
        logger.info("3D: CP_3D_DIR не задан или каталога нет — раздача /3d/ выключена")
        return False
    app["static3d_root"] = root
    rels = root.parent / "releases" if root.name == "current" else None
    app["static3d_releases"] = rels if rels is not None and rels.is_dir() else None
    app.router.add_get(PREFIX, redirect)
    app.router.add_get(PREFIX + "/{path:.*}", handle)
    logger.info("3D: раздача %s из %s (только владелец/пользователь с сессией)", PREFIX, root)
    return True
