"""HTTP анализа скриншота графика. Только владелец; картинка разбирается в памяти и нигде не сохраняется.

POST /api/owner/terminal/shot?symbol=&tf= — тело запроса: картинка PNG, JPEG или WebP до 8 МБ
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time

from aiohttp import web

from miniapp.security import ApiError, audit, client_ip, json_resp
from signal_desk import engine as E
from signal_desk import futures as F
from signal_desk import shot, shot_read
from signal_desk.api import NO_STORE, _owner

log = logging.getLogger(__name__)
LOOK_BACK = {"15m": 1000, "1h": 900, "4h": 500, "1d": 300}     # среди скольких последних свечей ищется участок
_BUSY = asyncio.Lock()


async def _image(request: web.Request) -> bytes:
    """Тело запроса частями со своим пределом: общий предел сервера (64 КБ) для остальных адресов не меняется."""
    data = bytearray()
    async for part in request.content.iter_chunked(64 * 1024):
        data += part
        if len(data) > shot_read.MAX_BYTES:
            raise ApiError(413, f"Файл больше {shot_read.MAX_BYTES // 1024 // 1024} МБ.", "too_large")
    return bytes(data)


def _rows(uid: int, symbol: str, tf: str) -> tuple[list, str | None]:
    """(свечи, источник): Kraken (не больше 720 последних свечей), а если он не ответил — резерв Alpaca."""
    from market_data import source_policy
    from signal_desk import kraken_public as KP
    now = int(time.time() * 1000)
    feed = KP.Feed()
    with source_policy.owner_scope(uid):
        got, src = feed.bars_any([symbol], tf, now - LOOK_BACK[tf] * E.TF_MS[tf], now)
    s = src.get(symbol)
    return got.get(symbol, []), (KP.label(s, feed.primary) if s else None)


async def api_shot(request: web.Request) -> web.Response:
    uid = _owner(request)
    symbol, tf = request.query.get("symbol") or "", request.query.get("tf") or ""
    if bool(symbol) != bool(tf):
        raise ApiError(400, "Укажите и монету, и таймфрейм — или ничего.", "bad_request")
    if symbol and (symbol not in F.SYMBOLS or tf not in LOOK_BACK):
        raise ApiError(400, "Такой монеты или таймфрейма нет в списке.", "bad_request")
    if _BUSY.locked():
        raise ApiError(429, "Предыдущая картинка ещё разбирается.", "busy")
    async with _BUSY:
        data = await _image(request)
        rows, about, src = None, "Монета и таймфрейм не указаны: уровни названы метками на картинке, без цен.", None
        if symbol:
            name = f"{symbol.split('/')[0]} {tf.upper()}"
            try:
                rows, src = await asyncio.to_thread(_rows, uid, symbol, tf)
            except Exception as exc:                     # noqa: BLE001 — без свечей площадки разбор остаётся, но без цен
                log.warning("свечи для скриншота %s %s не получены (%s): %s", symbol, tf, type(exc).__name__, str(exc)[:200])
        try:
            r = await asyncio.to_thread(shot.run, data, rows)
        except shot_read.ShotError as exc:
            raise ApiError(422, str(exc), "not_read") from None
    if symbol:
        name += f" ({src})" if src else ""
        about = (f"Участок найден среди свечей {name}: цены точные." if r["matched"] else
                 f"Свечи {name} сейчас недоступны: цены не подставлены." if not rows else
                 f"Такого участка нет среди последних {len(rows)} свечей {name}: цены не подставлены. Проверьте монету и таймфрейм.")
    audit("owner.shot", actor_id=uid, channel="web", target=f"{symbol} {tf}".strip() or "без монеты", result="done", ip=client_ip(request))
    pic = f"data:{r.pop('mime')};base64,{base64.b64encode(r.pop('image')).decode()}"
    return json_resp({"ok": True, **r, "about": about, "image": pic}, headers=NO_STORE)


def routes(app: web.Application) -> None:
    app.router.add_post("/api/owner/terminal/shot", api_shot)
