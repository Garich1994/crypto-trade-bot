"""Метрики работы платформы для наблюдения за стабильностью (бесплатно, без внешних сервисов).

Раз в 5 минут бот записывает снимок в таблицу `metrics` основной базы: память, CPU, размер базы и
свободное место, число запросов API и 5xx, задержки (p50/p95), возраст рыночных данных (скан),
состояние доставки алертов и резервных копий. По ним `summary(days)` строит сводку за неделю:
доступность (по покрытию снимками), перезапуски, потребление ресурсов, рост базы, задержки, ошибки.

Что здесь НЕЛЬЗЯ измерить: внешнюю доступность, когда бот лежит целиком, — снимков в это время просто нет
(это видно как «дыра» в покрытии). Внешний пинг делает GitHub Actions (`.github/workflows/uptime.yml`).

Запись метрик никогда не роняет вызывающий код. Личных данных пользователей в метриках нет.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from collections import deque
from datetime import datetime, timezone

from core.db import CORE_DB

SAMPLE_INTERVAL_SEC = 300
RETENTION_DAYS = 14

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    ts   REAL PRIMARY KEY,
    data TEXT NOT NULL
);
"""

_STARTED_AT = time.time()          # идентификатор запуска процесса: смена = перезапуск
_LOCK = threading.Lock()
_OBS: deque = deque(maxlen=20000)  # (статус, миллисекунды) запросов API за интервал
_last = {"wall": None, "cpu": None}


def observe(status: int, ms: float) -> None:
    """Учесть один запрос API (вызывает middleware сервера)."""
    try:
        with _LOCK:
            _OBS.append((int(status), float(ms)))
    except Exception:  # noqa: BLE001
        pass


def _pctl(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return round(s[min(len(s) - 1, int(q * len(s)))], 1)


def _rss_mb() -> float | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def _age_sec(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - dt).total_seconds(), 1)
    except Exception:  # noqa: BLE001
        return None


def collect(scan_updated_at: str | None = None) -> dict:
    """Снимок текущего состояния (без записи)."""
    now = time.time()
    cpu = time.process_time()
    cpu_pct = None
    if _last["wall"] is not None and now > _last["wall"]:
        cpu_pct = round((cpu - _last["cpu"]) / (now - _last["wall"]) * 100, 1)
    _last["wall"], _last["cpu"] = now, cpu
    with _LOCK:
        obs = list(_OBS)
        _OBS.clear()
    lat = [ms for _, ms in obs]
    path = CORE_DB.path
    db_bytes = 0
    for suffix in ("", "-wal"):
        try:
            db_bytes += os.path.getsize(str(path) + suffix)
        except OSError:
            pass
    try:
        free_mb = round(shutil.disk_usage(os.path.dirname(os.path.abspath(str(path)))).free / 1048576)
    except Exception:  # noqa: BLE001
        free_mb = None
    snap: dict = {
        "started_at": round(_STARTED_AT, 1),
        "uptime_sec": round(now - _STARTED_AT),
        "rss_mb": _rss_mb(),
        "cpu_pct": cpu_pct,
        "load1": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None,
        "db_mb": round(db_bytes / 1048576, 2),
        "disk_free_mb": free_mb,
        "req": len(obs),
        "req_5xx": sum(1 for s, _ in obs if s >= 500),
        "lat_p50_ms": _pctl(lat, 0.5),
        "lat_p95_ms": _pctl(lat, 0.95),
        "scan_age_sec": _age_sec(scan_updated_at),
    }
    try:
        from agents.alerts_agent import delivery_stats
        st = delivery_stats()
        snap["alerts_pending"] = st.get("pending", 0)
        snap["alerts_failed"] = st.get("failed", 0)
    except Exception:  # noqa: BLE001
        pass
    try:
        from core import maintenance
        b = maintenance.status()
        snap["backup_age_h"] = b.get("latest_age_hours")
        snap["backup_ok"] = b.get("last_verify_ok")
    except Exception:  # noqa: BLE001
        pass
    return snap


def record(scan_updated_at: str | None = None) -> dict | None:
    """Снять и сохранить снимок; удалить старше RETENTION_DAYS. Не бросает исключений."""
    try:
        snap = collect(scan_updated_at)
        ts = time.time()
        with CORE_DB.connect() as con:
            con.executescript(_SCHEMA)
            con.execute("INSERT OR REPLACE INTO metrics (ts, data) VALUES (?, ?)",
                        (ts, json.dumps(snap, ensure_ascii=False)))
            con.execute("DELETE FROM metrics WHERE ts < ?", (ts - RETENTION_DAYS * 86400,))
        return snap
    except Exception:  # noqa: BLE001
        return None


def _stats(vals: list[float]) -> dict | None:
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"avg": round(sum(vals) / len(vals), 1), "max": round(max(vals), 1),
            "p95": _pctl(vals, 0.95)}


