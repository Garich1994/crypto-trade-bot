"""HTTP-транспорт источника: общий пул соединений, лимит запросов, дедупликация, кэш, повторы.

Один объект `SourceTransport` на биржу (а не на пользователя/агента):
- одна aiohttp-сессия на event loop (раньше — новая сессия и TLS-рукопожатие на КАЖДЫЙ запрос);
- token bucket с бюджетом ниже официального лимита биржи (вес запроса = стоимость);
- single-flight: одинаковые одновременные запросы → один поход в сеть, результат делят все;
- кэш с меткой времени получения (возраст данных известен потребителю);
- повторы только для временных сбоев, экспоненциальный backoff с полным jitter;
- 429/418/«too frequent» → пауза источника на Retry-After/рекомендованное время (не долбим биржу);
- гео-блок (451, CloudFront 403) → SourceRestricted: следующий хост этой же биржи пробуется,
  но никаких прокси/VPN и обходов — источник помечается недоступным для этого региона;
- предохранитель: после N подряд сбоев источник «открыт» на паузу и сразу отвечает SourceUnavailable.
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import json
import random
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import aiohttp

from market_data import source_policy
from market_data.errors import (BadRequest, MarketDataError, RateLimited, SourceRestricted,
                                SourceUnavailable)

UA = "CryptoPilot-MarketData/1.0 (+public market data, no keys)"

_TRANSPORTS: "weakref.WeakSet[SourceTransport]" = weakref.WeakSet()

#: Не класть ответы в кэш (постраничная загрузка истории: тысячи больших страниц, каждая нужна один раз).
#: Без этого первичное наполнение держало в памяти до cache_max страниц по 1000 свечей (замер Phase 04.1: ~6 ГБ).
_NO_CACHE: contextvars.ContextVar[bool] = contextvars.ContextVar("mde_no_cache", default=False)


@contextlib.contextmanager
def no_cache():
    tok = _NO_CACHE.set(True)
    try:
        yield
    finally:
        _NO_CACHE.reset(tok)


@atexit.register
def _close_all_at_exit() -> None:
    """Сессии, оставшиеся от завершённых event loop'ов, закрываются тихо при выходе процесса."""
    for t in list(_TRANSPORTS):
        for s in list(t._sessions.values()):  # noqa: SLF001
            _drop_session(s)
        t._sessions.clear()  # noqa: SLF001


class TokenBucket:
    """Асинхронный token bucket. capacity — всплеск, rate — пополнение в секунду."""

    def __init__(self, capacity: float, rate: float, clock: Callable[[], float] = time.monotonic):
        self.capacity = float(capacity)
        self.rate = float(rate)
        self._tokens = float(capacity)
        self._clock = clock
        self._t = clock()
        self._lock = asyncio.Lock()
        self.waited_sec = 0.0

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._t) * self.rate)
        self._t = now

    async def acquire(self, cost: float = 1.0) -> None:
        cost = min(float(cost), self.capacity)
        async with self._lock:
            while True:
                self._refill()
                if self._tokens >= cost:
                    self._tokens -= cost
                    return
                wait = (cost - self._tokens) / self.rate
                self.waited_sec += wait
                await asyncio.sleep(wait)


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 30.0,
                  rnd: Callable[[], float] = random.random) -> float:
    """Экспоненциальный backoff с полным jitter: U(0, min(cap, base·2^attempt))."""
    return rnd() * min(cap, base * (2 ** max(0, attempt)))


@dataclass
class TransportStats:
    requests: int = 0
    cache_hits: int = 0
    dedup_hits: int = 0
    errors: dict = field(default_factory=dict)
    latency_ms: deque = field(default_factory=lambda: deque(maxlen=500))
    last_ok_at: float | None = None
    last_error: str | None = None
    last_error_at: float | None = None
    restricted_hosts: set = field(default_factory=set)

    def err(self, code: str, msg: str) -> None:
        self.errors[code] = self.errors.get(code, 0) + 1
        self.last_error, self.last_error_at = f"{code}: {msg}"[:200], time.time()

    def snapshot(self) -> dict:
        lat = sorted(self.latency_ms)
        p = (lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))]) if lat else None)
        return {"requests": self.requests, "cache_hits": self.cache_hits, "dedup_hits": self.dedup_hits,
                "errors": dict(self.errors), "latency_p50_ms": p(0.5), "latency_p95_ms": p(0.95),
                "last_ok_at": self.last_ok_at, "last_error": self.last_error,
                "last_error_at": self.last_error_at, "restricted_hosts": sorted(self.restricted_hosts)}


