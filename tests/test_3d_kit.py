"""Пакет интеграции 3D (Phase 07.3): синхронность с кодом, безопасность, эталонный адаптер, повтор DEMO."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "docs" / "3d"
DEMOS = ("macro_brief_approval", "calendar", "source_failure")
NODE = shutil.which("node")


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


class KitContentTests(unittest.TestCase):
    def test_employees_match_registry(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_3d_kit as kit
        from corp.http import Fetcher
        from corp.runtime import Runtime
        from tests.corp_fixtures import FakeNet
        rt = Runtime(memory=True, fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet()))
        want = json.loads((KIT / "employees.json").read_text(encoding="utf-8"))["employees"]
        self.assertEqual(kit.employees(rt), want, "employees.json устарел: python scripts/build_3d_kit.py")
        md = (KIT / "EMPLOYEES.md").read_text(encoding="utf-8")
        for e in want:
            self.assertIn(f"`{e['agent_id']}`", md)

    def test_demo_events_are_valid_safe_and_ordered(self):
        from corp.journal import EVENT_TYPES
        for name in DEMOS:
            evs = _jsonl(KIT / "demo" / f"{name}.jsonl")
            self.assertGreater(len(evs), 5, name)
            seqs = [e["server_seq"] for e in evs]
            self.assertEqual(seqs, sorted(set(seqs)), name)
            per_wf: dict[str, list[int]] = {}
            for e in evs:
                self.assertEqual(e["schema_version"], 1)
                self.assertIn(e["type"], EVENT_TYPES)
                self.assertEqual(e["owner_user_id"], 1)                       # условный пользователь DEMO
                self.assertEqual(e["visibility"], "user")
                self.assertFalse(re.search(r"order|trade|fill|position|balance|withdraw", e["type"]))
                if e.get("workflow_id") and e.get("wf_seq"):
                    per_wf.setdefault(e["workflow_id"], []).append(e["wf_seq"])
            for wf, ws in per_wf.items():
                self.assertEqual(ws, list(range(1, len(ws) + 1)), f"{name}: wf_seq с пропусками")
        types = {e["type"] for e in _jsonl(KIT / "demo" / "source_failure.jsonl")}
        self.assertTrue({"task.failed", "task.retry_scheduled", "workflow.failed"} <= types)

    def test_sse_transcripts_follow_protocol(self):
        for name in ("stream_snapshot.txt", "stream_resume_since.txt", "stream_last_event_id.txt"):
            text = (KIT / "sse" / name).read_text(encoding="utf-8")
            frames = [f for f in text.split("\n\n") if f.strip()]
            self.assertEqual(frames[0].strip(), "retry: 5000")
            self.assertIn("event: hello", frames[1])
            hello = json.loads(frames[1].split("data: ", 1)[1])
            self.assertEqual(hello["protocol"], "cp-events/1")
            self.assertEqual(hello["scope"], "user")
            kinds = [re.search(r"event: (\w+)", f).group(1) for f in frames[1:]]
            if name == "stream_snapshot.txt":
                self.assertEqual(kinds[:2], ["hello", "snapshot"])
            else:
                self.assertNotIn("snapshot", kinds)
                ids = [int(re.search(r"id: (\d+)", f).group(1)) for f in frames if "event: agent_event" in f]
                self.assertTrue(ids and all(i > hello["since"] for i in ids))

    def test_no_secrets_or_real_identifiers(self):
        bad = [re.compile(p, re.I) for p in (r"\b\d{8,10}:[A-Za-z0-9_-]{30,}", r"bearer\s+[a-z0-9._-]{10,}",
                                             r"api[_-]?key\s*[=:]", r"password\s*[=:]", r"BEGIN [A-Z ]*PRIVATE KEY",
                                             r"soario", r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b",
                                             r"[\w.+-]+@[\w-]+\.[\w.]+")]
        for p in KIT.rglob("*"):
            if p.is_file():
                text = p.read_text(encoding="utf-8")
                for rx in bad:
                    m = rx.search(text)
                    self.assertIsNone(m, f"{p.relative_to(KIT)}: {m.group(0) if m else ''}")
                for uid in re.findall(r'"owner_user_id": ("?[\w]+"?)', text):
                    self.assertIn(uid, ("1", "null"), p.name)

    def test_manifest_matches_files(self):
        man = json.loads((KIT / "MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(man["protocol"], "cp-events/1")
        listed = {f["path"]: f["sha256"] for f in man["files"]}
        actual = {p.relative_to(KIT).as_posix(): hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                  for p in KIT.rglob("*") if p.is_file() and p.name != "MANIFEST.json"}
        self.assertEqual(listed, actual, "MANIFEST.json устарел: python scripts/build_3d_kit.py")


@unittest.skipUnless(NODE, "нет Node.js")
class AdapterTests(unittest.TestCase):
    SCRIPT = r"""
