"""AI Director: детерминированный движок правил управления корпорацией (работает без языковой модели).

Что делает (всё — по реестру, истории задач оркестратора, журналу событий и хранилищам; без сети):
- `assess` — состояние каждого отдела: последний успешный запуск каждого агента, доля ошибок и повторов,
  устаревшие результаты, заблокированные роли и причины (уровни corp/agent_audit.py);
- `missing_data` — каких входов не хватало workflow: неразрешённые источники, пустое хранилище, устаревшие
  ряды, пустой календарь, пропущенные задачи, недоступные новостные ленты;
- `plan` — ограниченный приоритетный список исследовательских и служебных задач: не больше
  `MAX_TASKS_PER_DAY` в сутки, у каждой — явный бюджет (HTTP-запросы, срок, CPU); без циклов «пока не
  получится»; повтор упавшего workflow — не чаще раза в сутки;
- `resources` — объём каталога данных, размеры баз, память процесса (если удаётся узнать), глубина очереди;
- `owner_summary` — короткая честная сводка владельцу на русском;
- `submit_planned` — подаёт через Coordinator только уже существующие виды workflow из белого списка
  (`SAFE_KINDS`) с ключом идемпотентности «один в сутки на вид» и с соблюдением суточного предела.

Чего Директор не делает и не может: реальные сделки, ключи бирж, торговые разрешения, личный режим владельца
(market_review/trading_research запускает только владелец), неизвестные виды заданий, бесконечные повторы.
Необязательный пересказ сводки — через corp/ai_provider.LimitedAI (белый список задач, проверка ответа);
по умолчанию не вызывается, и без него всё работает.
"""
from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime, timezone

from corp import agent_audit, sources
from corp.journal import Viewer
from corp.registry import DEPARTMENTS

AGENT = "ai_management.ai_director"
NEWS_AGENT = "intelligence.news_analyst"
MAX_TASKS_PER_DAY = 5                     # жёсткий предел: plan()/submit_planned() не превышают его никогда
WINDOW_MS = 7 * 86_400_000                # окно оценки истории задач
DAY_MS = 86_400_000
STALE_AGENT_MS = 48 * 3_600_000           # успешного запуска агента не было дольше — результат устарел
STALE_SERIES_MS = 48 * 3_600_000          # последней удачной загрузки источника не было дольше — ряд устарел
#: виды workflow, которые Директор вправе подать сам: только публичные данные, без личного режима владельца
SAFE_KINDS = ("calendar", "macro_brief", "news_scan")
OWNER_ONLY_KINDS = ("market_review", "trading_research")
#: ожидаемая свежесть результата по виду workflow
FRESHNESS_MS = {"calendar": 36 * 3_600_000, "macro_brief": 48 * 3_600_000, "news_scan": 36 * 3_600_000}
#: бюджет одной задачи плана: HTTP-запросы к официальным источникам, срок workflow (с), процессорное время (с)
BUDGETS = {"calendar": {"http_requests": 2, "timeout_s": 300, "cpu_s": 30},
           "macro_brief": {"http_requests": 8, "timeout_s": 600, "cpu_s": 60},
           "news_scan": {"http_requests": 5, "timeout_s": 300, "cpu_s": 30},
           "journal_prune": {"http_requests": 0, "timeout_s": 120, "cpu_s": 30},
           "disk_space": {"http_requests": 0, "timeout_s": 0, "cpu_s": 0}}
FAILED = ("failed", "timed_out")
#: слова, которых не должно быть в тексте для владельца (дублирует словарь corp/ai_provider.py)
_BANNED = ("гарантированн", "buy now", "sell now")
LIMITATIONS = (
    "Директор — набор детерминированных правил, а не языковая модель; он не делает прогнозов рынка.",
    f"Сам подаёт не больше {MAX_TASKS_PER_DAY} задач в сутки и только известных видов "
    f"({', '.join(SAFE_KINDS)}); повтор одного вида — не чаще раза в сутки.",
    "Не имеет доступа к ключам бирж и исполнению; торговых разрешений не выдаёт (trading_permission = none).",
    "Обзор рынка и торговое исследование (личный режим) запускает только владелец.",
    "Оценка состояния строится по истории задач и журналу: событие, которое не записано, Директор не видит.",
)