def _retry_after(headers) -> float | None:
    try:
        v = headers.get("Retry-After")
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class SourceTransport:
    def __init__(self, name: str, hosts: Sequence[str], *, capacity: float, rate: float,
                 timeout: float = 10.0, retries: int = 2, breaker_threshold: int = 5,
                 breaker_cooldown: float = 30.0, cache_max: int = 4000,
                 classify: Callable[[int, Any, Any], MarketDataError | None] | None = None,
                 session_factory: Callable[[], aiohttp.ClientSession] | None = None):
        self.name = name
        self.source, _, mk = name.partition(".")
        self.market = mk or "spot"
        self.hosts = tuple(hosts)
        self.bucket = TokenBucket(capacity, rate)
        self.timeout = timeout
        self.retries = retries
        self.breaker_threshold = breaker_threshold
        self.breaker_cooldown = breaker_cooldown
        self.cache_max = cache_max
        self.classify = classify           # доп. разбор тела ответа (напр. retCode у Bybit)
        self._session_factory = session_factory
        self._sessions: dict[int, aiohttp.ClientSession] = {}
        self._inflight: dict[tuple, asyncio.Future] = {}
        self._cache: dict[tuple, tuple[float, float, Any]] = {}  # key → (expires_mono, received_at, body)
        self._fails = 0
        self._paused_until = 0.0          # monotonic; пауза из-за лимита или предохранителя
        self.stats = TransportStats()
        _TRANSPORTS.add(self)

    # ---------- сессии ----------
    def _session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        s = self._sessions.get(id(loop))
        if s is not None and not s.closed:
            return s
        # Сессии от завершённых loop'ов (asyncio.run в скриптах/тестах) закрываем тихо.
        for k, old in list(self._sessions.items()):
            if k != id(loop):
                _drop_session(old)
                self._sessions.pop(k, None)
        if self._session_factory:
            s = self._session_factory()
        else:
            s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout),
                                      headers={"User-Agent": UA},
                                      connector=aiohttp.TCPConnector(limit=32, ttl_dns_cache=300))
        self._sessions[id(loop)] = s
        return s

    async def aclose(self) -> None:
        for s in list(self._sessions.values()):
            if not s.closed:
                await s.close()
        self._sessions.clear()

    async def aclose_current_loop(self) -> None:
        """Закрыть сессию текущего event loop (до его завершения). Сессии других loop'ов не трогаем."""
        s = self._sessions.pop(id(asyncio.get_running_loop()), None)
        if s is not None and not s.closed:
            await s.close()

    # ---------- состояние ----------
    def paused_for(self) -> float:
        return max(0.0, self._paused_until - time.monotonic())

    def pause(self, seconds: float, reason: str) -> None:
        self._paused_until = max(self._paused_until, time.monotonic() + max(0.0, seconds))
        self.stats.err("PAUSED", f"{reason}; пауза {seconds:.0f} с")

    def cached(self, key: tuple) -> tuple[float, Any] | None:
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1], hit[2]
        return None

    def _store(self, key: tuple, ttl: float, received_at: float, body: Any) -> None:
        if ttl <= 0 or _NO_CACHE.get():
            return
        now = time.monotonic()
        self._cache[key] = (now + ttl, received_at, body)
        if len(self._cache) > self.cache_max:
            for k in [k for k, v in self._cache.items() if v[0] <= now]:
                self._cache.pop(k, None)
            if len(self._cache) > self.cache_max:
                for k, _ in sorted(self._cache.items(), key=lambda kv: kv[1][0])[: len(self._cache) - self.cache_max]:
                    self._cache.pop(k, None)

    # ---------- запрос ----------
    async def get_json(self, path: str, params: dict | None = None, *, ttl: float = 0.0,
                       cost: float = 1.0, max_age: float | None = None, json_body: Any = None) -> tuple[Any, float]:
        """GET JSON (или POST JSON, если задан json_body — например JSON-RPC). Возвращает (тело, received_at epoch s).

        ttl — сколько держать в кэше; max_age — максимально допустимый возраст для ЭТОГО вызова
        (Safety Engine передаёт свой предел: кэш старше него не используется).
        """
        source_policy.check(self.source, source_policy.current_purpose(), self.market)  # Source Policy — до кэша и сети
        params = dict(params or {})
        key = (path, tuple(sorted((k, str(v)) for k, v in params.items())))
        if json_body is not None:
            key += (json.dumps(json_body, sort_keys=True, separators=(",", ":")),)
        hit = self.cached(key)
        if hit is not None and (max_age is None or time.time() - hit[0] <= max_age):
            self.stats.cache_hits += 1
            return hit[1], hit[0]
        fut = self._inflight.get(key)
        if fut is not None and not fut.done():
            self.stats.dedup_hits += 1
            body, received_at = await asyncio.shield(fut)
            return body, received_at
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            res = await self._fetch(path, params, cost, json_body)
            self._store(key, ttl, res[1], res[0])
            fut.set_result(res)
            return res
        except BaseException as exc:  # noqa: BLE001 — ошибку получают и «подписчики» single-flight
            if not fut.done():
                fut.set_exception(exc)
                fut.exception()  # пометить как полученное, чтобы не было предупреждения
            raise
        finally:
            self._inflight.pop(key, None)

    async def post_json(self, path: str, body: Any, *, ttl: float = 0.0, cost: float = 1.0,
                        max_age: float | None = None) -> tuple[Any, float]:
        """POST JSON (JSON-RPC узлов блокчейна). Те же проверки политики, кэш, лимиты и повторы, что у GET."""
        return await self.get_json(path, None, ttl=ttl, cost=cost, max_age=max_age, json_body=body)

    async def _fetch(self, path: str, params: dict, cost: float, json_body: Any = None) -> tuple[Any, float]:
        wait = self.paused_for()
        if wait > 0:
            raise SourceUnavailable(f"{self.name}: источник на паузе ещё {wait:.0f} с")
        last: MarketDataError | None = None
        if self.stats.restricted_hosts:
            # Ответ «недоступно из региона» окончателен для источника: другие хосты/зеркала не перебираются.
            raise SourceRestricted(f"{self.name}: источник недоступен из региона оператора — не обходится")
        purpose = source_policy.current_purpose()
        hosts = [h for h in self.hosts if source_policy.allowed(self.source, purpose, self.market, h)]
        if not hosts:
            raise source_policy.PolicyDenied(f"{self.name}: нет разрешённых хостов")
        for host in hosts:
            for attempt in range(self.retries + 1):
                await self.bucket.acquire(cost)
                self.stats.requests += 1
                t0 = time.perf_counter()
                try:
                    req = (self._session().get(host + path, params=params) if json_body is None
                           else self._session().post(host + path, params=params or None, json=json_body))
                    async with req as resp:
                        status = resp.status
                        try:
                            body = await resp.json(content_type=None)
                        except Exception:  # noqa: BLE001
                            body = (await resp.text())[:500]
                        headers = resp.headers
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    last = SourceUnavailable(f"{self.name}: сеть недоступна или таймаут ({type(exc).__name__})")
                    self.stats.err(last.code, str(last))
                    if attempt < self.retries:
                        await asyncio.sleep(backoff_delay(attempt))
                        continue
                    break
                self.stats.latency_ms.append((time.perf_counter() - t0) * 1000)
                err = self._error_for(status, body, headers, host)
                if err is None:
                    self._fails = 0
                    self.stats.last_ok_at = time.time()
                    return body, time.time()
                self.stats.err(err.code, str(err))
                if isinstance(err, BadRequest):
                    raise err
                if isinstance(err, RateLimited):
                    self.pause(err.retry_after or 60.0, "лимит запросов биржи")
                    raise err
                last = err
                if isinstance(err, SourceRestricted):
                    self.stats.restricted_hosts.add(host)
                    raise err                  # без перебора других хостов — это был бы обход ограничения
                if attempt < self.retries:     # 5xx и прочие временные
                    await asyncio.sleep(backoff_delay(attempt))
                    continue
                break
        self._fails += 1
        if self._fails >= self.breaker_threshold and not isinstance(last, SourceRestricted):
            self.pause(self.breaker_cooldown, f"{self._fails} сбоев подряд")
            self._fails = 0
        raise last or SourceUnavailable(f"{self.name}: нет ответа")

    def _error_for(self, status: int, body: Any, headers, host: str) -> MarketDataError | None:
        text = body if isinstance(body, str) else ""
        msg = ""
        if isinstance(body, dict):
            msg = str(body.get("msg") or body.get("retMsg") or body.get("message") or body.get("error") or "")
        low = (text + " " + msg).lower()
        if status == 200:
            return self.classify(status, body, headers) if self.classify else None
        if status in (429, 418) or "too frequent" in low or "too many" in low:
            return RateLimited(f"{self.name}: лимит запросов (HTTP {status})", _retry_after(headers)
                               or (600.0 if status == 403 else None))
        if status == 451 or (status == 403 and ("restricted" in low or "cloudfront" in low
                                                or "region" in low or "country" in low)):
            return SourceRestricted(f"{self.name}: недоступен из текущего региона (HTTP {status}) — не обходится")
        if status == 400 or status == 404:
            return BadRequest(f"{self.name}: {msg or 'неверный запрос (возможно, неизвестный инструмент)'}")
        if status == 403:
            return SourceRestricted(f"{self.name}: доступ запрещён (HTTP 403)")
        return SourceUnavailable(f"{self.name}: HTTP {status}{' ' + msg[:80] if msg else ''}")


def _drop_session(s: aiohttp.ClientSession) -> None:
    """Тихо закрыть сессию, чей event loop уже завершён (asyncio.run). Без предупреждений."""
    try:
        conn = s.connector
        if conn is not None and not conn.closed:
            conn._close()  # noqa: SLF001 — синхронное закрытие транспорта
        s._connector = None  # noqa: SLF001 — сессия считается закрытой, __del__ не шумит
    except Exception:  # noqa: BLE001
        pass


def run_io(coro):
    """asyncio.run, который закрывает HTTP-сессии своего event loop до его завершения.

    Иначе сессия остаётся открытой после выхода из цикла и при сборке мусора пишет «Unclosed client session».
    """
    async def _wrapped():
        try:
            return await coro
        finally:
            for t in list(_TRANSPORTS):
                await t.aclose_current_loop()
    return asyncio.run(_wrapped())
