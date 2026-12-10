"""Клиент FRED/ALFRED API (версии макрорядов «как было известно на дату») — ВЫКЛЮЧЕН политикой до согласия.

Факты (проверено 2026-12-10, docs/RESEARCH_MACRO.md §0):
* API требует ключ (`api_key`, 32 символа). Запрос без ключа → HTTP 400 «Variable api_key is not set». Ключ
  выдаётся только в учётной записи fredaccount.stlouisfed.org — её создаёт ВЛАДЕЛЕЦ; здесь аккаунты и ключи не
  создаются и не запрашиваются.
* Версии: `realtime_start`/`realtime_end`, `vintage_dates`, `output_type` (1 — по периодам действия, 2/3 — по
  датам версий, 4 — только первая публикация).
* Условия FRED: запрет «Store, cache, or archive» без согласия Банка, запрет скрейпинга, коммерческое
  использование — с письменного согласия; ряды третьих лиц (ICE, Moody's, Cboe, S&P …) — разрешение
  правообладателя. Поэтому политика `alfred` в `market_intel/macro.py` — `requires_consent`, а источник `fred` в
  `corp/sources.py` — `unavailable`; клиент отказывает ДО сети, пока ОБЕ политики не разрешат `research` (правка
  кода с записанным основанием).

Правила клиента:
* ключ — только из `~/cp-private/fred.env` (строка `FRED_API_KEY=…`; файл создаёт владелец, вне git);
  ключ не печатается: `repr` и тексты ошибок его маскируют;
* на диск ничего не пишется (ответы только в памяти);
* пауза между запросами ≥ `min_interval_s`;
* User-Agent общий, без имени и адреса владельца.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from corp import sources
from market_intel import macro

BASE = "https://api.stlouisfed.org/fred/series/observations"
KEY_FILE = Path.home() / "cp-private" / "fred.env"
KEY_NAME = "FRED_API_KEY"
USER_AGENT = "research-client/1.0"
_KEY_RE = re.compile(r"^[a-z0-9]{32}$")
NOTICE = "This product uses the FRED® API but is not endorsed or certified by the Federal Reserve Bank of St. Louis."


def policy_allows(source: str, use: str) -> bool:
    """Обе политики: ALFRED в market_intel/macro.py и FRED (хост API) в corp/sources.py."""
    return bool(macro.allowed(source, use) and sources.allowed("fred", use, BASE))


class FredNotConfigured(RuntimeError):
    pass


class FredPolicyDenied(RuntimeError):
    pass


class FredHTTPError(RuntimeError):
    pass


def load_key(path: Path | str = KEY_FILE) -> str:
    """Ключ из личного файла владельца. В сообщениях об ошибке ключа нет."""
    p = Path(path)
    if not p.exists():
        raise FredNotConfigured(f"нет файла {p} (владелец создаёт ключ FRED и кладёт строку {KEY_NAME}=…)")
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            if k.strip() == KEY_NAME:
                v = v.strip().strip('"').strip("'")
                if not _KEY_RE.match(v):
                    raise FredNotConfigured(f"{KEY_NAME} в {p.name}: ожидается 32 строчных латинских символа/цифры")
                return v
    raise FredNotConfigured(f"в {p.name} нет строки {KEY_NAME}=…")


def redact(text: str, key: str | None) -> str:
    s = re.sub(r"(api_key=)[^&\s]+", r"\1***", str(text))
    return s.replace(key, "***") if key else s


def urllib_transport(url: str, *, timeout: float = 30.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class AlfredClient:
    def __init__(self, key: str, *, transport=urllib_transport, policy=policy_allows, min_interval_s: float = 2.0,
                 clock=time.monotonic, sleep=time.sleep):
        self._key = key
        self.transport, self.policy = transport, policy
        self.min_interval_s, self.clock, self.sleep = float(min_interval_s), clock, sleep
        self._last: float | None = None

    def __repr__(self) -> str:                                 # ключ не печатается
        return "AlfredClient(key=***)"

    @classmethod
    def from_file(cls, path: Path | str = KEY_FILE, **kw) -> "AlfredClient":
        return cls(load_key(path), **kw)

    def url(self, params: dict) -> str:
        q = {k: v for k, v in params.items() if v is not None}
        return BASE + "?" + urllib.parse.urlencode({**q, "api_key": self._key, "file_type": "json"})

    def _get(self, params: dict) -> dict:
        if not self.policy("alfred", "research"):
            raise FredPolicyDenied("ALFRED: research не разрешён политикой (requires_consent) — запрос не выполнен")
        if self._last is not None:
            wait = self.min_interval_s - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        url = self.url(params)
        try:
            status, body = self.transport(url)
        except Exception as e:                                         # текст сетевой ошибки может содержать URL
            raise FredHTTPError(redact(f"{type(e).__name__}: {e}", self._key)) from None
        finally:
            self._last = self.clock()
        if status != 200:
            msg = body.decode("utf-8", "replace")[:300] if isinstance(body, (bytes, bytearray)) else str(body)[:300]
            raise FredHTTPError(redact(f"HTTP {status}: {msg}", self._key))
        return json.loads(body)

    def vintages(self, series_id: str, *, realtime_start: str = "1776-07-04", realtime_end: str = "9999-12-31",
                 observation_start: str | None = None, output_type: int = 1) -> dict:
        """Все версии наблюдений ряда за период действия (output_type=1) или первая публикация (4). Только память."""
        if output_type not in (1, 2, 3, 4):
            raise ValueError("output_type 1…4")
        return self._get({"series_id": series_id, "realtime_start": realtime_start, "realtime_end": realtime_end,
                          "observation_start": observation_start, "output_type": output_type})

    def observations_pit(self, series_id: str, **kw) -> list:
        """Версии как `macro.Obs`: значение известно с КОНЦА дня realtime_start (консервативно)."""
        return macro.parse_alfred(series_id, self.vintages(series_id, **kw))