def _now_ms(runtime, now_ms) -> int:
    return int(now_ms if now_ms is not None else runtime.clock() * 1000)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _fmt(ms) -> str:
    if ms is None:
        return "никогда"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _mb(n) -> str:
    return "н/д" if n is None else f"{n / 1_048_576:.1f} МБ"


# ------------------------------------------------------------------ оценка состояния
def _audit_rows(registry) -> list[dict]:
    try:
        return agent_audit.audit(registry)
    except Exception:  # noqa: BLE001 — агент без записи аудита: уровень по статусу реестра
        rows = []
        for a in registry.all():
            rows.append({"agent_id": a["agent_id"], "display_name": a["display_name"],
                         "department_id": a["department_id"], "status": a["operational_status"],
                         "enabled": a["enabled"], "level": "working" if a["operational_status"] == "active"
                         else "blocked", "blocker": None if a["operational_status"] == "active"
                         else "нет записи аудита", "workflows": list(a["supported_workflows"])})
        return rows


def _task_stats(tasks: list[dict]) -> dict:
    out: dict = {}
    for t in tasks:
        s = out.setdefault(t["agent_id"], {"total": 0, "succeeded": 0, "failed": 0, "retried": 0, "skipped": 0,
                                           "cancelled": 0, "active": 0, "last_success_ms": None,
                                           "last_failure_ms": None, "cpu_ms": 0})
        s["total"] += 1
        st = t["status"]
        if st == "succeeded":
            s["succeeded"] += 1
            fm = t.get("finished_ms")
            if fm is not None and (s["last_success_ms"] is None or fm > s["last_success_ms"]):
                s["last_success_ms"] = fm
        elif st in FAILED:
            s["failed"] += 1
            fm = t.get("finished_ms") or t.get("created_ms")
            if fm is not None and (s["last_failure_ms"] is None or fm > s["last_failure_ms"]):
                s["last_failure_ms"] = fm
        elif st == "skipped":
            s["skipped"] += 1
        elif st == "cancelled":
            s["cancelled"] += 1
        else:
            s["active"] += 1
        if int(t.get("attempts") or 0) > 1:
            s["retried"] += 1
        s["cpu_ms"] += int(t.get("cpu_ms") or 0)
    for s in out.values():
        done = s["succeeded"] + s["failed"]
        s["failure_rate"] = round(s["failed"] / done, 3) if done else None
        s["retry_rate"] = round(s["retried"] / s["total"], 3) if s["total"] else None
    return out


def _workflow_stats(wfs: list[dict], since: int) -> dict:
    out: dict = {}
    for w in sorted(wfs, key=lambda w: w["created_ms"]):           # по возрастанию: последний перезапишет
        k = out.setdefault(w["kind"], {"runs_in_window": 0, "succeeded": 0, "failed": 0, "last_status": None,
                                       "last_created_ms": None, "last_workflow_id": None, "last_success_ms": None,
                                       "last_success_workflow_id": None})
        if w["created_ms"] >= since:
            k["runs_in_window"] += 1
            k["succeeded"] += w["status"] == "succeeded"
            k["failed"] += w["status"] in ("failed", "cancelled")
        k["last_status"], k["last_created_ms"], k["last_workflow_id"] = w["status"], w["created_ms"], w["workflow_id"]
        if w["status"] == "succeeded":
            k["last_success_ms"] = w["finished_ms"] or w["created_ms"]
            k["last_success_workflow_id"] = w["workflow_id"]
    return out


