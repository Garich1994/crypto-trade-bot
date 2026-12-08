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


# ------------------------------------------------------------------ наборы: все остальные базы (Phase 07.2)
#
# Кроме базы приложения (journal.db) в data/ появляются базы новых модулей: Market Data Engine (market_data.db),
# Strategy Lab, Backtesting, Market Intelligence, корпорация (data/corp/*.db). Набор — согласованные копии ВСЕХ
# таких файлов SQLite в одном каталоге data/backups/sets/<вид>-<время>/ с manifest.json (исходный путь, размер,
# sha256, число строк по таблицам). Набор проверяется целиком и восстанавливается целиком.

SETS_DIR = "sets"
MANIFEST = "manifest.json"
_SET_RE = re.compile(r"^(daily|predeploy)-(\d{8}T\d{6}Z)$")
_SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_KEEP_SETS = 3
DEFAULT_SETS_MAX_TOTAL_MB = 4096
MIN_FREE_RESERVE_MB = 1024
FREEZE_TIMEOUT_SEC = 15.0            # сколько ждать блокировку записи каждой базы для общего снимка
RESTORE_MARKER = ".restore-in-progress.json"
QUARANTINE_DIR = "quarantine"


def discover_dbs(root, exclude=()) -> list[Path]:
    """Все файлы SQLite `*.db` под root, кроме exclude (файлы или каталоги, например data/backups)."""
    root = Path(root)
    excl = [Path(e).resolve() for e in exclude]
    out = []
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*.db")):
        try:
            rp = p.resolve()
            if not p.is_file() or any(rp == e or e in rp.parents for e in excl):
                continue
            with open(p, "rb") as fh:
                if fh.read(16) != _SQLITE_MAGIC:
                    continue
        except OSError:
            continue
        out.append(p)
    return out


def _set_name(rel: str) -> str:
    return rel.replace("/", "__")


def _freeze_snapshot(dbs: list[Path], timeout: float = FREEZE_TIMEOUT_SEC) -> list[sqlite3.Connection]:
    """Единая точка во времени для всех баз (Phase 07.3).

    1) Берём блокировку записи (`BEGIN IMMEDIATE`) во ВСЕХ базах сразу, в фиксированном порядке — пока она
       держится, ни одна база не может зафиксировать изменения; 2) в каждой базе открываем читающую транзакцию —
       её снимок соответствует одному моменту для всех баз; 3) сразу отпускаем блокировки записи.
    Для баз в режиме WAL запись приложения останавливается лишь на миллисекунды: дальше копия читается из
    закреплённого снимка. Для баз без WAL читающая транзакция до конца копирования задерживает фиксацию записей
    (приложение ждёт по своему busy timeout). Возвращает читающие соединения с открытыми транзакциями.
    """
    writers: list[sqlite3.Connection] = []
    readers: list[sqlite3.Connection] = []
    try:
        for p in dbs:
            w = sqlite3.connect(p, timeout=timeout, isolation_level=None)
            writers.append(w)
            w.execute("BEGIN IMMEDIATE")
        for p in dbs:
            r = _ro(p)
            r.isolation_level = None
            readers.append(r)
            r.execute("BEGIN")
            r.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()   # снимок закреплён
    except sqlite3.Error as exc:
        for c in readers:
            c.close()
        raise BackupError(f"не удалось получить согласованный снимок баз: {exc}") from exc
    finally:
        for w in writers:
            try:
                w.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            w.close()
    return readers


def _schema_sig(con: sqlite3.Connection) -> dict:
    sql = "\n".join(r[0] or "" for r in con.execute(
        "SELECT sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"))
    return {"user_version": int(con.execute("PRAGMA user_version").fetchone()[0]),
            "schema_sha256": hashlib.sha256(sql.encode("utf-8")).hexdigest(),
            # без WAL запись приложения в эту базу ждёт до конца её копирования (по busy timeout)
            "source_journal_mode": str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()}


