"""HTTP-клиент для официальных источников: Source Policy до сети, суточные лимиты, повторы временных ошибок.

- запрос возможен только к хосту источника со статусом approved (corp/sources.py);
- суточный счётчик запросов хранится в SQLite (переживает перезапуск); исчерпан — запроса нет;
- повтор только для временных ошибок (сеть, тайм-аут, 429, 5xx) с растущей паузой; 4xx — без повтора;
- в заголовках нет личных данных владельца (только название программы).
"""
from __future__ import annotations

import json
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from corp import sources

USER_AGENT = "CryptoPilot-research/0.7 (public statistics reader)"
_SCHEMA = "CREATE TABLE IF NOT EXISTS http_quota (source TEXT NOT NULL, day TEXT NOT NULL, n INTEGER NOT NULL, " \
          "last_ms INTEGER NOT NULL, PRIMARY KEY (source, day));"


class TemporaryFetchError(Exception):
    pass


class FetchError(Exception):
    pass


class QuotaExceeded(Exception):
    pass


def _ssl_ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


class Fetcher:
    def __init__(self, path: str = ":memory:", *, clock=time.time, sleep=time.sleep, opener=None):
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.executescript(_SCHEMA)
        self._lock = threading.Lock()
        self.clock, self.sleep = clock, sleep
        self._open = opener or self._urlopen
        self.requests_made = 0

    @staticmethod
    def _urlopen(req, timeout):
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
            return r.status, dict(r.headers), r.read()

    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def used_today(self, source: str) -> int:
        with self._lock:                       # одно соединение на все потоки — только под блокировкой
            r = self._con.execute("SELECT n FROM http_quota WHERE source=? AND day=?",
                                  (source, self._day())).fetchone()
        return int(r[0]) if r else 0

    def _take(self, src: sources.OfficialSource) -> None:
        lim = src.limits.get("requests_per_day")
        with self._lock:
            day, now = self._day(), int(self.clock() * 1000)
            r = self._con.execute("SELECT n, last_ms FROM http_quota WHERE source=? AND day=?",
                                  (src.key, day)).fetchone()
            n, last = (int(r[0]), int(r[1])) if r else (0, 0)
            if lim is not None and n >= int(lim):
                raise QuotaExceeded(f"{src.key}: суточный лимит {lim} запросов исчерпан")
            gap = float(src.limits.get("min_interval_s", 0)) * 1000 - (now - last)
            if last and gap > 0:
                self.sleep(gap / 1000)
            self._con.execute("INSERT INTO http_quota VALUES (?,?,1,?) ON CONFLICT(source, day) DO UPDATE SET "
                              "n=n+1, last_ms=excluded.last_ms", (src.key, day, int(self.clock() * 1000)))
            self.requests_made += 1

    def fetch(self, source: str, url: str, *, data: dict | None = None, attempts: int = 3, timeout: float = 25,
              backoff_s: float = 2.0) -> dict:
        src = sources.check(source, "collect", url)
        body = None if data is None else json.dumps(data).encode()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml;q=0.9, */*;q=0.5"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        last_err = None
        for i in range(max(1, attempts)):
            self._take(src)
            req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
            try:
                status, hdrs, raw = self._open(req, timeout)
                return {"status": status, "headers": hdrs, "body": raw,
                        "fetched_ms": int(self.clock() * 1000), "url": url, "source": source, "attempt": i + 1}
            except urllib.error.HTTPError as e:
                if e.code == 429 or 500 <= e.code < 600:
                    last_err = TemporaryFetchError(f"{source}: HTTP {e.code}")
                else:
                    raise FetchError(f"{source}: HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError) as e:
                last_err = TemporaryFetchError(f"{source}: сеть недоступна ({type(e).__name__})")
            if i + 1 < attempts:
                self.sleep(backoff_s * (2 ** i))
        raise last_err or TemporaryFetchError(f"{source}: недоступен")