def assess(runtime, now_ms: int | None = None, *, window_ms: int = WINDOW_MS) -> dict:
    """Состояние отделов по реестру, аудиту, истории задач и журналу (правила — в коде ниже, без LLM)."""
    now = _now_ms(runtime, now_ms)
    since = now - int(window_ms)
    tasks = [t for t in runtime.orch.queue(is_owner=True, limit=5000)["tasks"] if (t["created_ms"] or 0) >= since]
    stats = _task_stats(tasks)
    wfs = runtime.orch.workflows(is_owner=True, limit=1000)
    agents = []
    for a in _audit_rows(runtime.registry):
        s = stats.get(a["agent_id"], {})
        state = a["level"]
        flags = []
        if a["level"] == "working":
            if not s.get("total"):
                state = "idle"
                flags.append("за окно задач не было")
            elif s.get("succeeded", 0) == 0 and s.get("failed", 0) > 0:
                state = "failing"
                flags.append("за окно нет ни одного успешного запуска")
            elif s.get("last_success_ms") is not None and now - s["last_success_ms"] > STALE_AGENT_MS:
                state = "stale"
                flags.append(f"последний успех {_fmt(s['last_success_ms'])} — старше 48 ч")
            if (s.get("failure_rate") or 0) >= 0.2 and state not in ("failing",):
                flags.append(f"доля ошибок {s['failure_rate']:.0%}")
            if (s.get("retry_rate") or 0) >= 0.3:
                flags.append(f"доля повторов {s['retry_rate']:.0%}")
        agents.append({"agent_id": a["agent_id"], "display_name": a.get("display_name"),
                       "department_id": a["department_id"], "status": a.get("status"), "level": a["level"],
                       "state": state, "blocker": a.get("blocker"), "flags": flags,
                       "last_success_ms": s.get("last_success_ms"), "last_failure_ms": s.get("last_failure_ms"),
                       "tasks": {k: s.get(k, 0) for k in ("total", "succeeded", "failed", "retried", "skipped")},
                       "failure_rate": s.get("failure_rate"), "retry_rate": s.get("retry_rate")})
    departments = []
    for dep, name in DEPARTMENTS.items():
        rows = [a for a in agents if a["department_id"] == dep]
        if not rows:
            continue
        working = [a for a in rows if a["level"] == "working"]
        blocked = [a for a in rows if a["level"] in ("blocked", "partial")]
        succ = sum(a["tasks"]["succeeded"] for a in rows)
        fail = sum(a["tasks"]["failed"] for a in rows)
        rate = fail / (succ + fail) if succ + fail else None
        reasons = []
        if not working:
            health = "blocked"
            reasons.append("нет ни одной работающей роли")
        elif rate is not None and rate >= 0.5:
            health = "failing"
            reasons.append(f"доля ошибок задач {rate:.0%} (правило: ≥ 50%)")
        elif (rate is not None and rate >= 0.2) or any(a["state"] in ("stale", "failing") for a in working):
            health = "degraded"
            if rate is not None and rate >= 0.2:
                reasons.append(f"доля ошибок задач {rate:.0%} (правило: ≥ 20%)")
            reasons += [f"{a['agent_id']}: {'; '.join(a['flags'])}" for a in working
                        if a["state"] in ("stale", "failing")]
        elif succ + fail == 0:
            health = "idle"
            reasons.append("за окно задач не было")
        else:
            health = "ok"
        departments.append({"department_id": dep, "name": name, "health": health, "reasons": reasons,
                            "agents_total": len(rows), "agents_working": len(working), "agents_blocked": len(blocked),
                            "tasks_succeeded": succ, "tasks_failed": fail,
                            "failure_rate": None if rate is None else round(rate, 3),
                            "blocked_roles": [{"agent_id": a["agent_id"], "level": a["level"],
                                               "reason": a["blocker"]} for a in blocked]})
    errors = [{"agent_id": e["agent_id"], "name": e["name"], "kind": e["kind"], "status": e["status"],
               "error": (e.get("error") or {}).get("message") if isinstance(e.get("error"), dict) else e.get("error"),
               "finished_ms": e.get("finished_ms")}
              for e in runtime.orch.recent_errors(limit=20) if (e.get("finished_ms") or now) >= since][:10]
    try:
        js = runtime.journal.stats()
        journal = {k: js.get(k) for k in ("rows", "max_rows", "rejected_total", "pruned_total", "head_seq")}
    except Exception as e:  # noqa: BLE001
        journal = {"status": "unavailable", "reason": type(e).__name__}
    return {"as_of_ms": now, "window_ms": int(window_ms), "departments": departments, "agents": agents,
            "workflows": _workflow_stats(wfs, since), "recent_errors": errors, "journal": journal,
            "method": "director-rules-1"}


