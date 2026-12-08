"""Сборка безопасного пакета интеграции 3D-офиса (Phase 07.3): docs/3d/.

    python scripts/build_3d_kit.py

Что генерируется (из НАСТОЯЩЕГО кода сервера, на фикстурах без сети):
- docs/3d/employees.json, docs/3d/EMPLOYEES.md — реестр сотрудников из corp/registry.py;
- docs/3d/demo/*.jsonl — события DEMO workflow (макро-бриф с подтверждением владельца, календарь, сбой источника);
- docs/3d/demo/*.states.json — какие Operational/Visual State должен показать клиент в ключевые моменты;
- docs/3d/sse/*.txt — запись реального потока /api/events/stream (cp-events/1): снимок и продолжение по курсору;
- docs/3d/MANIFEST.json — список файлов пакета и их sha256.
Секретов и пользовательских данных нет: тестовый токен не сохраняется, владелец событий — условный пользователь 1,
числа в payload — образец структуры из фикстур, а не реальные публикации. Финансовых и торговых событий нет.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
KIT = os.path.join(ROOT, "docs", "3d")
DEMO_USER = 1                     # условный пользователь DEMO (не реальный Telegram id)
_HANDWRITTEN = ("README.md", "SPEC_v1.md", "INTEGRATION.md", "PROTOCOL_cp-events-1.md", "SSE_ADAPTER.md",
                "TEST_SCENARIOS.md", "CONTRACT_OWNER_FINANCE.md",
                "adapter/cp_events_adapter.js", "tools/replay_sse.py", "sample_events.jsonl")


def _runtime(fail: dict | None = None):
    from corp.http import Fetcher
    from corp.runtime import Runtime
    from tests.corp_fixtures import Clock, FakeNet
    clock = Clock()
    return Runtime(memory=True, clock=clock, fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet(fail=fail),
                                                             clock=clock)), clock


def _events(rt) -> list[dict]:
    from corp.journal import Viewer
    return rt.journal.query(Viewer(DEMO_USER, is_owner=False), limit=1000)["events"]


def _states(rt, moment: str) -> dict:
    from corp.journal import Viewer
    from corp.state import operational_states, visual_state
    st = operational_states(rt.registry, rt.journal, Viewer(DEMO_USER, is_owner=False))
    out = {}
    for aid, op in sorted(st["states"].items()):
        idle = 0.0 if op.get("last_event_ts") else None        # «сразу после события»: простоя нет
        out[aid] = {"operational_state": op["operational_state"],
                    "visual_state": visual_state(op, idle_s=idle, registry=rt.registry)}
    return {"moment": moment, "server_seq": st["server_seq"], "agents": out}


def scenario_macro_brief_approval():
    rt, _ = _runtime()
    rt.start_macro_brief(owner_user_id=DEMO_USER, idempotency_key="demo-approval", require_owner_approval=True)
    rt.drain(sleep=lambda s: None)
    waiting = _states(rt, "ожидание подтверждения владельцем (до решения)")
    from corp.journal import Viewer  # noqa: F401
    wf = rt.orch.workflows(is_owner=True)[0]["workflow_id"]
    for t in rt.orch.workflow(wf)["tasks"]:
        if t["status"] == "awaiting_approval":
            rt.orch.approve(t["task_id"], actor_id=DEMO_USER)
    rt.drain(sleep=lambda s: None)
    return rt, [waiting, _states(rt, "после завершения workflow")]


def scenario_calendar():
    rt, _ = _runtime()
    rt.start("calendar", owner_user_id=DEMO_USER, idempotency_key="demo-calendar")
    rt.drain(sleep=lambda s: None)
    return rt, [_states(rt, "после завершения workflow")]


def scenario_source_failure():
    rt, clock = _runtime(fail={"api.bls.gov": [None] * 20})          # источник BLS недоступен
    rt.start_macro_brief(owner_user_id=DEMO_USER, idempotency_key="demo-failure")

    def wait(s):
        clock.advance(max(s, 60.0))                                    # паузы повторов — по часам фикстуры
    rt.drain(sleep=wait)
    return rt, [_states(rt, "после завершения workflow со сбоем источника")]


def scenario_market_review():
    """Обзор рынка личного режима на СИНТЕТИЧЕСКИХ свечах (не лицензированные данные Gemini).
    В событиях журнала нет цен и рыночных значений — только ход работы агентов."""
    import tempfile
    import time as _t
    from unittest import mock
    from corp.http import Fetcher
    from corp.market_desk import MarketDesk
    from corp.runtime import Runtime
    from tests.corp_fixtures import Clock, FakeNet
    from tests.test_market_desk import FakeProvider
    clock = Clock()
    d = tempfile.mkdtemp(prefix="cp3d-")
    with mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(DEMO_USER), "SAFETY_MAX_DATA_AGE_SEC": "60"}):
        desk = MarketDesk(store_path=os.path.join(d, "synthetic.db"), provider=FakeProvider(), clock=_t.time)
        rt = Runtime(memory=True, clock=clock, market_desk=desk,
                     fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet(), clock=clock))
        rt.start("market_review", owner_user_id=DEMO_USER, idempotency_key="demo-market")
        rt.drain(sleep=lambda s: None)
    return rt, [_states(rt, "после завершения обзора рынка (синтетические данные)")]


SCENARIOS = {"macro_brief_approval": scenario_macro_brief_approval, "calendar": scenario_calendar,
             "source_failure": scenario_source_failure, "market_review": scenario_market_review}


def _dump_jsonl(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for e in rows:
            f.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")


def _dump_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def employees(rt) -> list[dict]:
    keep = ("agent_id", "display_name", "role", "department_id", "department_name", "agent_kind", "operational_status",
            "critical", "enabled", "version", "capabilities", "supported_workflows")
    return [{k: (list(s[k]) if isinstance(s[k], (tuple, set)) else s[k]) for k in keep} for s in rt.registry.all()]


def employees_md(emps: list[dict]) -> str:
    lines = ["# Реестр сотрудников виртуальной корпорации (для 3D-офиса)", "",
             "Генерируется из `corp/registry.py` скриптом `scripts/build_3d_kit.py`; машиночитаемая версия — "
             "`employees.json`. `agent_id` постоянен и служит ключом рабочего места в сцене.", "",
             "Статус `planned`/`unavailable` → в офисе вакансия (`not_hired`), а не работающий сотрудник.", "",
             "| agent_id | Сотрудник | Отдел | Вид | Статус | Критичный |", "|---|---|---|---|---|---|"]
    for e in sorted(emps, key=lambda x: (x["department_id"], x["agent_id"])):
        lines.append(f"| `{e['agent_id']}` | {e['display_name']} | {e['department_name']} (`{e['department_id']}`) | "
                     f"{e['agent_kind']} | {e['operational_status']} | {'да' if e['critical'] else 'нет'} |")
    deps = sorted({(e["department_id"], e["department_name"]) for e in emps})
    lines += ["", f"Всего сотрудников: {len(emps)}; отделов: {len(deps)}; реализовано (`active`): "
                  f"{sum(e['operational_status'] == 'active' for e in emps)}.", ""]
    return "\n".join(lines)


async def capture_sse(rt) -> dict[str, str]:
    """Реальный HTTP-поток /api/events/stream обычного пользователя DEMO_USER: снимок и продолжение по курсору."""
    from aiohttp.test_utils import TestClient, TestServer
    from tests.helpers import fresh_env, sign_init_data
    fresh_env(OWNER_TELEGRAM_IDS="999999", CORP_API_ENABLED="1")
    from corp import api as corp_api
    from miniapp import server
    server.AUTO_REFRESH = False
    saved = (corp_api.RUNTIME_FACTORY, corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S)
    corp_api.RUNTIME_FACTORY = lambda: rt
    corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S = 0.05, 0.3, 30
    client = TestClient(TestServer(server.create_app(), host="127.0.0.1"))
    await client.start_server()
    out = {}
    try:
        r = await client.post("/api/auth/webapp", json={"init_data": sign_init_data(DEMO_USER)},
                              headers={"X-CP-Request": "1"})
        tok = (await r.json())["token"]
        client.session.cookie_jar.clear()
        h = {"Authorization": f"Bearer {tok}"}

        async def read(path, headers, stop_after_heartbeat=True):
            text = []
            async with client.get(path, headers=headers) as resp:
                async def loop():
                    while True:
                        line = (await resp.content.readline()).decode()
                        if not line:
                            return
                        text.append(line)
                        if stop_after_heartbeat and line.startswith("event: heartbeat"):
                            text.append((await resp.content.readline()).decode())
                            text.append((await resp.content.readline()).decode())
                            return
                try:
                    await asyncio.wait_for(loop(), 10)
                except asyncio.TimeoutError:
                    pass
            return "".join(text)

        out["stream_snapshot.txt"] = await read("/api/events/stream", h)
        evs = _events(rt)
        mid = evs[len(evs) // 2]["server_seq"]
        out["stream_resume_since.txt"] = await read(f"/api/events/stream?since={mid}", h)
        out["stream_last_event_id.txt"] = await read("/api/events/stream", {**h, "Last-Event-ID": str(evs[-3]["server_seq"])})
    finally:
        await client.close()
        corp_api.RUNTIME_FACTORY, corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S = saved
    return out


NATURE_RU = {"math": "математический расчёт", "rules": "правила", "service": "служба данных/инфраструктура",
             "human": "решение человека", "llm": "LLM"}
LEVEL_RU = {"working": "работает", "partial": "частично (ядро готово, данные заблокированы)", "blocked": "заблокирован",
            "merged": "объединён с другой ролью"}


def registry_v2(rt) -> dict:
    """Канонический реестр для 3D (v2): все роли бэкенда без дублирования, с отметкой новых и объединённых."""
    from corp.agent_audit import audit
    rows = audit(rt.registry)
    keep = ("agent_id", "display_name", "role", "department_id", "department_name", "nature", "is_llm", "status",
            "level", "in_3d_v1", "merged_into", "sends_to", "receives_from", "workflows", "blocker")
    out = [{k: r[k] for k in keep} for r in rows]
    for r in out:
        r["desk"] = "vacancy" if r["level"] in ("blocked", "merged") else "staffed"
    return {"source": "corp/registry.py + corp/agent_audit.py", "version": 2, "employees": out,
            "summary": {"records": len(out), "roles": len(out) - sum(1 for r in out if r["merged_into"]),
                        "in_3d_v1": sum(r["in_3d_v1"] for r in out),
                        "new_since_v1": sorted(r["agent_id"] for r in out if not r["in_3d_v1"]),
                        "merged": {r["agent_id"]: r["merged_into"] for r in out if r["merged_into"]},
                        "llm_agents": sum(r["is_llm"] for r in out)},
            "rules": ["agent_id не меняются; объединённая роль остаётся записью с merged_into (рабочее место — вакансия "
                      "с табличкой «объединено»)",
                      "состав отделов брать из GET /api/agents, не зашивать в клиент",
                      "nature=llm сейчас нет ни у одного сотрудника"]}


def agent_registry_md(reg: dict, rows: list[dict]) -> str:
    s = reg["summary"]
    L = ["# Реестр и аудит сотрудников CryptoPilot AI", "",
         "Генерируется `scripts/build_3d_kit.py` из `corp/registry.py` и `corp/agent_audit.py`. Взаимодействия "
         "вычислены из реальных цепочек задач.", "",
         f"Записей: {s['records']} (ролей: {s['roles']}; объединённых записей: {len(s['merged'])}). "
         f"Работают: {sum(r['level'] == 'working' for r in rows)}, частично: "
         f"{sum(r['level'] == 'partial' for r in rows)}, заблокированы: {sum(r['level'] == 'blocked' for r in rows)}. "
         f"LLM-агентов: {s['llm_agents']} — все сотрудники являются программными модулями (расчёт, правила, службы).",
         ""]
    for lvl in ("working", "partial", "blocked", "merged"):
        part = [r for r in rows if r["level"] == lvl]
        if not part:
            continue
        L += [f"## {LEVEL_RU[lvl].capitalize()} ({len(part)})", ""]
        for r in sorted(part, key=lambda x: (x["department_id"], x["agent_id"])):
            L += [f"### `{r['agent_id']}` — {r['display_name']}",
                  f"- Отдел: {r['department_name']} · вид в реестре: {r['registry_kind']} · по сути: "
                  f"{NATURE_RU[r['nature']]} · статус: {r['status']}",
                  f"- Назначение / что реализовано: {r['purpose']}",
                  f"- Код: {r['implementation'] or r['tools']}",
                  f"- Источники: {r['sources']}",
                  f"- Получает от: {', '.join(r['receives_from']) or '—'}; передаёт: {', '.join(r['sends_to']) or '—'}",
                  f"- Workflow: {', '.join(r['workflows']) or '—'}",
                  f"- Ограничения: {r['limitations']}",
                  f"- Критерий готовности: {r['readiness']}"]
            if r["blocker"]:
                L.append(f"- Блокер: {r['blocker']}")
            L.append("")
    return "\n".join(L)


def manifest() -> dict:
    files = []
    for base, _dirs, names in os.walk(KIT):
        for n in sorted(names):
            p = os.path.join(base, n)
            rel = os.path.relpath(p, KIT).replace(os.sep, "/")
            if rel == "MANIFEST.json":
                continue
            with open(p, "rb") as fh:
                files.append({"path": rel, "sha256": hashlib.sha256(fh.read().replace(b"\r\n", b"\n")).hexdigest(),
                              "generated": rel not in _HANDWRITTEN})
    try:
        commit = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    except OSError:
        commit = ""
    return {"package": "cryptopilot-3d-integration", "spec_version": "1.0.0", "protocol": "cp-events/1",
            "event_schema_version": 1, "built_from_commit_parent": commit, "files": sorted(files, key=lambda f: f["path"]),
            "safety": "без секретов и пользовательских данных; владелец событий — условный пользователь 1; "
                      "торговых и финансовых событий нет"}


def main() -> int:
    for sub in ("demo", "sse"):
        os.makedirs(os.path.join(KIT, sub), exist_ok=True)
    first = None
    for name, fn in SCENARIOS.items():
        rt, states = fn()
        first = first or rt
        evs = _events(rt)
        _dump_jsonl(os.path.join(KIT, "demo", f"{name}.jsonl"), evs)
        _dump_json(os.path.join(KIT, "demo", f"{name}.states.json"), states)
        print(f"demo/{name}.jsonl: {len(evs)} событий, типы {sorted({e['type'] for e in evs})}")
    emps = employees(first)
    _dump_json(os.path.join(KIT, "employees.json"), {"source": "corp/registry.py", "employees": emps})
    with open(os.path.join(KIT, "EMPLOYEES.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(employees_md(emps))
    reg = registry_v2(first)
    _dump_json(os.path.join(KIT, "registry_v2.json"), reg)
    from corp import instruments
    _dump_json(os.path.join(KIT, "instruments.json"), {
        "source": "corp/instruments.py", "asset_classes": list(instruments.ASSET_CLASSES),
        "note": "Поддерживаемые инструменты: природа цены (indicative/reference/executable), частота, агрегация. "
                "Разные инструменты одного базового актива (спот, фьючерс, ETF, среднемесячная цена, токен) не "
                "подставляются друг вместо друга; доходность — не цена. Классы equities и indices (индексы акций) — "
                "без разрешённого источника. Значений (цен) в пакете нет.",
        "instruments": instruments.catalog_table()})
    from corp.agent_audit import audit
    with open(os.path.join(ROOT, "docs", "AGENT_REGISTRY.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(agent_registry_md(reg, audit(first.registry)))
    rt, _ = scenario_macro_brief_approval()
    for fname, text in asyncio.run(capture_sse(rt)).items():
        with open(os.path.join(KIT, "sse", fname), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"sse/{fname}: {text.count('event: ')} кадров")
    _dump_json(os.path.join(KIT, "MANIFEST.json"), manifest())
    print(f"employees: {len(emps)}; MANIFEST.json записан")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
