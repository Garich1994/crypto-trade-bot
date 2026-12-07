"""Резервное копирование SQLite: создание, проверка целостности, политика хранения.

Модуль использует ТОЛЬКО стандартную библиотеку и не импортирует остальной проект,
поэтому тот же файл запускается и внутри контейнера, и на хосте сервера
(`python3 backup.py create ...`) — в том числе до первого деплоя новой версии.

Как делается копия: онлайн-копия через sqlite3 backup API (согласованный снимок при
работающем боте) во временный файл `.partial`; затем проверка (`PRAGMA integrity_check`,
наличие всех таблиц источника, контрольная сумма SHA-256 в файле `.sha256`); только
после успешной проверки файл получает итоговое имя. Битая копия никогда не попадает в
список рабочих и никогда не заменяет хорошую.

Имена: `daily-YYYYmmddTHHMMSSZ.db` (по расписанию) и `predeploy-...db` (перед деплоем).
Хранение (по умолчанию): 7 последних ежедневных + по одной на 4 предыдущие недели,
5 преддеплойных, общий потолок размера 500 МБ (самые старые удаляются первыми, но
свежая проверенная копия каждого вида не удаляется никогда).

Копии лежат на том же диске, что и база: это защита от ошибок и порчи данных, но НЕ от
потери сервера. Выгрузку копии на другой компьютер владелец делает вручную (см. DEPLOY.md).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

KINDS = ("daily", "predeploy")
_NAME_RE = re.compile(r"^(daily|predeploy)-(\d{8}T\d{6}Z)\.db$")
STATUS_FILE = "status.json"

DEFAULT_KEEP_DAILY = 7
DEFAULT_KEEP_WEEKLY = 4
DEFAULT_KEEP_PREDEPLOY = 5
DEFAULT_MAX_TOTAL_MB = 500


class BackupError(Exception):
    """Понятная наружу ошибка резервного копирования."""


# ------------------------------------------------------------------ утилиты

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _parse_stamp(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tables(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _counts(con: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in sorted(_tables(con)):
        out[t] = int(con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
    return out


def _ro(path: Path) -> sqlite3.Connection:
    """Соединение только для чтения (файл не изменяется)."""
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)


# ------------------------------------------------------------------ проверка

def verify_backup(path) -> dict:
    """Проверить копию. Возвращает {'ok': bool, 'error': str|None, 'tables': {...}}.

    Проверки: файл не пуст; контрольная сумма совпадает с `.sha256` (если файл есть);
    `PRAGMA integrity_check` = ok; база открывается и таблицы читаются.
    """
    p = Path(path)
    res: dict = {"ok": False, "error": None, "file": p.name, "tables": {}}
    try:
        if not p.is_file() or p.stat().st_size == 0:
            raise BackupError("файл отсутствует или пуст")
        side = p.with_suffix(p.suffix + ".sha256")
        if side.is_file():
            want = side.read_text(encoding="utf-8").split()[0].strip().lower()
            if _sha256(p) != want:
                raise BackupError("контрольная сумма не совпадает (файл изменён или повреждён)")
        con = _ro(p)
        try:
            row = con.execute("PRAGMA integrity_check").fetchall()
            if [r[0] for r in row] != ["ok"]:
                raise BackupError("integrity_check: " + "; ".join(str(r[0]) for r in row[:3]))
            res["tables"] = _counts(con)
        finally:
            con.close()
        res["ok"] = True
    except (BackupError, sqlite3.Error, OSError) as exc:
        res["error"] = str(exc)[:300]
    return res


def check_db(db_path) -> dict:
    """Целостность живой базы (только чтение): для предполётной проверки деплоя."""
    p = Path(db_path)
    if not p.is_file():
        return {"ok": True, "error": None, "note": "файла базы нет (чистая установка)", "tables": {}}
    res: dict = {"ok": False, "error": None, "tables": {}}
    try:
        con = _ro(p)
        try:
            row = con.execute("PRAGMA quick_check").fetchall()
            if [r[0] for r in row] != ["ok"]:
                raise BackupError("quick_check: " + "; ".join(str(r[0]) for r in row[:3]))
            res["tables"] = _counts(con)
        finally:
            con.close()
        res["ok"] = True
    except (BackupError, sqlite3.Error) as exc:
        res["error"] = str(exc)[:300]
    return res


# ------------------------------------------------------------------ создание

def create_backup(db_path, dest_dir, kind: str = "daily", now: datetime | None = None) -> dict:
    """Сделать и проверить копию. При любой ошибке бросает BackupError, ничего не оставляя."""
    if kind not in KINDS:
        raise BackupError(f"неизвестный вид копии: {kind}")
    src_path, dest = Path(db_path), Path(dest_dir)
    if not src_path.is_file():
        raise BackupError(f"нет файла базы: {src_path}")
    dest.mkdir(parents=True, exist_ok=True)
    now = now or _now()
    final = dest / f"{kind}-{_stamp(now)}.db"
    for _ in range(120):  # две копии в одну секунду (деплой + откат): имя сдвигаем, ничего не затираем
        if not final.exists():
            break
        now = now + timedelta(seconds=1)
        final = dest / f"{kind}-{_stamp(now)}.db"
    else:
        raise BackupError("не удалось подобрать свободное имя копии")
    part = dest / f".{final.name}.partial"
    try:
        src = _ro(src_path)
        try:
            src_tables = _tables(src)
            dst = sqlite3.connect(part)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        chk = verify_backup(part)
        if not chk["ok"]:
            raise BackupError("копия не прошла проверку: " + str(chk["error"]))
        missing = src_tables - set(chk["tables"])
        if missing:
            raise BackupError("в копии нет таблиц: " + ", ".join(sorted(missing)))
        digest = _sha256(part)
        os.replace(part, final)
        final.with_suffix(".db.sha256").write_text(f"{digest}  {final.name}\n", encoding="utf-8")
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"не удалось создать копию: {exc}") from exc
    finally:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
    return {"file": final.name, "path": str(final), "kind": kind,
            "size": final.stat().st_size, "sha256": digest, "tables": chk["tables"],
            "created_at": now.isoformat()}


# ------------------------------------------------------------------ хранение

def list_backups(dest_dir, kind: str | None = None) -> list[dict]:
    """Копии по убыванию времени: [{'file','kind','at','size','path'}]."""
    out = []
    d = Path(dest_dir)
    if not d.is_dir():
        return out
    for f in d.iterdir():
        m = _NAME_RE.match(f.name)
        if not m or (kind and m.group(1) != kind):
            continue
        try:
            out.append({"file": f.name, "kind": m.group(1), "at": _parse_stamp(m.group(2)),
                        "size": f.stat().st_size, "path": str(f)})
        except (ValueError, OSError):
            continue
    out.sort(key=lambda x: x["at"], reverse=True)
    return out


def _delete(item: dict) -> None:
    p = Path(item["path"])
    for f in (p, p.with_suffix(p.suffix + ".sha256")):
        try:
            f.unlink()
        except OSError:
            pass


def apply_retention(dest_dir, keep_daily: int = DEFAULT_KEEP_DAILY,
                    keep_weekly: int = DEFAULT_KEEP_WEEKLY,
                    keep_predeploy: int = DEFAULT_KEEP_PREDEPLOY,
                    max_total_mb: float = DEFAULT_MAX_TOTAL_MB) -> dict:
    """Удалить лишние копии. Возвращает {'deleted': [...], 'kept': n, 'total_mb': x, 'warning'}."""
    d = Path(dest_dir)
    deleted: list[str] = []
    # Хвосты неудачных копий старше часа.
    if d.is_dir():
        for f in d.glob(".*.partial"):
            try:
                if time.time() - f.stat().st_mtime > 3600:
                    f.unlink()
                    deleted.append(f.name)
            except OSError:
                pass

    daily = list_backups(d, "daily")
    pre = list_backups(d, "predeploy")
    keep: set[str] = set()
    for it in daily[:max(1, keep_daily)]:
        keep.add(it["file"])
    weeks_seen: set[tuple] = set()
    for it in daily[max(1, keep_daily):]:
        wk = it["at"].isocalendar()[:2]
        if wk not in weeks_seen and len(weeks_seen) < keep_weekly:
            weeks_seen.add(wk)
            keep.add(it["file"])
    for it in pre[:max(1, keep_predeploy)]:
        keep.add(it["file"])

    for it in daily + pre:
        if it["file"] not in keep:
            _delete(it)
            deleted.append(it["file"])

    # Потолок общего размера: удаляем самые старые, кроме свежей копии каждого вида.
    protected = {x[0]["file"] for x in (daily, pre) if x}
    remaining = [i for i in list_backups(d) if i["file"] not in deleted]
    cap = int(max_total_mb * 1024 * 1024)
    total = sum(i["size"] for i in remaining)
    warning = None
    for it in sorted(remaining, key=lambda x: x["at"]):
        if total <= cap:
            break
        if it["file"] in protected:
            continue
        _delete(it)
        deleted.append(it["file"])
        total -= it["size"]
    if total > cap:
        warning = (f"копии занимают {total / 1048576:.1f} МБ при потолке {max_total_mb} МБ, "
                   "но свежие копии не удаляются — увеличьте BACKUP_MAX_TOTAL_MB или освободите диск")
    left = [i for i in list_backups(d)]
    return {"deleted": deleted, "kept": len(left),
            "total_mb": round(sum(i["size"] for i in left) / 1048576, 2), "warning": warning}


# ------------------------------------------------------------------ статус

def read_status(dest_dir) -> dict:
    try:
        return json.loads((Path(dest_dir) / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_status(dest_dir, data: dict) -> None:
    d = Path(dest_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (STATUS_FILE + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, d / STATUS_FILE)


def is_due(dest_dir, interval_hours: float = 24.0, now: datetime | None = None) -> bool:
    """Пора ли делать ежедневную копию: нет копий или последняя старше интервала."""
    items = list_backups(dest_dir, "daily")
    if not items:
        return True
    return ((now or _now()) - items[0]["at"]).total_seconds() >= interval_hours * 3600


def run_daily(db_path, dest_dir, *, interval_hours: float = 24.0, now: datetime | None = None,
              keep_daily: int = DEFAULT_KEEP_DAILY, keep_weekly: int = DEFAULT_KEEP_WEEKLY,
              keep_predeploy: int = DEFAULT_KEEP_PREDEPLOY,
              max_total_mb: float = DEFAULT_MAX_TOTAL_MB) -> dict:
    """Если пора — сделать ежедневную копию, перепроверить свежую, применить хранение.

    Всегда обновляет status.json (в т.ч. при ошибке) и никогда не бросает исключений:
    сбой копирования не должен ронять бота.
    """
    now = now or _now()
    st = read_status(dest_dir)
    st["last_check_at"] = now.isoformat()
    out: dict = {"ran": False}
    try:
        if is_due(dest_dir, interval_hours, now):
            st["last_attempt_at"] = now.isoformat()
            info = create_backup(db_path, dest_dir, "daily", now)
            st.update({"last_ok_at": now.isoformat(), "last_file": info["file"],
                       "last_size": info["size"], "last_sha256": info["sha256"],
                       "last_error": None, "consecutive_failures": 0})
            out = {"ran": True, "file": info["file"]}
        # Перепроверка самой свежей копии (ловит порчу диска между запусками).
        latest = list_backups(dest_dir, "daily")
        if latest:
            v = verify_backup(latest[0]["path"])
            st["last_verify_ok"] = v["ok"]
            st["last_verify_at"] = now.isoformat()
            if not v["ok"]:
                st["last_error"] = "проверка свежей копии: " + str(v["error"])
        ret = apply_retention(dest_dir, keep_daily, keep_weekly, keep_predeploy, max_total_mb)
        st["retention"] = {"kept": ret["kept"], "total_mb": ret["total_mb"],
                           "warning": ret["warning"]}
    except Exception as exc:  # noqa: BLE001
        st["last_error"] = str(exc)[:300]
        st["consecutive_failures"] = int(st.get("consecutive_failures", 0)) + 1
        out = {"ran": False, "error": str(exc)[:300]}
    try:
        _write_status(dest_dir, st)
    except OSError:
        pass
    return out


# ------------------------------------------------------------------ CLI

def _cli(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # русский текст не должен ронять скрипт на «узкой» кодировке
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description="Резервные копии SQLite CryptoPilot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="создать и проверить копию")
    c.add_argument("--db", required=True)
    c.add_argument("--dir", required=True)
    c.add_argument("--kind", default="predeploy", choices=KINDS)
    v = sub.add_parser("verify", help="проверить копию")
    v.add_argument("path")
    k = sub.add_parser("check-db", help="проверить целостность живой базы (только чтение)")
    k.add_argument("--db", required=True)
    p = sub.add_parser("prune", help="применить политику хранения")
    p.add_argument("--dir", required=True)
    p.add_argument("--max-mb", type=float, default=DEFAULT_MAX_TOTAL_MB)
    ls = sub.add_parser("list", help="список копий")
    ls.add_argument("--dir", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "create":
            info = create_backup(a.db, a.dir, a.kind)
            print(f"[ok] копия {info['file']} ({info['size']} байт), проверена, sha256 {info['sha256'][:12]}…")
            return 0
        if a.cmd == "verify":
            r = verify_backup(a.path)
            print(("[ok] " if r["ok"] else "[x] ") + (r["file"] if r["ok"] else str(r["error"])))
            return 0 if r["ok"] else 1
        if a.cmd == "check-db":
            r = check_db(a.db)
            print(("[ok] база целостна" if r["ok"] else "[x] " + str(r["error"])) +
                  (f" ({r['note']})" if r.get("note") else ""))
            return 0 if r["ok"] else 1
        if a.cmd == "prune":
            r = apply_retention(a.dir, max_total_mb=a.max_mb)
            print(f"[ok] удалено {len(r['deleted'])}, осталось {r['kept']}, {r['total_mb']} МБ")
            if r["warning"]:
                print("[!] " + r["warning"])
            return 0
        if a.cmd == "list":
            for it in list_backups(a.dir):
                print(f"{it['file']}  {it['size']} байт")
            return 0
    except BackupError as exc:
        print(f"[x] {exc}")
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