# ------------------------------------------------------------------ недостающие данные
def missing_data(runtime, now_ms: int | None = None, *, assessment: dict | None = None) -> list[dict]:
    """Каких входов не хватало: источники, хранилище, свежесть рядов, календарь, отчёты, новостные ленты."""
    now = _now_ms(runtime, now_ms)
    out: list[dict] = []
    seen: set = set()

    def add(kind: str, inp: str, reason: str, **kw) -> None:
        if (kind, inp) in seen:
            return
        seen.add((kind, inp))
        out.append({"kind": kind, "input": inp, "reason": reason, **kw})

    for s in sources.status_table():
        if s["status"] != "approved":
            add("source_not_approved", s["key"], f"{s['status']}: {s['note']}")
    store = runtime.store
    if not store.series_list():
        add("store_empty", "macro_store", "макроряды ещё не собирались (хранилище пусто)")
    last_ok: dict = {}
    for f in store.fetches(limit=200):
        if f["status"] == "ok":
            last_ok[f["source"]] = max(last_ok.get(f["source"], 0), int(f["fetched_ms"]))
    for src, ms in sorted(last_ok.items()):
        if now - ms > STALE_SERIES_MS:
            add("stale_series", src, f"последняя удачная загрузка {_fmt(ms)} — старше 48 ч", last_ok_ms=ms)
    if not store.calendar(now, 14 * DAY_MS)["upcoming"]:
        add("calendar_empty", "macro_events", "в календаре нет публикаций на 14 дней вперёд")
    a = assessment or assess(runtime, now)
    wf = a["workflows"].get("macro_brief") or {}
    if wf.get("last_success_workflow_id"):
        rep = runtime.orch.result(wf["last_success_workflow_id"], "owner_report") or {}
        for m in ((rep.get("sections") or {}).get("missing_data") or [])[:20]:
            name = m.get("indicator") or m.get("module") or "?"
            add("report_missing", str(name) + (f" {m['period']}" if m.get("period") else ""),
                str(m.get("reason") or "")[:200], workflow_id=wf["last_success_workflow_id"])
    for ag in a["agents"]:
        if ag["tasks"]["skipped"]:
            add("skipped_task", ag["agent_id"], f"задач пропущено из-за невыполненной зависимости: "
                                                f"{ag['tasks']['skipped']}")
    news = getattr(runtime, "news", None)
    if news is not None and hasattr(news, "store"):
        for feed, v in news.store.last_fetches().items():
            last = v.get("last") or {}
            if last.get("status") != "ok":
                add("feed_unavailable", feed, str(last.get("reason") or "лента недоступна")[:200])
    elif not runtime.registry.runnable(NEWS_AGENT):
        add("role_blocked", NEWS_AGENT, "новостной аналитик не подключён к оркестратору (роль в реестре "
                                        "не активна)")
    return out


# ------------------------------------------------------------------ ресурсы
def _rss() -> dict:
    try:
        import psutil  # type: ignore
        return {"rss_bytes": int(psutil.Process().memory_info().rss), "method": "psutil"}
    except Exception:  # noqa: BLE001 — psutil может быть не установлен
        pass
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return {"rss_bytes": int(line.split()[1]) * 1024, "method": "/proc/self/status"}
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            k32 = ctypes.WinDLL("kernel32")           # своя копия: типы аргументов не меняются у других модулей
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
            if k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return {"rss_bytes": int(pmc.WorkingSetSize), "method": "K32GetProcessMemoryInfo"}
        except Exception:  # noqa: BLE001
            pass
    return {"rss_bytes": None, "method": None, "reason": "psutil не установлен, /proc недоступен"}