def summary(days: int = 7, now: float | None = None) -> dict:
    """Сводка за период для еженедельной проверки стабильности."""
    now = time.time() if now is None else now
    since = now - days * 86400
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        rows = con.execute("SELECT ts, data FROM metrics WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
    pts = [(r["ts"], json.loads(r["data"])) for r in rows]
    out: dict = {"days": days, "samples": len(pts)}
    if not pts:
        out["note"] = "снимков за период нет"
        return out
    span = max(now - since, 1)
    first_ts, last_ts = pts[0][0], pts[-1][0]
    expected = int((min(now, now) - max(since, first_ts)) / SAMPLE_INTERVAL_SEC) + 1
    # «Дыры»: промежутки > 2 интервалов — бот/хост не записывал метрики (перезапуск или простой).
    gaps = []
    for (t0, _), (t1, _) in zip(pts, pts[1:]):
        if t1 - t0 > SAMPLE_INTERVAL_SEC * 2:
            gaps.append({"from": datetime.fromtimestamp(t0, timezone.utc).isoformat(timespec="seconds"),
                         "minutes": round((t1 - t0) / 60, 1)})
    if now - last_ts > SAMPLE_INTERVAL_SEC * 2:
        gaps.append({"from": datetime.fromtimestamp(last_ts, timezone.utc).isoformat(timespec="seconds"),
                     "minutes": round((now - last_ts) / 60, 1), "ongoing": True})
    gap_total = sum(g["minutes"] for g in gaps) * 60
    d = [p[1] for p in pts]
    starts = sorted({x.get("started_at") for x in d if x.get("started_at") is not None})
    out.update({
        "first_sample": datetime.fromtimestamp(first_ts, timezone.utc).isoformat(timespec="seconds"),
        "last_sample": datetime.fromtimestamp(last_ts, timezone.utc).isoformat(timespec="seconds"),
        "coverage_pct": round(max(0.0, 100 * (1 - gap_total / max(now - first_ts, 1))), 2),
        "gaps": gaps[:20],
        "restarts": max(0, len(starts) - 1),
        "rss_mb": _stats([x.get("rss_mb") for x in d]),
        "cpu_pct": _stats([x.get("cpu_pct") for x in d]),
        "db_mb": {"first": d[0].get("db_mb"), "last": d[-1].get("db_mb"),
                  "growth": round((d[-1].get("db_mb") or 0) - (d[0].get("db_mb") or 0), 2)},
        "disk_free_mb_min": min([x["disk_free_mb"] for x in d if x.get("disk_free_mb") is not None],
                                default=None),
        "requests": sum(x.get("req", 0) for x in d),
        "errors_5xx": sum(x.get("req_5xx", 0) for x in d),
        "latency_p95_ms": _stats([x.get("lat_p95_ms") for x in d]),
        "scan_age_sec": _stats([x.get("scan_age_sec") for x in d]),
        "alerts_failed_max": max([x.get("alerts_failed", 0) for x in d], default=0),
        "alerts_pending_max": max([x.get("alerts_pending", 0) for x in d], default=0),
        "backup": {"latest_age_h": d[-1].get("backup_age_h"), "last_verify_ok": d[-1].get("backup_ok"),
                   "failed_samples": sum(1 for x in d if x.get("backup_ok") is False)},
    })
    req = out["requests"]
    out["error_rate_pct"] = round(100 * out["errors_5xx"] / req, 3) if req else None
    return out


def verdict(s: dict) -> list[str]:
    """Человеческие замечания по сводке (пустой список = замечаний нет). Пороги — ориентиры."""
    notes: list[str] = []
    if not s.get("samples"):
        return ["нет данных мониторинга"]
    if s["coverage_pct"] < 99.5:
        notes.append(f"покрытие метриками {s['coverage_pct']}% < 99.5% (были простои/перезапуски)")
    if s["restarts"] > 0:
        notes.append(f"перезапусков: {s['restarts']}")
    if s.get("error_rate_pct") and s["error_rate_pct"] > 1:
        notes.append(f"доля ответов 5xx {s['error_rate_pct']}% > 1%")
    if (s.get("latency_p95_ms") or {}).get("p95") and s["latency_p95_ms"]["p95"] > 3000:
        notes.append(f"p95 задержки API {s['latency_p95_ms']['p95']} мс > 3000")
    if (s.get("scan_age_sec") or {}).get("max") and s["scan_age_sec"]["max"] > 900:
        notes.append(f"данные скана устаревали до {s['scan_age_sec']['max']} с (> 900)")
    if s.get("disk_free_mb_min") is not None and s["disk_free_mb_min"] < 1024:
        notes.append(f"свободного места было всего {s['disk_free_mb_min']} МБ")
    if s["backup"]["failed_samples"]:
        notes.append("проверка копии БД не проходила")
    if s["alerts_failed_max"]:
        notes.append(f"недоставленных уведомлений (failed) до {s['alerts_failed_max']}")
    return notes
