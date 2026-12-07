"""Macro Analyst: макроданные с версиями (vintages) и фактическим временем публикации.

Главное правило — никакого заглядывания вперёд на пересмотренных значениях: на момент `t` видна только та версия
значения, которая была ОПУБЛИКОВАНА к `t` (`published_ms ≤ t`). Пересмотр (revision) — новая запись, старая не
перезаписывается (append-only).

Источники и их условия (проверено 2026-12-07; дословные цитаты — docs/MACRO_NEWS_ONCHAIN_TERMS.md):
| источник | статус | кратко |
|---|---|---|
| bls      | approved (collect/store/research/display с указанием источника) | общественное достояние; API v1 без ключа (25 запросов/сутки), v2 — ключ |
| fed_board| approved (календарь FOMC, публикации)                            | «in the public domain», ссылка на Board |
| fred / alfred | requires_consent для store и коммерческого использования    | ToS: запрет «Store, cache, or archive» и коммерческого использования без согласия; ряды третьих лиц — разрешение владельца |
| bea      | unconfirmed                                                       | ключ обязателен, PDF условий не прочитан |
| ecb      | unconfirmed                                                       | data.ecb.europa.eu отвечал 503 |

Сетевой загрузки здесь нет: модуль принимает уже полученные наблюдения (парсер формата ALFRED — для будущего
использования после согласия FRED). Загрузка подключается отдельно и только для источников со статусом approved.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

SOURCES = {
    "bls": {"status": "approved", "rights": ("collect", "store", "research", "display"),
            "attribution": "Source: U.S. Bureau of Labor Statistics (дата получения обязательна)",
            "terms": ("https://www.bls.gov/bls/linksite.htm", "https://www.bls.gov/developers/termsOfService.htm")},
    "fed_board": {"status": "approved", "rights": ("collect", "store", "research", "display"),
                  "attribution": "Source: Board of Governors of the Federal Reserve System",
                  "terms": ("https://www.federalreserve.gov/disclaimer.htm",)},
    "fred": {"status": "requires_consent", "rights": ("diagnostic",),
             "attribution": "FRED® — not endorsed or certified by the Federal Reserve Bank of St. Louis",
             "terms": ("https://fred.stlouisfed.org/docs/api/terms_of_use.html", "https://fred.stlouisfed.org/legal/")},
    "alfred": {"status": "requires_consent", "rights": ("diagnostic",), "attribution": "ALFRED® (St. Louis Fed)",
               "terms": ("https://fred.stlouisfed.org/docs/api/terms_of_use.html",)},
    "bea": {"status": "unconfirmed", "rights": ("diagnostic",), "attribution": "Source: U.S. Bureau of Economic Analysis",
            "terms": ("https://apps.bea.gov/API/_pdf/bea_api_tos.pdf",)},
    "ecb": {"status": "unconfirmed", "rights": (), "attribution": "Source: ECB Data Portal",
            "terms": ("https://data.ecb.europa.eu/",)},
}


class MacroError(Exception):
    pass


def allowed(source: str, use: str) -> bool:
    s = SOURCES.get(source)
    return bool(s) and use in s["rights"]


SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_obs (
    series TEXT NOT NULL, period TEXT NOT NULL, value REAL, published_ms INTEGER NOT NULL,
    source TEXT NOT NULL, release TEXT, label TEXT NOT NULL,
    PRIMARY KEY (series, period, published_ms)
);
CREATE TABLE IF NOT EXISTS macro_releases (
    release TEXT NOT NULL, series TEXT NOT NULL, period TEXT NOT NULL, scheduled_ms INTEGER NOT NULL,
    actual_ms INTEGER, source TEXT NOT NULL, PRIMARY KEY (release, series, period)
);
CREATE TRIGGER IF NOT EXISTS macro_obs_no_update BEFORE UPDATE ON macro_obs
    BEGIN SELECT RAISE(ABORT, 'версии макроданных неизменяемы — пересмотр записывается новой версией'); END;
CREATE TRIGGER IF NOT EXISTS macro_obs_no_delete BEFORE DELETE ON macro_obs
    BEGIN SELECT RAISE(ABORT, 'версии макроданных не удаляются'); END;
"""
LABELS = ("historical", "synthetic")


@dataclass(frozen=True)
class Obs:
    series: str
    period: str            # отчётный период, например "2026-10" или "2026-Q3"
    value: float | None
    published_ms: int      # фактическое время публикации ЭТОЙ версии
    source: str
    release: str | None = None
    label: str = "historical"