const fs = require("fs"), path = require("path");
const kit = process.argv[process.argv.length - 1];
const A = require(path.join(kit, "adapter", "cp_events_adapter.js"));
const emps = JSON.parse(fs.readFileSync(path.join(kit, "employees.json"), "utf8")).employees;
const out = {};
for (const name of ["macro_brief_approval", "calendar", "source_failure"]) {
  const evs = fs.readFileSync(path.join(kit, "demo", name + ".jsonl"), "utf8").split("\n").filter(Boolean).map(JSON.parse);
  const moments = JSON.parse(fs.readFileSync(path.join(kit, "demo", name + ".states.json"), "utf8"));
  out[name] = moments.map(m => {
    const r = new A.CorpStateReducer(emps);
    let now = 0;
    for (const e of evs) { if (e.server_seq <= m.server_seq) { r.apply(e); now = Date.parse(e.ts); } }
    const dup = r.apply(evs[0]);                                       // дубль
    r.apply({server_seq: 1e9, type: "future.unknown", agent_id: "x.y", ts: evs[0].ts, extra: 1});
    const got = r.states(now), want = m.agents, diff = [];
    for (const id of Object.keys(want)) {
      if (!got[id] || got[id].operational_state !== want[id].operational_state || got[id].visual_state !== want[id].visual_state)
        diff.push([id, got[id], want[id]]);
    }
    return {moment: m.moment, diff, dup};
  });
}
// снимок + продолжение: передача, известная только из снимка, снимается подтверждением
const r = new A.CorpStateReducer(emps);
r.applySnapshot({server_seq: 10, agents: [{agent_id: "data_center.bls_collector", department_id: "data_center",
  operational_status: "active", operational_state: "idle", pending_handoffs: ["ai_management.ai_coordinator"],
  last_event_ts: "2026-12-07T21:00:00.000Z"}]});
const before = r.visual("data_center.bls_collector", Date.parse("2026-12-07T21:00:01Z"));
r.apply({server_seq: 11, type: "handoff.ack", agent_id: "ai_management.ai_coordinator", ts: "2026-12-07T21:00:01.000Z",
  handoff: {from_agent_id: "data_center.bls_collector", result_id: "r1"}});