def create_set(root, dest_dir, kind: str = "predeploy", exclude=(), now: datetime | None = None) -> dict:
    """Набор проверенных копий всех баз под root (кроме exclude), снятых в ОДИН момент времени.

    `complete` в manifest: набор покрывает все базы под root (исключены только каталоги, например
    data/backups). Только полный набор при восстановлении убирает «лишние» базы, появившиеся позже.
    """
    import shutil
    if kind not in KINDS:
        raise BackupError(f"неизвестный вид копии: {kind}")
    root, base = Path(root), Path(dest_dir) / SETS_DIR
    dbs = discover_dbs(root, exclude)
    complete = not any(Path(e).is_file() for e in exclude)
    rel_excl = []
    for e in exclude:
        try:
            rel_excl.append(Path(e).resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            pass
    base.mkdir(parents=True, exist_ok=True)
    need = sum(p.stat().st_size + (Path(str(p) + "-wal").stat().st_size if Path(str(p) + "-wal").exists() else 0)
               for p in dbs)
    free = shutil.disk_usage(base).free
    if free < 2 * need + MIN_FREE_RESERVE_MB * 1048576:
        raise BackupError(f"мало места для копий: нужно {need / 1048576:.0f} МБ ×2 + резерв "
                          f"{MIN_FREE_RESERVE_MB} МБ, свободно {free / 1048576:.0f} МБ")
    now = now or _now()
    final = base / f"{kind}-{_stamp(now)}"
    for _ in range(120):
        if not final.exists():
            break
        now = now + timedelta(seconds=1)
        final = base / f"{kind}-{_stamp(now)}"
    part = base / f".{final.name}.partial"
    if part.exists():
        shutil.rmtree(part, ignore_errors=True)
    part.mkdir()
    files = []
    readers: list[sqlite3.Connection] = []
    try:
        readers = _freeze_snapshot(dbs)
        frozen_at = _now().isoformat()
        for p, src in zip(dbs, readers):
            rel = p.relative_to(root).as_posix()
            out = part / _set_name(rel)
            src_tables = _tables(src)
            sig = _schema_sig(src)
            dst = sqlite3.connect(out)
            try:
                src.backup(dst)                                    # читает закреплённый снимок
                dst.execute("PRAGMA journal_mode=DELETE")          # копия — один самодостаточный файл без WAL
            finally:
                dst.close()
            chk = verify_backup(out)
            if not chk["ok"]:
                raise BackupError(f"{rel}: копия не прошла проверку: {chk['error']}")
            missing = src_tables - set(chk["tables"])
            if missing:
                raise BackupError(f"{rel}: в копии нет таблиц: " + ", ".join(sorted(missing)))
            files.append({"source": rel, "file": out.name, "size": out.stat().st_size, "sha256": _sha256(out),
                          "tables": chk["tables"], **sig})
        for c in readers:
            c.close()
        readers = []
        man = {"format": 2, "kind": kind, "created_at": now.isoformat(), "frozen_at": frozen_at,
               "consistency": "single-point" if dbs else "empty", "complete": complete, "exclude": rel_excl,
               "root": str(root), "files": files,
               "note": "все базы сняты в один момент (блокировка записи во всех базах → читающие снимки); "
                       "копии через SQLite backup API, без WAL"}
        (part / MANIFEST).write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(part, final)
    except (sqlite3.Error, OSError) as exc:
        raise BackupError(f"не удалось создать набор копий: {exc}") from exc
    finally:
        for c in readers:
            c.close()
        if part.exists():
            shutil.rmtree(part, ignore_errors=True)
    return {"dir": str(final), "name": final.name, "kind": kind, "files": files, "complete": complete,
            "size": sum(f["size"] for f in files)}


def verify_set(set_dir) -> dict:
    """Перепроверить набор: файлы на месте, sha256, integrity_check и число строк совпадают с manifest."""
    d = Path(set_dir)
    res: dict = {"ok": False, "dir": d.name, "files": 0, "problems": []}
    try:
        man = json.loads((d / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        res["problems"].append(f"manifest.json не читается: {exc}")
        return res
    for f in man.get("files", []):
        p = d / f["file"]
        if not p.is_file():
            res["problems"].append(f"{f['source']}: файла нет")
            continue
        if _sha256(p) != f["sha256"]:
            res["problems"].append(f"{f['source']}: контрольная сумма не совпадает")
            continue
        chk = verify_backup(p)
        if not chk["ok"]:
            res["problems"].append(f"{f['source']}: {chk['error']}")
        elif chk["tables"] != f["tables"]:
            res["problems"].append(f"{f['source']}: число строк не совпадает с manifest")
    res["files"] = len(man.get("files", []))
    res["ok"] = not res["problems"]
    return res


def restore_status(root) -> dict | None:
    """Незавершённое восстановление набора (признак `data/.restore-in-progress.json`) или None."""
    p = Path(root) / RESTORE_MARKER
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"set": "?", "phase": "unknown", "note": "признак повреждён"}


def _unlink_sidecars(target: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            Path(str(target) + suffix).unlink()
        except FileNotFoundError:
            pass


def restore_set(set_dir, root, now: datetime | None = None) -> dict:
    """Вернуть базы набора на исходные места под root. Приложение должно быть остановлено (deploy.sh).

    Защищено от прерывания (Phase 07.3):
    1. все файлы сначала копируются рядом как `*.restoring` и сверяются по sha256 — текущие базы не тронуты;
    2. пишется признак `.restore-in-progress.json`; пока он есть, деплой и проверка здоровья сообщают
       о незавершённом восстановлении;
    3. для каждой базы: удаляются её -wal/-shm/-journal (старый WAL не должен попасть в новую базу), затем
       атомарная замена файла;
    4. полный набор (`complete`): базы, которых в наборе нет (появились позже, например после деплоя новой
       фазы), не удаляются, а переносятся в `backups/quarantine/restore-<время>/`;
    5. признак удаляется только в самом конце.
    Повторный запуск того же (или другого полного) набора после сбоя доводит восстановление до конца.
    """
    import shutil
    v = verify_set(set_dir)
    if not v["ok"]:
        raise BackupError("набор не прошёл проверку: " + "; ".join(v["problems"][:3]))
    d, root = Path(set_dir), Path(root)
    man = json.loads((d / MANIFEST).read_text(encoding="utf-8"))
    prev = restore_status(root)
    if prev and prev.get("set") != d.name and not man.get("complete"):
        raise BackupError(f"не завершено восстановление набора {prev.get('set')}: повторите его или восстановите "
                          "ПОЛНЫЙ набор (частичный набор не приводит базы к одному моменту)")
    now = now or _now()
    backups_dir = d.parent.parent
    excl = [backups_dir] + [root / e for e in man.get("exclude", [])]
    in_set = {f["source"] for f in man["files"]}
    extra = []
    if man.get("complete"):
        extra = [p for p in discover_dbs(root, excl) if p.relative_to(root).as_posix() not in in_set]
    staged = []
    try:
        for f in man["files"]:                                            # 1. подготовка, базы не тронуты
            target = root / f["source"]
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".restoring")
            shutil.copyfile(d / f["file"], tmp)
            if _sha256(tmp) != f["sha256"]:
                raise BackupError(f"{f['source']}: подготовленная копия не совпала по sha256")
            staged.append((tmp, target))
    except (OSError, BackupError) as exc:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        raise BackupError(f"подготовка восстановления не удалась, базы не изменены: {exc}") from exc
    quarantine = backups_dir / QUARANTINE_DIR / f"restore-{_stamp(now)}"
    marker = root / RESTORE_MARKER
    marker.write_text(json.dumps({"set": d.name, "set_dir": str(d), "started_at": now.isoformat(),
                                  "phase": "switching", "files": sorted(in_set),
                                  "quarantine": [p.relative_to(root).as_posix() for p in extra],
                                  "quarantine_dir": str(quarantine)}, ensure_ascii=False), encoding="utf-8")
    done = []
    for tmp, target in staged:                                            # 3. замена
        _unlink_sidecars(target)
        os.replace(tmp, target)
        done.append(target.relative_to(root).as_posix())
    moved = []
    for p in extra:                                                       # 4. лишние базы — в карантин
        rel = p.relative_to(root).as_posix()
        dst = quarantine / _set_name(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm", "-journal"):
            s = Path(str(p) + suffix)
            if s.exists():
                os.replace(s, Path(str(dst) + suffix))
        moved.append(rel)
    marker.unlink()                                                       # 5. готово
    return {"restored": done, "quarantined": moved, "quarantine_dir": str(quarantine) if moved else None,
            "resumed_from": prev.get("set") if prev else None}


def list_sets(dest_dir, kind: str | None = None) -> list[dict]:
    out = []
    base = Path(dest_dir) / SETS_DIR
    if not base.is_dir():
        return out
    for d in base.iterdir():
        m = _SET_RE.match(d.name)
        if not m or not d.is_dir() or (kind and m.group(1) != kind):
            continue
        size = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
        out.append({"name": d.name, "kind": m.group(1), "at": _parse_stamp(m.group(2)), "size": size,
                    "path": str(d)})
    out.sort(key=lambda x: x["at"], reverse=True)
    return out


def apply_set_retention(dest_dir, keep: int = DEFAULT_KEEP_SETS,
                        max_total_mb: float = DEFAULT_SETS_MAX_TOTAL_MB) -> dict:
    """Хранить `keep` последних наборов каждого вида и потолок размера; свежий набор вида не удаляется."""
    import shutil
    deleted = []
    base = Path(dest_dir) / SETS_DIR
    if base.is_dir():
        for p in base.glob(".*.partial"):
            try:
                if time.time() - p.stat().st_mtime > 3600:
                    shutil.rmtree(p, ignore_errors=True)
                    deleted.append(p.name)
            except OSError:
                pass
    protected = set()
    for kind in KINDS:
        items = list_sets(dest_dir, kind)
        if items:
            protected.add(items[0]["name"])
        for it in items[max(1, keep):]:
            shutil.rmtree(it["path"], ignore_errors=True)
            deleted.append(it["name"])
    left = list_sets(dest_dir)
    total = sum(i["size"] for i in left)
    for it in sorted(left, key=lambda x: x["at"]):
        if total <= max_total_mb * 1048576:
            break
        if it["name"] in protected:
            continue
        shutil.rmtree(it["path"], ignore_errors=True)
        deleted.append(it["name"])
        total -= it["size"]
    return {"deleted": deleted, "kept": len(list_sets(dest_dir)), "total_mb": round(total / 1048576, 2)}


def run_daily_set(root, dest_dir, exclude=(), *, interval_hours: float = 24.0, now: datetime | None = None,
                  keep: int = DEFAULT_KEEP_SETS, max_total_mb: float = DEFAULT_SETS_MAX_TOTAL_MB) -> dict:
    """Ежедневный набор остальных баз (если они есть). Никогда не бросает исключений; итог — в status.json."""
    now = now or _now()
    st = read_status(dest_dir)
    out: dict = {"ran": False}
    try:
        if not discover_dbs(root, exclude):
            out["note"] = "других баз нет"
        else:
            items = list_sets(dest_dir, "daily")
            if not items or (now - items[0]["at"]).total_seconds() >= interval_hours * 3600:
                info = create_set(root, dest_dir, "daily", exclude, now)
                out = {"ran": True, "set": info["name"], "files": len(info["files"])}
            latest = list_sets(dest_dir, "daily")
            if latest:
                v = verify_set(latest[0]["path"])
                st["sets_last_verify_ok"] = v["ok"]
                if not v["ok"]:
                    raise BackupError("проверка свежего набора: " + "; ".join(v["problems"][:2]))
        ret = apply_set_retention(dest_dir, keep, max_total_mb)
        st["sets"] = {"last_ok_at": now.isoformat() if out.get("ran") else st.get("sets", {}).get("last_ok_at"),
                      "last_set": out.get("set") or st.get("sets", {}).get("last_set"),
                      "kept": ret["kept"], "total_mb": ret["total_mb"], "last_error": None}
    except Exception as exc:  # noqa: BLE001
        st.setdefault("sets", {})["last_error"] = str(exc)[:300]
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
    cs = sub.add_parser("create-set", help="набор проверенных копий всех остальных баз под --root")
    cs.add_argument("--root", required=True)
    cs.add_argument("--dir", required=True)
    cs.add_argument("--kind", default="predeploy", choices=KINDS)
    cs.add_argument("--exclude", action="append", default=[], help="файл или каталог (можно несколько)")
    vs = sub.add_parser("verify-set", help="проверить набор")
    vs.add_argument("path")
    rs = sub.add_parser("restore-set", help="восстановить набор (приложение остановлено)")
    rs.add_argument("path")
    rs.add_argument("--root", required=True)
    rs.add_argument("--yes", action="store_true")
    rst = sub.add_parser("restore-status", help="есть ли незавершённое восстановление набора")
    rst.add_argument("--root", required=True)
    lss = sub.add_parser("list-sets", help="список наборов")
    lss.add_argument("--dir", required=True)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "create-set":
            info = create_set(a.root, a.dir, a.kind, a.exclude)
            apply_set_retention(a.dir)
            names = ", ".join(f["source"] for f in info["files"]) or "баз нет"
            print(f"[ok] набор {info['name']}: {len(info['files'])} баз ({names}), {info['size']} байт, "
                  f"один момент времени, {'полный' if info['complete'] else 'частичный'}, проверен")
            return 0
        if a.cmd == "verify-set":
            r = verify_set(a.path)
            print((f"[ok] набор {r['dir']}: {r['files']} баз, sha256, integrity_check и число строк совпадают"
                   if r["ok"] else "[x] " + "; ".join(r["problems"][:5])))
            return 0 if r["ok"] else 1
        if a.cmd == "restore-set":
            if not a.yes:
                print("[x] восстановление заменит базы — добавьте --yes")
                return 1
            r = restore_set(a.path, a.root)
            if r["resumed_from"]:
                print(f"[!] завершено прерванное ранее восстановление набора {r['resumed_from']}")
            print(f"[ok] восстановлено: {', '.join(r['restored']) or 'нет баз в наборе'}")
            if r["quarantined"]:
                print(f"[ok] базы, которых не было в наборе, перенесены (не удалены): {', '.join(r['quarantined'])} "
                      f"→ {r['quarantine_dir']}")
            return 0
        if a.cmd == "restore-status":
            st = restore_status(a.root)
            if not st:
                print("[ok] незавершённых восстановлений нет")
                return 0
            print(f"[x] НЕЗАВЕРШЁННОЕ восстановление набора {st.get('set')} (начато {st.get('started_at')}). "
                  f"Повторите: bash scripts/deploy.sh restore-set {st.get('set_dir', '<набор>')} --yes")
            return 1
        if a.cmd == "list-sets":
            for it in list_sets(a.dir):
                print(f"{it['name']}  {it['size']} байт")
            return 0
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