def resources(runtime) -> dict:
    """Диск, базы, память процесса, очередь. Ошибки чтения не роняют отчёт — помечаются."""
    d = getattr(runtime, "data_dir", None)
    out: dict = {"data_dir": d}
    if d and os.path.isdir(d):
        total, dbs = 0, {}
        for root, _dirs, files in os.walk(d):
            for name in files:
                p = os.path.join(root, name)
                try:
                    n = os.path.getsize(p)
                except OSError:
                    continue
                total += n
                base = name
                for suf in ("-wal", "-shm", "-journal"):
                    if base.endswith(suf):
                        base = base[: -len(suf)]
                if base.endswith(".db"):
                    dbs[base] = dbs.get(base, 0) + n
        out["data_bytes"] = total
        out["db_bytes"] = dict(sorted(dbs.items(), key=lambda kv: -kv[1]))
        try:
            du = shutil.disk_usage(d)
            out["disk"] = {"total": du.total, "free": du.free, "free_ratio": round(du.free / du.total, 4)}
        except OSError as e:
            out["disk"] = {"status": "unavailable", "reason": type(e).__name__}
    else:
        out.update({"data_bytes": None, "db_bytes": {}, "disk": None,
                    "note": "базы в памяти (тестовый режим) — размеры на диске не измеряются"})
    out["process"] = _rss()
    counts = runtime.orch.queue(is_owner=True, limit=1)["counts"] or {}
    out["queue"] = {"counts": counts, "depth": sum(int(counts.get(k, 0)) for k in
                                                  ("pending", "queued", "running", "awaiting_approval"))}
    return out


# ------------------------------------------------------------------ план
def _kind_ready(runtime, kind: str) -> tuple[bool, str]:
    from corp.coordinator import KINDS
    if kind not in SAFE_KINDS:
        return False, "вида нет в белом списке Директора"
    if kind not in KINDS:
        return False, "вид не подключён к координатору"
    reg = runtime.registry
    if kind == "macro_brief":
        try:
            p = runtime.coordinator.plan(kind, {})
        except Exception as e:  # noqa: BLE001
            return False, f"план координатора недоступен ({type(e).__name__})"
        return (bool(p["collectors"]), "нет доступных сборщиков" if not p["collectors"] else "")
    if kind == "calendar":
        ok = any(reg.runnable(a) and sources.allowed(s, "collect")
                 for a, s in (("data_center.bls_collector", "bls"), ("data_center.fed_calendar", "fed_board")))
        return ok, "" if ok else "сборщики календаря выключены"
    if kind == "news_scan":
        ok = reg.runnable(NEWS_AGENT) and NEWS_AGENT in runtime.orch.handlers
        return ok, "" if ok else "новостной аналитик не подключён"
    return False, "нет правила готовности"


