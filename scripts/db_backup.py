"""Согласованные копии дополнительных SQLite-баз (корпорация, Strategy Lab, MDE) — Phase 07.1.

    python scripts/db_backup.py create  --src data/corp --dest data/backups/corp
    python scripts/db_backup.py verify  --dest data/backups/corp/20261207-120000

`scripts/deploy.sh backup` копирует только базу приложения (journal.db). Базы фаз 03–07 лежат отдельно; этот
скрипт копирует каждую `*.db` из каталога через SQLite Online Backup API (копия согласована даже при работающем
процессе, WAL учитывается), проверяет `PRAGMA integrity_check` копии и пишет manifest.json (размер, sha256, число
строк по таблицам). Исходные файлы не изменяются. Восстановление — остановить контейнер и скопировать файлы обратно.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tables(con: sqlite3.Connection) -> dict:
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in sorted(names)}


def create(src: str, dest_root: str) -> dict:
    files = sorted(f for f in os.listdir(src) if f.endswith(".db"))
    if not files:
        raise SystemExit(f"в {src} нет файлов *.db")
    dest = os.path.join(dest_root, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    os.makedirs(dest, exist_ok=False)
    out = {"created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "source_dir": os.path.abspath(src),
           "files": {}}
    for f in files:
        s = sqlite3.connect(f"file:{os.path.join(src, f)}?mode=ro", uri=True, timeout=30)
        d = sqlite3.connect(os.path.join(dest, f))
        try:
            s.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")                   # копия — один самодостаточный файл
            ok = d.execute("PRAGMA integrity_check").fetchone()[0]
            rows = _tables(d)
        finally:
            d.close()
            s.close()
        if ok != "ok":
            raise SystemExit(f"{f}: integrity_check копии = {ok}")
        p = os.path.join(dest, f)
        out["files"][f] = {"bytes": os.path.getsize(p), "sha256": _sha(p), "rows": rows}
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    out["dest"] = dest
    return out


def verify(dest: str) -> dict:
    with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as fh:
        man = json.load(fh)
    bad = []
    for f, meta in man["files"].items():
        p = os.path.join(dest, f)
        if not os.path.exists(p) or _sha(p) != meta["sha256"]:
            bad.append(f"{f}: файл отсутствует или изменён")
            continue
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or _tables(con) != meta["rows"]:
                bad.append(f"{f}: целостность или число строк не совпадает")
        finally:
            con.close()
    return {"dest": dest, "files": len(man["files"]), "problems": bad}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("create", "verify"))
    ap.add_argument("--src")
    ap.add_argument("--dest", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "create":
        if not a.src:
            ap.error("--src обязателен для create")
        r = create(a.src, a.dest)
        print(json.dumps({"dest": r["dest"], "files": {f: m["bytes"] for f, m in r["files"].items()}}, ensure_ascii=False))
        return 0
    r = verify(a.dest)
    print(json.dumps(r, ensure_ascii=False))
    return 0 if not r["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
