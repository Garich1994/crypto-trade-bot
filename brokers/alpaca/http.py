"""HTTP-слой Alpaca: ключи только из окружения, ограничение частоты (бесплатный план — 200 запросов/мин),
подменяемый транспорт для тестов. Ключи не попадают в логи, исключения и отчёты.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

KEY_ENV, SECRET_ENV = "ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"
RATE_PER_MIN = 180                      # запас от лимита 200/мин бесплатного плана


class AlpacaNotConfigured(RuntimeError):
    pass


class AlpacaHTTPError(RuntimeError):
    def __init__(self, status: int, msg: str):
        super().__init__(f"HTTP {status}: {msg[:200]}")
        self.status = status


class AlpacaNetworkError(RuntimeError):
    """Нет ответа (обрыв, таймаут) — результат неизвестен; для заявок нужна сверка, а не повтор."""


def keys_from_env(env=None) -> tuple[str, str]:
    e = env if env is not None else os.environ
    key, secret = (e.get(KEY_ENV) or "").strip(), (e.get(SECRET_ENV) or "").strip()
    if not key or not secret:
        raise AlpacaNotConfigured(f"ключи Alpaca Paper не заданы ({KEY_ENV}/{SECRET_ENV} в локальном .env)")
    return key, secret


def urllib_transport(method: str, url: str, *, headers: dict, params: dict | None = None,
                     body: dict | None = None, timeout: float = 15.0) -> tuple[int, object]:
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"message": raw.decode("utf-8", "replace")[:200]}
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise AlpacaNetworkError(type(e).__name__) from None


class RateLimiter:
    def __init__(self, per_min: int = RATE_PER_MIN, clock=time.monotonic, sleep=time.sleep):
        self.per_min, self.clock, self.sleep = per_min, clock, sleep
        self._hits: list[float] = []
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            self._hits = [t for t in self._hits if now - t < 60]
            if len(self._hits) >= self.per_min:
                self.sleep(max(0.0, 60 - (now - self._hits[0])))
                now = self.clock()
                self._hits = [t for t in self._hits if now - t < 60]
            self._hits.append(now)


class AlpacaHTTP:
    def __init__(self, key: str, secret: str, *, transport=urllib_transport, limiter: RateLimiter | None = None):
        self._h = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"}
        self.transport, self.limiter = transport, limiter or RateLimiter()

    def __repr__(self) -> str:                      # ключи не печатаются
        return "AlpacaHTTP(keys=***)"

    def call(self, method: str, url: str, *, params: dict | None = None, body: dict | None = None,
             ok=(200, 201, 204)):
        self.limiter.wait()
        status, data = self.transport(method, url, headers=self._h, params=params, body=body)
        if status not in ok:
            msg = data.get("message", "") if isinstance(data, dict) else str(data)
            raise AlpacaHTTPError(status, msg)
        return data