def plan(runtime, now_ms: int | None = None, *, cap: int = MAX_TASKS_PER_DAY, assessment: dict | None = None,
         resources_info: dict | None = None) -> dict:
    """Ограниченный приоритетный план на сутки. Предел `cap` не может превысить MAX_TASKS_PER_DAY."""
    now = _now_ms(runtime, now_ms)
    cap = max(0, min(int(cap), MAX_TASKS_PER_DAY))
    day = _day(now)
    a = assessment or assess(runtime, now)
    res = resources_info or resources(runtime)
    cands, not_planned = [], []
    for kind in SAFE_KINDS:
        ok, why = _kind_ready(runtime, kind)
        if not ok:
            not_planned.append({"kind": kind, "reason": why})
            continue
        w = a["workflows"].get(kind)
        fresh = FRESHNESS_MS.get(kind, DAY_MS)
        if w and w["last_status"] in ("failed", "cancelled") and now - (w["last_created_ms"] or 0) <= DAY_MS:
            prio, reason = 90, f"повтор: последний запуск {_fmt(w['last_created_ms'])} завершился «{w['last_status']}»"
        elif not w or w["last_success_ms"] is None:
            prio, reason = 60, "успешных запусков ещё не было"
        elif now - w["last_success_ms"] > fresh:
            prio, reason = 70, (f"результат устарел: последний успех {_fmt(w['last_success_ms'])} "
                                f"(норма свежести {fresh // 3_600_000} ч)")
        else:
            not_planned.append({"kind": kind, "reason": f"результат свежий ({_fmt(w['last_success_ms'])})"})
            continue
        cands.append({"kind": kind, "type": "workflow", "priority": prio, "reason": reason, "submittable": True})
    disk = res.get("disk") or {}
    if disk.get("free_ratio") is not None and disk["free_ratio"] < 0.10:
        cands.append({"kind": "disk_space", "type": "maintenance", "priority": 80, "submittable": False,
                      "reason": f"на диске свободно {disk['free_ratio']:.0%} — нужна проверка владельцем/оператором"})
    j = a.get("journal") or {}
    if j.get("rows") and j.get("max_rows") and j["rows"] > 0.8 * j["max_rows"]:
        cands.append({"kind": "journal_prune", "type": "maintenance", "priority": 40, "submittable": False,
                      "reason": f"журнал событий заполнен на {j['rows'] / j['max_rows']:.0%} — обрезка по "
                                f"сроку хранения (EventJournal.prune)"})
    cands.sort(key=lambda c: (-c["priority"], c["kind"]))
    items = []
    for c in cands[:cap]:
        items.append({**c, "plan_id": f"plan:{day}:{c['kind']}", "budget": dict(BUDGETS.get(c["kind"], {})),
                      "idempotency_key": f"director:{c['kind']}:{day}" if c["type"] == "workflow" else None})
    return {"day": day, "as_of_ms": now, "cap": cap, "hard_cap": MAX_TASKS_PER_DAY, "items": items,
            "dropped_by_cap": [c["kind"] for c in cands[cap:]], "not_planned": not_planned,
            "owner_only_kinds": list(OWNER_ONLY_KINDS),
            "out_of_scope": "реальные ордера, ключи бирж и торговые разрешения — вне полномочий Директора"}


def _submitted_today(runtime, day: str) -> dict:
    """Что Директор уже подал за сутки (по его событиям в журнале): вид → workflow_id."""
    out: dict = {}
    since = 0
    for _ in range(20):                                   # ограниченное число страниц
        page = runtime.journal.query(Viewer(None, is_owner=True), since=since, limit=1000, agent=AGENT,
                                     etype="action.recorded")
        for ev in page["events"]:
            p = ev.get("payload") or {}
            if p.get("kind") == "director_submit" and p.get("day") == day and not p.get("duplicate"):
                out[p.get("workflow_kind")] = p.get("workflow_id")
        if not page["more"]:
            break
        since = page["next_since"]
    return out


def submit_planned(runtime, now_ms: int | None = None, *, owner_user_id: int | None = None,
                   cap: int = MAX_TASKS_PER_DAY, plan_result: dict | None = None) -> dict:
    """Подать задачи плана через Coordinator: только виды из SAFE_KINDS, ключ «director:<вид>:<день>»,
    не больше `cap` (≤ MAX_TASKS_PER_DAY) новых workflow за сутки с учётом уже поданных."""
    from corp.orchestrator import OrchestratorError
    now = _now_ms(runtime, now_ms)
    cap = max(0, min(int(cap), MAX_TASKS_PER_DAY))
    p = plan_result or plan(runtime, now, cap=cap)
    day = _day(now)
    done = _submitted_today(runtime, day)
    left = cap - len(done)
    out = []
    for it in p["items"]:
        kind = it["kind"]
        if it["type"] != "workflow" or not it["submittable"] or kind not in SAFE_KINDS:
            out.append({"kind": kind, "result": "not_submittable", "reason": it.get("reason")})
            continue
        if kind in done:
            out.append({"kind": kind, "result": "already_submitted_today", "workflow_id": done[kind]})
            continue
        if left <= 0:
            out.append({"kind": kind, "result": "cap_reached", "reason": f"предел {cap} задач в сутки"})
            continue
        key = f"director:{kind}:{day}"
        try:
            sub = runtime.coordinator.submit(kind, owner_user_id=owner_user_id,
                                             params={"as_of_ms": None,
                                                     "deadline_s": BUDGETS[kind]["timeout_s"]},
                                             idempotency_key=key)
        except (OrchestratorError, RuntimeError, PermissionError, ValueError) as e:
            out.append({"kind": kind, "result": "refused", "reason": f"{type(e).__name__}: {str(e)[:200]}"})
            continue
        if not sub.get("duplicate"):
            left -= 1
            done[kind] = sub["workflow_id"]
        runtime.orch.emit("action.recorded", AGENT, workflow_id=sub["workflow_id"], owner_user_id=owner_user_id,
                          status="queued", payload={"kind": "director_submit", "workflow_kind": kind, "day": day,
                                                    "workflow_id": sub["workflow_id"], "idempotency_key": key,
                                                    "duplicate": bool(sub.get("duplicate")),
                                                    "budget": BUDGETS[kind], "reason": it.get("reason")})
        out.append({"kind": kind, "result": "duplicate" if sub.get("duplicate") else "submitted",
                    "workflow_id": sub["workflow_id"], "idempotency_key": key, "budget": BUDGETS[kind]})
    return {"day": day, "cap": cap, "submitted_today": len(done), "results": out}


