"""Синхронизация фактических результатов торгового отдела с платформой и 3D.

ПК владельца → сервер: сводка `research_summary.json` (контракт cp-mt5-research/1 с разделом desk cp-mt5-desk/1)
без цен, котировок, SL/TP и номера счёта (`summary._scrub`). Сервер читает файл только на чтение
(MT5_RESEARCH_SUMMARY → панель владельца, `/api/3d/finance` → счётчики для 3D).

Конфиг — `~/cp-private/mt5/sync.env` (вне git). Два способа передачи:

  SYNC_MODE=receiver (рекомендуется): отдельный ключ, который на сервере может только принять сводку —
  в authorized_keys стоит `restrict,command="~/cp-tools/mt5_sync_receive.sh"`; файл передаётся через stdin,
  сервер сам проверяет контракт и отсутствие цен/номера счёта и атомарно кладёт его на место.
      SYNC_MODE=receiver
      SYNC_SSH_HOST=deploy@<сервер>
      SYNC_SSH_KEY=<путь к ключу выгрузки>
      SYNC_KNOWN_HOSTS=<путь к known_hosts>

  SYNC_MODE=scp (прежний): scp по ключу деплоя во временный файл и mv (нужен SYNC_REMOTE_PATH).

Нет файла — синхронизации нет (честное «not_configured»), торговый цикл от этого не зависит.
Отдельная выгрузка без терминала MT5 и без заявок: `python -m brokers.mt5.sync export --push`
(её запускает задание Windows «CryptoPilot MT5 Sync» раз в 15 минут — `python -m brokers.mt5.sync install-task`).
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
RECEIVER_KEYS = ("SYNC_SSH_HOST", "SYNC_SSH_KEY", "SYNC_KNOWN_HOSTS")
#: на ПК задание выгрузки запускается раз в 15 минут; сервер считает сводку устаревшей через час
EXPORT_EVERY_MIN = 15


def load_cfg(path: Path) -> dict | None:
    if not path.exists():
        return None
    cfg = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    need = RECEIVER_KEYS if cfg.get("SYNC_MODE") == "receiver" else KEYS
    return cfg if all(cfg.get(k) for k in need) else None


def _latest_report(private: Path) -> dict | None:
    # по времени записи, а не по имени: «report-htf-…» и «report-xinst-…» иначе всегда «новее» обычного отчёта
    files = sorted((f for f in glob.glob(str(private / "research" / "report-*.json")) if "scratch" not in Path(f).name),
                   key=lambda f: (os.path.getmtime(f), f))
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


def export(private: Path, store: D.DeskStore, status: dict | None, *, connection: dict | None = None,
           ledger_path: Path | None = None, lab_path: Path | None = None, shadow_path: Path | None = None,
           status_age_s: int | None = None, alpaca_root: Path | None = None) -> Path:
    """Сводка для сервера. Контуры раздельно: исследование (исторические тесты), внешняя демо-торговля MT5
    (desk.trades — позиции и результаты по журналу исполнения), MT5 Shadow (shadow — виртуальные позиции по версиям
    модели), Alpaca Paper и Alpaca Shadow (alpaca.paper / alpaca.shadow); активность агентов. Все личные базы и файлы —
    только чтение, сети здесь нет (снимок paper-счёта обновляет `main export`); новые разделы при ошибке дают
    «нет данных» и не мешают выгрузке остального."""
    from brokers.alpaca import owner_results as ALP
    from brokers.mt5 import owner_results as R
    cyc = dict(status or {})
    if cyc:
        cyc["status"] = cyc.get("stopped") or cyc.get("idle_reason") or "ok"
    view = D.owner_view(store, status)
    if ledger_path is not None:
        view["trades"] = R.safe(R.desk_trades, ledger_path, store, status)
    shadow = R.safe(R.shadow_view, shadow_path or Path(private) / "shadow.db")
    alpaca = ALP.section(Path(alpaca_root) if alpaca_root is not None else Path(private).parent)
    agents = R.safe(R.agents_activity, Path(private), store, status, shadow=shadow, status_age_s=status_age_s,
                    lab_path=lab_path or Path(private) / "strategy_lab_mt5.db", alpaca_shadow=alpaca.get("shadow"))
    s = summary.build(_latest_report(private), cyc or None, _forward(private), connection,
                      desk=view, shadow=shadow, agents_activity=agents, alpaca=alpaca)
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
    if cfg.get("SYNC_MODE") == "receiver":
        # ключ выгрузки ограничен на сервере принудительной командой: передаём файл в stdin и имя операции
        r = run([ssh, *opts, "-T", cfg["SYNC_SSH_HOST"], "put-summary"], input=Path(path).read_bytes(),
                capture_output=True, timeout=60)
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        if r.returncode != 0 or out.splitlines()[-1:] != ["ok"]:
            return {"status": "error", "stage": "receiver",
                    "detail": ((r.stderr or b"").decode("utf-8", "replace") + " " + out)[-300:]}
        return {"status": "ok", "remote": "receiver"}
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


def export_offline(private: Path, paths: dict) -> Path:
    """Сводка из локальных файлов отдела, БЕЗ подключения к терминалу MT5 и без заявок: последний отчёт
    исследования, проспективный журнал, журнал решений отдела и последний статус цикла (mt5_desk.json).
    Подключение терминала берётся из статуса цикла: свежий (≤ 10 мин) — «connected», иначе «unknown»."""
    status = None
    if paths["status"].exists():
        status = json.loads(paths["status"].read_text(encoding="utf-8"))
    conn = {"status": "unknown", "detail": "торговый цикл не запущен или давно не обновлял статус"}
    age = None
    if status:
        age = round(time.time() - paths["status"].stat().st_mtime)
        if age <= 600 and (status.get("account") or {}).get("mode") == "demo":
            conn = {"status": "connected"}                       # имя сервера и номер счёта не выгружаются
        conn["status_age_s"] = age
    store = D.DeskStore(paths["desk"])
    try:
        return export(private, store, status, connection=conn, ledger_path=paths.get("ledger"),
                      lab_path=paths.get("lab"), status_age_s=age)
    finally:
        store.close()


def main(argv=None) -> int:
    import argparse
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from brokers.mt5 import autostart
    from scripts.mt5_trading import PRIVATE, paths
    ap = argparse.ArgumentParser(prog="python -m brokers.mt5.sync",
                                 description="Сводка торгового отдела MT5 для платформы (без цен и номера счёта)")
    ap.add_argument("cmd", choices=("export", "install-task", "remove-task", "task-status"))
    ap.add_argument("--push", action="store_true", help="после выгрузки передать сводку на сервер (sync.env)")
    a = ap.parse_args(argv)
    for st in (sys.stdout, sys.stderr):                  # консоль Windows (cp1252) и pythonw (вывода нет)
        if st is not None and hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    if a.cmd == "export":
        from brokers.alpaca import owner_results as ALP
        snap = ALP.refresh_from_private(PRIVATE)              # paper-счёт Alpaca: только чтение; нет ключей — «нет данных»
        print(f"[i] Alpaca Paper: {snap.get('status')}")
        out = export_offline(PRIVATE / "mt5", paths(os.environ))
        print(f"[ok] сводка: {out}")
        if a.push:
            res = push(out, load_cfg(PRIVATE / "mt5" / "sync.env"))
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res["status"] == "ok" else 3
        return 0
    if a.cmd == "install-task":
        r = autostart.install_sync(sys.executable, Path(__file__).resolve().parents[2], every_min=EXPORT_EVERY_MIN)
    elif a.cmd == "remove-task":
        r = autostart.remove(task=autostart.SYNC_TASK)
    else:
        r = autostart.status(task=autostart.SYNC_TASK)
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r.get("ok", True) else 4


if __name__ == "__main__":
    raise SystemExit(main())
