"""Синхронизация фактических результатов торгового отдела с платформой и 3D.

ПК владельца → сервер: сводка `research_summary.json` (контракт cp-mt5-research/1 с разделом desk cp-mt5-desk/1)
без цен, котировок, SL/TP и номера счёта (`summary._scrub`). Сервер читает файл только на чтение
(MT5_RESEARCH_SUMMARY → панель владельца, `/api/3d/finance` → счётчики для 3D).

Передача — scp по ключу деплоя в домашний конфиг `~/cp-private/mt5/sync.env` (вне git):
    SYNC_SSH_HOST=deploy@<сервер>
    SYNC_SSH_KEY=<путь к ключу>
    SYNC_KNOWN_HOSTS=<путь к known_hosts>
    SYNC_REMOTE_PATH=/opt/cryptopilot/data/mt5/research_summary.json
Нет файла — синхронизации нет (честное «not_configured»), торговый цикл от этого не зависит.
Запись на сервере атомарная: во временный файл, затем mv.
"""
from __future__ import annotations

import glob
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from brokers.mt5 import desk as D
from brokers.mt5.research import summary

KEYS = ("SYNC_SSH_HOST", "SYNC_SSH_KEY", "SYNC_KNOWN_HOSTS", "SYNC_REMOTE_PATH")


def load_cfg(path: Path) -> dict | None:
    if not path.exists():
        return None
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg if all(cfg.get(k) for k in KEYS) else None


def _latest_report(private: Path) -> dict | None:
    files = sorted(f for f in glob.glob(str(private / "research" / "report-*.json")) if "scratch" not in f)
    return json.loads(Path(files[-1]).read_text(encoding="utf-8")) if files else None


def _forward(private: Path) -> list[dict]:
    p = private / "forward.db"
    if not p.exists():
        return []
    import sqlite3
    con = sqlite3.connect(str(p))
    try:
        rows = con.execute("SELECT hypothesis_id, body FROM evaluations ORDER BY at").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    return list({h: json.loads(b) for h, b in rows}.values())


def export(private: Path, store: D.DeskStore, status: dict | None, *, connection: dict | None = None) -> Path:
    cyc = dict(status or {})
    if cyc:
        cyc["status"] = cyc.get("stopped") or cyc.get("idle_reason") or "ok"
    s = summary.build(_latest_report(private), cyc or None, _forward(private), connection,
                      desk=D.owner_view(store, status))
    s["exported_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = private / "research_summary.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, out)
    return out


def push(path: Path, cfg: dict | None, *, run=subprocess.run) -> dict:
    if not cfg:
        return {"status": "not_configured"}
    scp, ssh = shutil.which("scp") or "scp", shutil.which("ssh") or "ssh"
    opts = ["-i", cfg["SYNC_SSH_KEY"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", f"UserKnownHostsFile={cfg['SYNC_KNOWN_HOSTS']}", "-o", "ConnectTimeout=15"]
    remote = cfg["SYNC_REMOTE_PATH"]
    tmp = remote + ".tmp"
    r = run([scp, *opts, str(path), f"{cfg['SYNC_SSH_HOST']}:{tmp}"], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return {"status": "error", "stage": "scp", "detail": (r.stderr or "")[-300:]}
    d = str(Path(remote).parent).replace("\\", "/")
    cmd = f"mkdir -p {shlex.quote(d)} && chmod 644 {shlex.quote(tmp)} && mv -f {shlex.quote(tmp)} {shlex.quote(remote)}"
    r = run([ssh, *opts, cfg["SYNC_SSH_HOST"], cmd], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return {"status": "error", "stage": "mv", "detail": (r.stderr or "")[-300:]}
    return {"status": "ok", "remote": remote}