# ------------------------------------------------------------------ сводка владельцу
_HEALTH_RU = {"ok": "в норме", "degraded": "с замечаниями", "failing": "сбои", "idle": "простаивает",
              "blocked": "заблокирован"}


def _clean(lines: list[str]) -> list[str]:
    from corp.ai_provider import FORBIDDEN
    bad = tuple(FORBIDDEN) + _BANNED
    return [ln for ln in lines if not any(w in ln.lower() for w in bad)]


def owner_summary(runtime, now_ms: int | None = None, *, ai=None) -> dict:
    """Краткая сводка владельцу на русском. `ai` — необязательный LimitedAI для пересказа (по умолчанию нет)."""
    now = _now_ms(runtime, now_ms)
    a = assess(runtime, now)
    res = resources(runtime)
    miss = missing_data(runtime, now, assessment=a)
    pl = plan(runtime, now, assessment=a, resources_info=res)
    lines = [f"Директор · сводка владельцу · {_fmt(now)}",
             "Работает по детерминированным правилам (без языковой модели); прогнозов и торговых разрешений нет.",
             "", "Отделы:"]
    for d in a["departments"]:
        ln = (f"• {d['name']}: {_HEALTH_RU.get(d['health'], d['health'])}; работают {d['agents_working']} из "
              f"{d['agents_total']}; задач за 7 дн.: успешно {d['tasks_succeeded']}, с ошибкой {d['tasks_failed']}")
        if d["reasons"]:
            ln += " — " + "; ".join(d["reasons"][:2])
        lines.append(ln)
    lines += ["", "Сделано за 24 ч:"]
    done = []
    for kind, w in sorted(a["workflows"].items()):
        if w["last_success_ms"] is not None and now - w["last_success_ms"] <= DAY_MS:
            done.append(f"• {kind}: последний успешный запуск {_fmt(w['last_success_ms'])}")
        elif w["last_created_ms"] is not None and now - w["last_created_ms"] <= DAY_MS:
            done.append(f"• {kind}: запуск {_fmt(w['last_created_ms'])} — статус «{w['last_status']}»")
    lines += done or ["• запусков не было"]
    lines += ["", "Не хватает данных:"]
    lines += [f"• {m['input']}: {m['reason'][:160]}" for m in miss[:10]] or ["• пробелов не найдено"]
    if len(miss) > 10:
        lines.append(f"• … всего пунктов: {len(miss)}")
    lines += ["", f"Приоритеты на {pl['day']} (не больше {pl['hard_cap']} задач в сутки):"]
    for it in pl["items"]:
        b = it["budget"]
        who = "подаёт Директор" if it["submittable"] else "нужен владелец/оператор"
        lines.append(f"• [{it['priority']}] {it['kind']} — {it['reason']} (бюджет: ≤ {b.get('http_requests', 0)} "
                     f"HTTP-запросов, срок ≤ {b.get('timeout_s', 0)} с; {who})")
    if not pl["items"]:
        lines.append("• новых задач не требуется")
    news = getattr(runtime, "news", None)
    if news is not None and hasattr(news, "store"):
        from corp import news as news_mod
        dg = news_mod.digest(news.store, now, hours=48, limit=5, calendar_store=runtime.store)
        lines += ["", "Официальные ленты (48 ч, значимость medium/high по таблице правил):"]
        lines += [f"• {i['observation']}" for i in dg["items"]] or ["• значимых записей нет"]
    blocked = [r for d in a["departments"] for r in d["blocked_roles"] if r.get("reason")]
    if blocked:
        lines += ["", "Заблокированные роли (что мешает):"]
        lines += [f"• {r['agent_id']}: {str(r['reason'])[:160]}" for r in blocked[:8]]
    disk = res.get("disk") or {}
    proc = res.get("process") or {}
    lines += ["", "Ресурсы: " + "; ".join([
        f"данные {_mb(res.get('data_bytes'))}" if res.get("data_bytes") is not None else "базы в памяти",
        f"свободно на диске {disk['free_ratio']:.0%}" if disk.get("free_ratio") is not None else "диск н/д",
        f"память процесса {_mb(proc.get('rss_bytes'))}",
        f"очередь задач {res['queue']['depth']}"])]
    lines += ["", "Ограничения:"] + [f"• {x}" for x in LIMITATIONS]
    paraphrase = None
    if ai is not None:
        try:
            paraphrase = ai.run("summarize_report", {
                "observations": [ln[2:] for ln in lines if ln.startswith("• ")][:20],
                "missing_data": [m["input"] for m in miss[:20]],
                "not_concluded": ["прогнозы рынка", "торговые решения"]})
            lines += ["", f"Пересказ ({paraphrase.get('produced_by')}): {paraphrase.get('text', '')}"]
        except Exception:  # noqa: BLE001 — пересказ необязателен
            paraphrase = None
    text = "\n".join(_clean(lines))
    return {"text": text, "as_of_ms": now, "assessment": a, "missing_data": miss, "plan": pl, "resources": res,
            "paraphrase": paraphrase, "trading_permission": "none"}


