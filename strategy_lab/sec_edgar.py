"""SEC EDGAR (XBRL companyfacts) для исследования фундаментальных факторов — клиент и выборка «как было известно».

Доступ (проверено 2026-12-10, docs/FUNDAMENTAL_FACTORS.md):

* data.sec.gov и www.sec.gov без ключей; «Automated access must comply with SEC.gov's Privacy and Security Policy»;
  не больше 10 запросов в секунду; «Please declare your user agent in request headers» — образец SEC: название
  организации и адрес контакта администратора. Данные сайта — «public information and may be copied or further
  distributed without permission», со ссылкой на SEC как источник.
* Запрос с User-Agent только с названием программы (без контакта) получил 403 с первого запроса. Поэтому клиент
  работает ТОЛЬКО с User-Agent, который владелец сам записал в личный файл `~/cp-private/sec.env`
  (`SEC_USER_AGENT=…`, файл вне git). Контакт выбирает владелец; программа его не подставляет, не печатает
  (только короткий хеш) и не пишет в отчёты.
* Ответ 403/429/451 — окончательный для этого User-Agent: записывается метка `BLOCKED.json`, повторных запросов
  нет; другие хосты, прокси, VPN, зеркала и подмена User-Agent (в том числе под браузер) не используются.
* Темп — не больше 2 запросов в секунду (пятая часть лимита SEC) и не больше `DAILY_CAP` запросов в сутки на
  каталог кэша. Всё полученное кэшируется в `~/cp-private/research/sec/` (вне git) и читается как недоверенные
  данные (только JSON, предел размера).

Выборка «как было известно» (point-in-time):

* В companyfacts каждый факт приходит со своим отчётом: номер `accn`, форма, дата подачи `filed`. Одно и то же
  значение периода повторяется в последующих отчётах (сравнительные данные) и может быть пересчитано.
* Для каждого периода (концепт, единица, начало, конец) берётся значение ИЗ ПЕРВОГО отчёта, который его сообщил
  (минимальная `filed`, затем `accn`), — «как первоначально подано». Позднейшие пересчёты не подставляются в
  прошлые решения.
* `filed` — дата без времени; отчёт, принятый после закрытия рынка, может иметь ту же дату. Поэтому значение
  считается известным только со СЛЕДУЮЩЕГО календарного дня после `filed` (`known_date = filed + 1 день`) и
  используется в решении дня D, только если `known_date ≤ D`. Это не раньше времени приёма (acceptance) отчёта:
  дата подачи EDGAR не раньше даты приёма.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import time
import zlib
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HOSTS = ("https://data.sec.gov/", "https://www.sec.gov/")
SEC_LIMIT_RPS = 10                  # лимит SEC (Privacy and Security Policy)
MAX_RPS = 2.0                       # наш предел — пятая часть лимита
DAILY_CAP = 300                     # запросов в сутки на каталог кэша
MAX_BYTES = 64 * 1024 * 1024        # предел ответа (companyfacts крупной компании ≈ 5–20 МБ)
FINAL_CODES = (403, 429, 451)
ATTRIBUTION = "Source: U.S. Securities and Exchange Commission (EDGAR, XBRL companyfacts)"
TERMS = ("https://www.sec.gov/search-filings/edgar-application-programming-interfaces",
         "https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data",
         "https://www.sec.gov/about/privacy-information",
         "https://www.sec.gov/os/webmaster-faq")
_BROWSER = re.compile(r"(mozilla|chrome/|safari/|applewebkit|gecko/|firefox/|edg/|opera|msie|trident)", re.I)
_CONTACT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class SecError(Exception):
    pass


class SecNotConfigured(SecError):
    """Нет решения владельца о контакте в User-Agent — запросы к SEC не выполняются."""


class SecBlocked(SecError):
    """SEC отказал (403/429/451) — окончательно для этого User-Agent."""


class SecPolicyDenied(SecError):
    pass


def private_root() -> Path:
    env = os.environ.get("CP_PRIVATE_DIR", "").strip()
    return Path(env) if env else Path.home() / "cp-private"


def default_env_file() -> Path:
    return private_root() / "sec.env"


def default_cache_dir() -> Path:
    return private_root() / "research" / "sec"


def ua_fingerprint(ua: str) -> str:
    """Короткий хеш User-Agent — единственное, что попадает в отчёты и метки (сам контакт — нет)."""
    return hashlib.sha256(ua.encode("utf-8")).hexdigest()[:12]


def check_user_agent(ua: str) -> list[str]:
    """Причины, по которым строка не годится как объявленный User-Agent (пусто — годится).
    Требования взяты из образца SEC («Sample Company Name AdminContact@<sample company domain>.com»): название и
    контакт. Строка под браузер запрещена — это подмена, а не объявление."""
    out = []
    if not ua or not ua.strip():
        return ["пустая строка"]
    if len(ua) > 200:
        out.append("длиннее 200 символов")
    if any(ord(c) < 32 or ord(c) > 126 for c in ua):
        out.append("допустимы только печатные символы ASCII")
    if _BROWSER.search(ua):
        out.append("строка похожа на браузер — подмена User-Agent запрещена")
    if not _CONTACT.search(ua):
        out.append("нет контакта (адреса e-mail), как в образце SEC; запрос без контакта получил 403")
    if not _CONTACT.sub("", ua).strip(" <>()[],;"):
        out.append("нет названия (организации или программы) перед контактом")
    return out


def load_user_agent(path: str | Path | None = None) -> str:
    """User-Agent из личного файла владельца (`SEC_USER_AGENT=…`). Ошибки не содержат саму строку."""
    p = Path(path) if path else default_env_file()
    if not p.is_file():
        raise SecNotConfigured(f"нет файла {p.name} в личном каталоге: владелец решает, какой контакт объявить SEC, "
                               "и сам записывает строку SEC_USER_AGENT=<название> <e-mail>")
    ua = ""
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() == "SEC_USER_AGENT":
            ua = v.strip().strip('"').strip("'")
    bad = check_user_agent(ua)
    if bad:
        raise SecNotConfigured("SEC_USER_AGENT в личном файле не подходит: " + "; ".join(bad))
    return ua


def policy_denied() -> bool:
    """`MDE_POLICY_DENY=sec` или `sec:collect`/`sec:*` — владелец сузил политику (расширить нельзя)."""
    for item in os.environ.get("MDE_POLICY_DENY", "").split(","):
        src, _, pur = item.strip().lower().partition(":")
        if src == "sec" and pur in ("", "*", "collect"):
            return True
    return False


def _default_opener(req: Request, timeout: float):
    return urlopen(req, timeout=timeout)       # noqa: S310 — хосты проверены по HOSTS до запроса


class SecClient:
    """Медленный вежливый клиент: только HOSTS, ≤ MAX_RPS, кэш на диске, отказ — окончательный."""

    def __init__(self, user_agent: str, cache_dir: str | Path | None = None, *, opener=None, clock=time.monotonic,
                 sleep=time.sleep, max_rps: float = MAX_RPS, daily_cap: int = DAILY_CAP, timeout: float = 60.0):
        bad = check_user_agent(user_agent)
        if bad:
            raise SecNotConfigured("User-Agent не подходит: " + "; ".join(bad))
        if max_rps > MAX_RPS:
            raise ValueError(f"темп выше {MAX_RPS} запросов/с запрещён")
        self.ua = user_agent
        self.fp = ua_fingerprint(user_agent)
        self.cache = Path(cache_dir) if cache_dir else default_cache_dir()
        self.cache.mkdir(parents=True, exist_ok=True)
        self._open = opener or _default_opener
        self._clock, self._sleep = clock, sleep
        self.min_interval = 1.0 / max_rps
        self.daily_cap = int(daily_cap)
        self.timeout = timeout
        self._last = None
        self.requests = 0

    # ------------------------------------------------------------------ метки и учёт
    @property
    def blocked_file(self) -> Path:
        return self.cache / "BLOCKED.json"

    def blocked(self) -> dict | None:
        if not self.blocked_file.is_file():
            return None
        try:
            marks = json.loads(self.blocked_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"reason": "метка повреждена — считается отказом"}
        for m in marks if isinstance(marks, list) else []:
            if m.get("ua_sha") == self.fp or m.get("all_agents"):
                return m
        return None

    def _mark_blocked(self, url: str, code: int, title: str) -> dict:
        marks = []
        if self.blocked_file.is_file():
            try:
                marks = json.loads(self.blocked_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                marks = []
        m = {"ua_sha": self.fp, "code": int(code), "url": url, "title": title[:120],
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "all_agents": code == 451}
        marks.append(m)
        self.blocked_file.write_text(json.dumps(marks, ensure_ascii=False, indent=1), encoding="utf-8")
        return m

    def _count_today(self) -> int:
        f = self.cache / "requests.log"
        if not f.is_file():
            return 0
        day = time.strftime("%Y-%m-%d", time.gmtime())
        return sum(1 for line in f.read_text(encoding="utf-8").splitlines() if line.startswith(day))

    def _log(self, url: str, code: int, n: int) -> None:
        with open(self.cache / "requests.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\t{code}\t{n}\t{url}\tua={self.fp}\n")

    # ------------------------------------------------------------------ запрос
    def _path(self, name: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or name.startswith("."):
            raise ValueError("имя файла кэша: латиница, цифры, . _ -")
        return self.cache / name

    def get_json(self, url: str, cache_name: str, *, refresh: bool = False):
        """JSON из кэша или с SEC (если кэша нет или `refresh`). 404 → None."""
        if not any(url.startswith(h) for h in HOSTS):
            raise SecPolicyDenied(f"хост не разрешён: {url.split('/')[2] if '//' in url else url}")
        p = self._path(cache_name)
        if p.is_file() and not refresh:
            return _parse_json(p.read_bytes())
        if policy_denied():
            raise SecPolicyDenied("SEC запрещён MDE_POLICY_DENY")
        b = self.blocked()
        if b:
            raise SecBlocked(f"SEC уже отказал этому User-Agent (ua={self.fp}, код {b.get('code')}) — повторы не "
                             "выполняются")
        if self._count_today() >= self.daily_cap:
            raise SecError(f"суточный предел {self.daily_cap} запросов исчерпан")
        now = self._clock()
        if self._last is not None and now - self._last < self.min_interval:
            self._sleep(self.min_interval - (now - self._last))
        self._last = self._clock()
        req = Request(url, headers={"User-Agent": self.ua, "Accept-Encoding": "gzip, deflate",
                                    "Accept": "application/json"})
        self.requests += 1
        try:
            resp = self._open(req, self.timeout)
            try:
                code = getattr(resp, "status", 200)
                raw = resp.read(MAX_BYTES + 1)
                enc = (resp.headers.get("Content-Encoding") or "").lower() if getattr(resp, "headers", None) else ""
            finally:
                if hasattr(resp, "close"):
                    resp.close()
        except HTTPError as e:
            code = e.code
            try:
                body = e.read(4096) if hasattr(e, "read") else b""
            finally:
                e.close()
            self._log(url, code, len(body or b""))
            if code in FINAL_CODES:
                m = re.search(rb"<title>(.*?)</title>", body or b"", re.I | re.S)
                title = m.group(1).decode("utf-8", "replace").strip() if m else ""
                self._mark_blocked(url, code, title)
                raise SecBlocked(f"SEC ответил {code} ({title or 'без заголовка'}) — окончательно для этого "
                                 f"User-Agent (ua={self.fp})") from None
            if code == 404:
                return None
            raise SecError(f"SEC ответил {code}") from None
        if len(raw) > MAX_BYTES:
            raise SecError("ответ больше предела MAX_BYTES")
        raw = _decode(raw, enc)
        self._log(url, code, len(raw))
        doc = _parse_json(raw)
        tmp = p.with_suffix(p.suffix + ".part")
        tmp.write_bytes(raw)
        os.replace(tmp, p)
        return doc

    def company_tickers(self) -> dict:
        return self.get_json("https://www.sec.gov/files/company_tickers.json", "company_tickers.json")

    def companyfacts(self, cik: int):
        c = f"{int(cik):010d}"
        return self.get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{c}.json", f"companyfacts-CIK{c}.json")


def _decode(raw: bytes, enc: str) -> bytes:
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if enc == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _parse_json(raw: bytes):
    """Недоверенные данные: только JSON, без выполнения чего-либо; HTML-страница отказа — ошибка."""
    head = raw[:64].lstrip().lower()
    if head.startswith(b"<"):
        raise SecError("вместо JSON пришла HTML-страница")
    return json.loads(raw.decode("utf-8"))


def ticker_map(doc: dict) -> dict[str, int]:
    """company_tickers.json → {тикер: CIK} (тикеры в верхнем регистре; класс акций через «-», как BRK-B)."""
    out = {}
    for v in (doc or {}).values():
        try:
            out[str(v["ticker"]).upper()] = int(v["cik_str"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


# =============================================================================== выборка «как было известно»
def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def entries(doc: dict, concept: str, *, taxonomy: str = "us-gaap", unit: str = "USD") -> list[dict]:
    """Все сообщения факта (по отчётам) с проверкой полей; битые записи пропускаются."""
    try:
        rows = doc["facts"][taxonomy][concept]["units"][unit]
    except (KeyError, TypeError):
        return []
    out = []
    for r in rows:
        try:
            v = float(r["val"])
            if not math.isfinite(v):
                continue
            e = {"concept": concept, "end": _d(r["end"]), "start": _d(r["start"]) if r.get("start") else None,
                 "val": v, "accn": str(r["accn"]), "form": str(r.get("form", "")), "filed": _d(r["filed"]),
                 "fy": r.get("fy"), "fp": r.get("fp")}
        except (KeyError, TypeError, ValueError):
            continue
        e["known"] = e["filed"] + timedelta(days=1)
        out.append(e)
    return out


def first_filed(rows: list[dict]) -> list[dict]:
    """Одно значение на период — из первого сообщившего его отчёта. Несколько значений одного периода в ОДНОМ
    отчёте (разные классы акций, сегменты без измерений) — неоднозначность: период помечается `ambiguous`."""
    by: dict[tuple, list[dict]] = {}
    for r in rows:
        by.setdefault((r["concept"], r["start"], r["end"]), []).append(r)
    out = []
    for k, rs in by.items():
        rs.sort(key=lambda r: (r["filed"], r["accn"]))
        first = rs[0]
        same = [r for r in rs if r["accn"] == first["accn"]]
        e = dict(first)
        e["ambiguous"] = len({r["val"] for r in same}) > 1
        e["restated"] = any(abs(r["val"] - first["val"]) > 1e-9 * max(1.0, abs(first["val"])) for r in rs[1:])
        e["n_reports"] = len({r["accn"] for r in rs})
        out.append(e)
    return out


ANNUAL_DAYS = (350, 380)
MAX_AGE_ANNUAL = 456                # конец годового периода не старше 15 месяцев на дату решения
MAX_AGE_INSTANT = 230               # баланс не старше ≈ 7.5 месяца


def _dur(e: dict) -> int | None:
    return (e["end"] - e["start"]).days if e["start"] else None


def annual_asof(docs_rows: list[dict], d: date, *, max_age: int = MAX_AGE_ANNUAL, offset: int = 0) -> dict | None:
    """Последний известный к дате `d` годовой (350–380 дней) период из первоначально поданных значений.
    `offset=1` — предыдущий годовой период (конец на 330–400 дней раньше). Концепты из списка — по
    приоритету; при равном конце берётся первый концепт в списке."""
    rows = [e for e in docs_rows if e["start"] and ANNUAL_DAYS[0] <= _dur(e) <= ANNUAL_DAYS[1]
            and e["known"] <= d and not e["ambiguous"]]
    if not rows:
        return None
    rows.sort(key=lambda e: (e["end"], e.get("prio", 0)), reverse=True)
    cur = rows[0]
    if (d - cur["end"]).days > max_age:
        return None
    if offset == 0:
        return cur
    prev = [e for e in rows if 330 <= (cur["end"] - e["end"]).days <= 400]
    same = [e for e in prev if e["concept"] == cur["concept"]]       # рост — по тому же концепту, если он есть
    return (same or prev or [None])[0]


def instant_asof(rows: list[dict], d: date, *, at: date | None = None, max_age: int = MAX_AGE_INSTANT) -> dict | None:
    """Последнее известное к `d` мгновенное значение (баланс). `at` — значение строго на эту дату (конец того же
    отчётного года), если оно известно к `d`."""
    rs = [e for e in rows if e["start"] is None and e["known"] <= d and not e["ambiguous"]]
    if at is not None:
        rs = [e for e in rs if e["end"] == at]
    if not rs:
        return None
    rs.sort(key=lambda e: (e["end"], e.get("prio", 0)), reverse=True)
    e = rs[0]
    return e if (d - e["end"]).days <= max_age or at is not None else None


#: Концепты us-gaap по приоритету (компании меняют теги; при одном конце периода — первый в списке).
CONCEPTS = {
    "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet"),
    "gross_profit": ("GrossProfit",),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "ocf": ("NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
}
SHARES = (("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding"))


def item_rows(doc: dict, item: str) -> list[dict]:
    out = []
    for prio, c in enumerate(CONCEPTS[item]):
        for e in first_filed(entries(doc, c)):
            e["prio"] = -prio
            out.append(e)
    return out


def share_rows(doc: dict) -> list[dict]:
    out = []
    for prio, (tax, c) in enumerate(SHARES):
        for e in first_filed(entries(doc, c, taxonomy=tax, unit="shares")):
            e["prio"] = -prio
            out.append(e)
    return out


def split_factor_after(splits: list[tuple[date, float]], t: date) -> float:
    """Произведение коэффициентов сплитов после даты `t` (например, 4:1 → 4)."""
    f = 1.0
    for sd, ratio in splits:
        if sd > t:
            f *= ratio
    return f


def fundamentals_asof(company: dict, d: date) -> dict:
    """Все нужные факторам величины на дату решения `d` — только из значений, известных к `d`.
    `company` — {"rows": {item: rows}, "shares": rows}."""
    R = company["rows"]
    out: dict = {"date": d.isoformat()}
    rev = annual_asof(R["revenue"], d)
    rev_prev = annual_asof(R["revenue"], d, offset=1)
    gp = annual_asof(R["gross_profit"], d)
    ni = annual_asof(R["net_income"], d)
    ocf = annual_asof(R["ocf"], d)
    cap = annual_asof(R["capex"], d)
    out["revenue"] = rev["val"] if rev else None
    out["revenue_prev"] = rev_prev["val"] if rev and rev_prev else None
    out["gross_profit"] = gp["val"] if gp else None
    out["net_income"] = ni["val"] if ni else None
    out["fcf"] = (ocf["val"] - cap["val"]) if ocf and cap and ocf["end"] == cap["end"] else None
    fy_end = ni["end"] if ni else (gp["end"] if gp else None)
    a_fy = instant_asof(R["assets"], d, at=fy_end) if fy_end else None
    e_fy = instant_asof(R["equity"], d, at=fy_end) if fy_end else None
    out["assets_fy"] = a_fy["val"] if a_fy else None
    out["equity_fy"] = e_fy["val"] if e_fy else None
    gp_end_assets = instant_asof(R["assets"], d, at=gp["end"]) if gp else None
    out["assets_gp"] = gp_end_assets["val"] if gp_end_assets else None
    eq = instant_asof(R["equity"], d)
    li = instant_asof(R["liabilities"], d)
    out["equity"] = eq["val"] if eq else None
    out["liabilities"] = li["val"] if li and eq and li["end"] == eq["end"] else None
    if out["liabilities"] is None and eq:
        a = instant_asof(R["assets"], d, at=eq["end"])
        out["liabilities"] = (a["val"] - eq["val"]) if a else None
    sh = instant_asof(company["shares"], d)
    out["shares"] = sh["val"] if sh else None
    out["shares_end"] = sh["end"].isoformat() if sh else None
    return out


def market_cap(split_adj_close: float, shares: float | None, shares_end: str | None,
               splits: list[tuple[date, float]]) -> float | None:
    """Капитализация на дату решения: цена с поправкой только на сплиты (Yahoo `close`) × число акций на дату
    отчёта × все сплиты после даты отчёта. Это то же, что нескорректированная цена дня × акции, приведённые к
    сплитам между отчётом и днём решения: сплиты после дня решения сокращаются (заглядывания вперёд нет)."""
    if not shares or shares <= 0 or not shares_end or not split_adj_close or split_adj_close <= 0:
        return None
    return float(split_adj_close * shares * split_factor_after(splits, _d(shares_end)))


def _ratio(a, b, *, pos_den: bool = True):
    if a is None or b is None:
        return None
    if pos_den and b <= 0:
        return None
    if b == 0:
        return None
    return float(a) / float(b)


FUND_FACTORS = ("gp_assets", "roa", "roe", "low_leverage", "rev_growth", "fcf_yield", "book_to_market",
                "earnings_yield")


def factor_values(f: dict, mcap: float | None) -> dict:
    """Значения факторов (больше — лучше по экономическому обоснованию предрегистрации). Отрицательный или нулевой
    капитал → ROE, долговая нагрузка и B/M не определены (None), а не экстремальные числа."""
    eq_ok = f.get("equity") is not None and f["equity"] > 0
    lev = _ratio(f.get("liabilities"), f.get("equity")) if eq_ok else None
    growth = None
    if f.get("revenue") is not None and f.get("revenue_prev") and f["revenue_prev"] > 0:
        growth = f["revenue"] / f["revenue_prev"] - 1.0
    return {
        "gp_assets": _ratio(f.get("gross_profit"), f.get("assets_gp")),
        "roa": _ratio(f.get("net_income"), f.get("assets_fy")),
        "roe": _ratio(f.get("net_income"), f.get("equity_fy")),
        "low_leverage": (-lev if lev is not None else None),
        "rev_growth": growth,
        "fcf_yield": _ratio(f.get("fcf"), mcap),
        "book_to_market": _ratio(f.get("equity"), mcap) if eq_ok else None,
        "earnings_yield": _ratio(f.get("net_income"), mcap),
    }


def company_from_facts(doc: dict) -> dict:
    return {"rows": {k: item_rows(doc, k) for k in CONCEPTS}, "shares": share_rows(doc)}