out.snapshot = {before, after: r.visual("data_center.bls_collector", Date.parse("2026-12-07T21:00:02Z"))};
console.log(JSON.stringify(out));
"""

    def test_reference_adapter_reproduces_server_states(self):
        r = subprocess.run([NODE, "-e", self.SCRIPT, str(KIT)], capture_output=True, text=True, encoding="utf-8",
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        for name in DEMOS:
            for m in out[name]:
                self.assertEqual(m["diff"], [], f"{name} / {m['moment']}")
                self.assertFalse(m["dup"])
        self.assertEqual(out["snapshot"], {"before": "walking_to:ai_management", "after": "at_desk_idle"})


#: Согласованный сценарий (docs/3d/TEST_SCENARIOS.md, S5/S6): повтор задачи и потерянная передача.
RETRY_LOST = [
    {"server_seq": 1, "type": "task.started", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:00:00.000Z", "payload": {"name": "collect_bls"}},
    {"server_seq": 2, "type": "task.retry_scheduled", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:00:01.000Z", "error": {"code": "TEMPORARY", "message": "сеть", "retryable": True}},
    {"server_seq": 3, "type": "task.started", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:00:31.000Z", "payload": {"name": "collect_bls"}},
    {"server_seq": 4, "type": "task.succeeded", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:00:32.000Z"},
    {"server_seq": 5, "type": "handoff.sent", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:00:32.000Z", "handoff": {"result_id": "r1", "to_agent_id": "intelligence.macro_analyst"}},
    {"server_seq": 6, "type": "handoff.redelivered", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:01:32.000Z", "handoff": {"result_id": "r1", "to_agent_id": "intelligence.macro_analyst"}},
    {"server_seq": 7, "type": "handoff.lost", "agent_id": "data_center.bls_collector", "task_id": "t1",
     "ts": "2026-12-08T10:02:32.000Z", "handoff": {"result_id": "r1", "to_agent_id": "intelligence.macro_analyst"},
     "error": {"code": "HANDOFF_LOST", "message": "получение не подтверждено", "retryable": False}},
]
RETRY_LOST_WANT = {1: ("running", "at_desk_working"), 2: ("idle", "at_desk_idle"), 3: ("running", "at_desk_working"),
                   4: ("idle", "at_desk_idle"), 5: ("idle", "walking_to:intelligence"),
                   6: ("idle", "walking_to:intelligence"), 7: ("idle", "at_desk_idle")}


class _Journal:
    def __init__(self, evs):
        self.evs = evs

    def head_seq(self):
        return self.evs[-1]["server_seq"] if self.evs else 0

    def query(self, viewer, since=0, limit=1000):
        return {"events": [e for e in self.evs if e["server_seq"] > since], "more": False, "next_since": None}


class RetryAndLostServer(unittest.TestCase):
    def test_server_state_follows_spec(self):
        from datetime import datetime
        from corp.journal import Viewer
        from corp.registry import AgentRegistry
        from corp.state import operational_states, visual_state
        reg = AgentRegistry(":memory:")
        for n, (op, vis) in RETRY_LOST_WANT.items():
            st = operational_states(reg, _Journal(RETRY_LOST[:n]), Viewer(1, is_owner=True))["states"]
            got = st["data_center.bls_collector"]
            self.assertEqual(got["operational_state"], op, n)
            self.assertEqual(visual_state(got, idle_s=1.0, registry=reg), vis, n)


@unittest.skipUnless(NODE, "нет Node.js")
class RetryAndLostAdapter(unittest.TestCase):
    def test_adapter_follows_spec(self):
        script = r"""
const fs = require("fs"), path = require("path");
const kit = process.argv[process.argv.length - 2], evs = JSON.parse(process.argv[process.argv.length - 1]);
const A = require(path.join(kit, "adapter", "cp_events_adapter.js"));
const emps = JSON.parse(fs.readFileSync(path.join(kit, "employees.json"), "utf8")).employees;
const out = {};
for (let n = 1; n <= evs.length; n++) {
  const r = new A.CorpStateReducer(emps);
  evs.slice(0, n).forEach((e) => r.apply(e));
  const s = r.states(Date.parse(evs[n - 1].ts) + 1000)["data_center.bls_collector"];
  out[n] = [s.operational_state, s.visual_state, (r.agents["data_center.bls_collector"].indicator || {}).type || null];
}
console.log(JSON.stringify(out));
"""
        r = subprocess.run([NODE, "-e", script, str(KIT), json.dumps(RETRY_LOST)], capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        for n, (op, vis) in RETRY_LOST_WANT.items():
            self.assertEqual(out[str(n)][:2], [op, vis], n)
        self.assertEqual(out["2"][2], "retry")
        self.assertEqual(out["7"][2], "handoff_lost")


class ReplayToolTests(unittest.TestCase):
    def test_replay_serves_protocol_frames(self):
        sys.path.insert(0, str(KIT / "tools"))
        import replay_sse
        srv = replay_sse.serve(str(KIT / "demo" / "calendar.jsonl"), port=0, delay=0.0, heartbeat_s=15.0)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            text = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events/stream", timeout=10).read().decode()
            kinds = re.findall(r"event: (\w+)", text)
            self.assertEqual(kinds[:2], ["hello", "snapshot"])
            self.assertEqual(kinds.count("agent_event"), len(_jsonl(KIT / "demo" / "calendar.jsonl")))
            self.assertEqual(kinds[-1], "reconnect")
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/events/stream", headers={"Last-Event-ID": "10"})
            text = urllib.request.urlopen(req, timeout=10).read().decode()
            ids = [int(x) for x in re.findall(r"id: (\d+)", text)]
            self.assertNotIn("event: snapshot", text)
            self.assertTrue(ids and min(ids) > 10)
            self.assertEqual(srv.server_address[0], "127.0.0.1")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