class VintageStore:
    def __init__(self, path: str = ":memory:"):
        self._con = sqlite3.connect(path)
        self._con.row_factory = sqlite3.Row
        self._con.executescript(SCHEMA)

    @contextmanager
    def _tx(self):
        try:
            yield self._con
            self._con.commit()
        except Exception:
            self._con.rollback()
            raise

    def add(self, o: Obs) -> bool:
        """Записать версию. Повтор той же версии — без изменений; другое значение с тем же временем — ошибка."""
        if o.label not in LABELS:
            raise MacroError("метка данных: historical или synthetic")
        if o.label == "historical" and not allowed(o.source, "store"):
            raise MacroError(f"{o.source}: хранение не разрешено условиями источника")
        with self._tx() as con:
            r = con.execute("SELECT value FROM macro_obs WHERE series=? AND period=? AND published_ms=?",
                            (o.series, o.period, int(o.published_ms))).fetchone()
            if r is not None:
                if r["value"] != o.value:
                    raise MacroError("та же версия с другим значением — конфликт данных")
                return False
            con.execute("INSERT INTO macro_obs VALUES (?,?,?,?,?,?,?)",
                        (o.series, o.period, o.value, int(o.published_ms), o.source, o.release, o.label))
        return True

    def value_as_of(self, series: str, period: str, t_ms: int) -> dict | None:
        """Значение периода, каким оно было известно в момент t (последняя версия с published_ms ≤ t)."""
        r = self._con.execute("SELECT * FROM macro_obs WHERE series=? AND period=? AND published_ms<=? "
                              "ORDER BY published_ms DESC LIMIT 1", (series, period, int(t_ms))).fetchone()
        return dict(r) if r else None

    def latest_as_of(self, series: str, t_ms: int) -> dict | None:
        """Последний отчётный период, ОПУБЛИКОВАННЫЙ к моменту t, в версии на момент t."""
        r = self._con.execute("SELECT period FROM macro_obs WHERE series=? AND published_ms<=? "
                              "ORDER BY period DESC LIMIT 1", (series, int(t_ms))).fetchone()
        return self.value_as_of(series, r["period"], t_ms) if r else None

    def vintages(self, series: str, period: str) -> list[dict]:
        return [dict(r) for r in self._con.execute(
            "SELECT * FROM macro_obs WHERE series=? AND period=? ORDER BY published_ms", (series, period))]

    # ----------------------------------------------------------------- календарь публикаций
    def schedule(self, release: str, series: str, period: str, scheduled_ms: int, source: str) -> None:
        with self._tx() as con:
            con.execute("INSERT OR IGNORE INTO macro_releases VALUES (?,?,?,?,?,?)",
                        (release, series, period, int(scheduled_ms), None, source))

    def mark_published(self, release: str, series: str, period: str, actual_ms: int) -> None:
        with self._tx() as con:
            con.execute("UPDATE macro_releases SET actual_ms=? WHERE release=? AND series=? AND period=? "
                        "AND actual_ms IS NULL", (int(actual_ms), release, series, period))

    def calendar(self, t_ms: int, horizon_ms: int = 14 * 86_400_000) -> dict:
        """Что известно в момент t: прошедшие публикации (с фактическим временем) и предстоящие (по плану)."""
        rows = [dict(r) for r in self._con.execute("SELECT * FROM macro_releases ORDER BY scheduled_ms")]
        upcoming = [r for r in rows if r["scheduled_ms"] > t_ms and r["scheduled_ms"] <= t_ms + horizon_ms]
        done = [r for r in rows if r["actual_ms"] is not None and r["actual_ms"] <= t_ms]
        late = [r for r in rows if r["scheduled_ms"] <= t_ms and (r["actual_ms"] is None or r["actual_ms"] > t_ms)]
        return {"as_of_ms": int(t_ms), "upcoming": upcoming, "published": done[-20:], "pending_or_delayed": late}


def _day_ms(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def parse_alfred(series: str, payload: dict, *, label: str = "historical") -> list[Obs]:
    """Ответ ALFRED `fred/series/observations` (realtime_start/realtime_end) → версии наблюдений.

    `realtime_start` — дата, с которой версия действовала. Это ДАТА (без времени), поэтому версия считается
    известной только с конца дня (консервативно, чтобы не заглянуть вперёд внутри дня публикации)."""
    out = []
    for o in payload.get("observations", []):
        v = o.get("value")
        val = None if v in (None, ".", "") else float(v)
        out.append(Obs(series, o["date"][:7], val, _day_ms(o["realtime_start"]) + 86_400_000 - 1, "alfred",
                       label=label))
    return out


def surprise(store: VintageStore, series: str, period: str, expected: float, t_ms: int) -> dict:
    """Отклонение первой опубликованной (к t) версии от заранее заданного ожидания. Ожидание вводит человек."""
    first = store.vintages(series, period)
    first = [r for r in first if r["published_ms"] <= t_ms]
    if not first:
        return {"status": "not_published", "series": series, "period": period}
    v = first[0]["value"]
    return {"status": "ok", "series": series, "period": period, "first_release": v,
            "expected": expected, "difference": None if v is None else v - expected,
            "published_ms": first[0]["published_ms"]}