# ------------------------------------------------------------------ обработчик оркестратора
def make_handler(runtime):
    """Обработчик для агента ai_management.ai_director (подключение — Runtime._handlers()).

    Вход задачи: `submit` (подать план через Coordinator, по умолчанию нет), `cap` (≤ MAX_TASKS_PER_DAY),
    `owner_user_id` подачи (по умолчанию None — служебные workflow)."""
    def h_director(ctx):
        now = ctx.input.get("as_of_ms") or _now_ms(runtime, None)
        rep = owner_summary(runtime, int(now))
        out = {"report_kind": "director", "text": rep["text"], "as_of_ms": rep["as_of_ms"],
               "departments": rep["assessment"]["departments"], "workflows": rep["assessment"]["workflows"],
               "recent_errors": rep["assessment"]["recent_errors"], "missing_data": rep["missing_data"],
               "plan": rep["plan"], "resources": rep["resources"], "trading_permission": "none",
               "submitted": None}
        if ctx.input.get("submit"):
            out["submitted"] = submit_planned(runtime, int(now), owner_user_id=ctx.input.get("owner_user_id"),
                                              cap=int(ctx.input.get("cap") or MAX_TASKS_PER_DAY),
                                              plan_result=rep["plan"])
        ctx.limitations = list(LIMITATIONS)
        ctx.provenance = [{"source": "orchestrator", "kind": "task_history"}, {"source": "event_journal"},
                          {"source": "agent_registry"}]
        ctx.confidence = "rules"
        return out
    return h_director


def h_director(ctx, runtime=None):
    """Совместимость: обработчик без фабрики требует runtime (обычно — через make_handler)."""
    if runtime is None:
        raise RuntimeError("h_director: используйте director.make_handler(runtime)")
    return make_handler(runtime)(ctx)
