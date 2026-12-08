"""Сборщик 24/7 личного режима владельца: закрытые свечи Gemini (BTC/ETH/SOL-USD) в журнал проспективной проверки.

    python scripts/private_collector.py --owner ID --once          # один проход (для cron каждые 5 минут)
    python scripts/private_collector.py --owner ID --every-min 5   # цикл (для systemd/docker)
    python scripts/private_collector.py --owner ID --check         # сторож: проверить свежесть, при остановке — оповещение
    python scripts/private_collector.py --owner ID --status        # состояние (ASCII JSON, без цен)

ПОДГОТОВЛЕН, НЕ УСТАНОВЛЕН. Установка на сервер — только с разрешения владельца после окончания наблюдения
(deploy/private-collector/README.md).

Гарантии:
- один экземпляр (файл-замок; второй запуск сразу выходит с кодом 75);
- только закрытые свечи (журнал не принимает свечу, интервал которой не закончился), без дублей (повтор с теми же
  значениями — пропуск, с другими — журнал конфликтов), цепочка хешей, журнал неизменяем;
- контроль пропусков: ожидаемое число свечей с начала сбора против записанных, список пропусков за 48 часов;
- момент начала сбора каждого ряда фиксируется один раз (fw_collection) — отдельно от регистрации исследований;
- ограничение запросов: адаптер Gemini ≤ 1 запрос/с; за проход 9 запросов (лимит Gemini — 120/мин);
- восстановление после ошибок: ошибка одного ряда не останавливает остальные; счётчик подряд идущих сбоев;
  после перезагрузки cron/systemd просто запускает следующий проход; свечи, пропущенные за время простоя,
  догружаются из окна запроса, пока простой короче окна (1m — до ~20 ч, 1h — до 14 дней, 1d — до 30 дней);
  вставка задним числом в середину журнала запрещена — такой пропуск остаётся пропуском и виден в статусе;
- лимит диска: журнал больше PRIVATE_COLLECTOR_MAX_MB (512) или свободно меньше PRIVATE_COLLECTOR_MIN_FREE_MB (1024)
  — запись останавливается со статусом disk_limit;
- резервная копия журнала раз в сутки (SQLite backup API + integrity_check), хранится 7 последних;
- отдельное хранилище владельца: PRIVATE_FORWARD_DB_PATH (по умолчанию data/private/forward_journal.db),
  не общие базы приложения;
- оповещение владельцу при остановке сбора: только при PRIVATE_COLLECTOR_ALERTS=1, через бота проекта
  (TELEGRAM_BOT_TOKEN) на OWNER id; одно оповещение на смену состояния (не спам). Цен в оповещениях нет.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
TFS = {"1m": 60_000, "1h": 3_600_000, "1d": 86_400_000}
LOOKBACK = {"1m": 20 * 3_600_000, "1h": 14 * 86_400_000, "1d": 30 * 86_400_000}   # окно запроса за проход
EXIT_LOCKED = 75


def paths() -> dict:
    db = Path(os.environ.get("PRIVATE_FORWARD_DB_PATH") or ROOT / "data" / "private" / "forward_journal.db")
    return {"db": db, "lock": db.with_suffix(".lock"), "status": db.with_name("collector_status.json"),
            "backups": db.parent / "backups"}


class Lock:
    """Межпроцессный замок (fcntl на Linux, msvcrt на Windows). Держится всё время работы процесса."""

    def __init__(self, path: Path):
        self.path, self.f = path, None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a+")
        try:
            self.f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.f.truncate()
                self.f.write(str(os.getpid()))
                self.f.flush()
        except OSError:
            self.f.close()
            self.f = None
            return False
        return True

    def release(self) -> None:
        if self.f:
            self.f.close()
            self.f = None


def _rows(candles) -> list:
    return [[c.open_time, c.open, c.high, c.low, c.close, c.volume, c.open_time, c.quote_volume] for c in candles]


def disk_ok(db: Path) -> tuple[bool, str]:
    max_mb = float(os.environ.get("PRIVATE_COLLECTOR_MAX_MB", "512"))
    min_free = float(os.environ.get("PRIVATE_COLLECTOR_MIN_FREE_MB", "1024"))
    size = db.stat().st_size / 2 ** 20 if db.exists() else 0.0
    free = shutil.disk_usage(db.parent).free / 2 ** 20
    if size >= max_mb:
        return False, f"журнал {size:.0f} МБ ≥ лимита {max_mb:.0f} МБ"
    if free < min_free:
        return False, f"свободно {free:.0f} МБ < {min_free:.0f} МБ"
    return True, f"журнал {size:.1f} МБ, свободно {free:.0f} МБ"


def backup(db: Path, dest: Path, keep: int = 7, now: float | None = None) -> dict | None:
    """Раз в сутки: копия через SQLite backup API + integrity_check; хранить `keep` последних."""
    if not db.exists():
        return None
    now = time.time() if now is None else now
    dest.mkdir(parents=True, exist_ok=True)
    name = dest / f"forward-{time.strftime('%Y%m%d', time.gmtime(now))}.db"
    if name.exists():
        return {"file": name.name, "status": "exists"}
    src = sqlite3.connect(db)
    out = sqlite3.connect(name)
    try:
        src.backup(out)
        ok = out.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        out.close()
        src.close()
    if not ok:
        name.unlink(missing_ok=True)
        return {"file": name.name, "status": "integrity_failed"}
    old = sorted(dest.glob("forward-*.db"))
    for f in old[:-keep]:
        f.unlink(missing_ok=True)
    return {"file": name.name, "status": "ok"}


def gaps(journal, symbol: str, tf: str, now_ms: int, window_ms: int = 48 * 3_600_000) -> dict:
    step = TFS[tf]
    cs = journal.collection_start("gemini", "spot", symbol, tf)
    if cs is None:
        return {"started": False}
    lo = max(int(cs["first_open_time"]), now_ms - window_ms)
    lo -= lo % step
    hi = now_ms - now_ms % step                             # последняя закрытая свеча начинается в hi - step
    have = {r["open_time"] for r in journal._rows("gemini", "spot", symbol, tf, lo, hi)}
    missing = [t for t in range(lo, hi, step) if t not in have]
    return {"started": True, "collection_started_at": cs["started_at"], "expected_48h": (hi - lo) // step,
            "missing_48h": len(missing), "first_missing": missing[:5]}


async def collect_once(owner: int, *, fetch=None, now_ms: int | None = None) -> dict:
    from backtest_engine.prospective import CandleJournal
    from market_data import source_policy
    p = paths()
    p["db"].parent.mkdir(parents=True, exist_ok=True)
    ok, disk = disk_ok(p["db"])
    res: dict = {"ts": time.time(), "disk": disk, "series": {}, "ok": False}
    if not ok:
        res["status"] = "disk_limit"
        return res
    journal = CandleJournal(type("S", (), {"path": p["db"]})())
    svc = None
    if fetch is None:
        from market_data.private import PrivateMarketData
        from market_data.adapters.gemini import GeminiAdapter
        svc = PrivateMarketData({"gemini": GeminiAdapter()})

        async def fetch(sym, tf, start, end):                     # noqa: E306
            return await svc.research_candles(owner, "gemini", "spot", sym, tf, start, end)
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    n_ok = 0
    try:
        with source_policy.owner_scope(owner):
            for sym in SYMBOLS:
                for tf in TFS:
                    key = f"{sym}:{tf}"
                    try:
                        rows = await fetch(sym, tf, now - LOOKBACK[tf], now)
                        r = journal.append(source="gemini", market="spot", symbol=sym, tf=tf,
                                           candles=_rows([c for c in rows if c.closed]), now_ms=now,
                                           collector="scripts/private_collector.py")
                        res["series"][key] = {"received": len(rows), **{k: r[k] for k in ("added", "duplicates",
                                                                                          "conflicts")},
                                              **gaps(journal, sym, tf, now)}
                        n_ok += 1
                    except Exception as e:  # noqa: BLE001 — ряд с ошибкой не останавливает остальные
                        res["series"][key] = {"error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        if svc is not None:
            await svc.aclose()
    res["ok"] = n_ok == len(SYMBOLS) * len(TFS)
    res["status"] = "ok" if res["ok"] else ("partial" if n_ok else "source_unavailable")
    res["backup"] = backup(p["db"], p["backups"])
    return res


def write_status(res: dict) -> dict:
    p = paths()
    prev = read_status()
    fails = 0 if res.get("ok") else int(prev.get("consecutive_failures", 0)) + 1
    st = {**res, "consecutive_failures": fails,
          "last_success": res["ts"] if res.get("ok") else prev.get("last_success"),
          "alert_state": prev.get("alert_state", "ok")}
    tmp = p["status"].with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=True, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, p["status"])
    return st


def read_status() -> dict:
    try:
        return json.loads(paths()["status"].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def send_alert(owner: int, text: str) -> bool:
    """Оповещение владельцу через бота проекта. Только при PRIVATE_COLLECTOR_ALERTS=1. Цен в тексте нет."""
    if os.environ.get("PRIVATE_COLLECTOR_ALERTS") != "1":
        return False
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        return False
    import urllib.parse
    import urllib.request
    data = urllib.parse.urlencode({"chat_id": str(owner), "text": text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10) as r:
            return r.status == 200
    except OSError:
        return False


def check(owner: int, *, stale_min: float | None = None, now: float | None = None, sender=send_alert) -> dict:
    """Сторож: сбор остановился (нет успешного прохода дольше stale_min) — одно оповещение на смену состояния."""
    stale_min = float(os.environ.get("PRIVATE_COLLECTOR_STALE_MIN", "20")) if stale_min is None else stale_min
    now = time.time() if now is None else now
    st = read_status()
    last = st.get("last_success")
    stopped = last is None or now - float(last) > stale_min * 60
    state = "stopped" if stopped else "ok"
    sent = False
    if state != st.get("alert_state", "ok"):
        msg = ("CryptoPilot: сбор данных Gemini остановлен — нет успешного прохода "
               f"{'никогда' if last is None else f'{(now - float(last)) / 60:.0f} мин'}. Статус: {st.get('status')}."
               if stopped else "CryptoPilot: сбор данных Gemini восстановлен.")
        sent = sender(owner, msg)
        st["alert_state"] = state
        p = paths()
        if p["status"].parent.exists():
            p["status"].write_text(json.dumps(st, ensure_ascii=True, indent=1, default=str), encoding="utf-8")
    return {"state": state, "alert_sent": sent, "last_success": last}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", type=int, required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--every-min", type=float)
    g.add_argument("--check", action="store_true")
    g.add_argument("--status", action="store_true")
    a = ap.parse_args()
    from market_data import source_policy
    if not source_policy.owner_scope_allowed(a.owner):          # до создания файлов и сети
        print(json.dumps({"error": "owner id is not in OWNER_TELEGRAM_IDS"}))
        return 2
    if a.status:
        print(json.dumps(read_status(), ensure_ascii=True, indent=1))
        return 0
    if a.check:
        print(json.dumps(check(a.owner), ensure_ascii=True))
        return 0
    lock = Lock(paths()["lock"])
    if not lock.acquire():
        print(json.dumps({"status": "already_running"}))
        return EXIT_LOCKED
    try:
        while True:
            st = write_status(asyncio.run(collect_once(a.owner)))
            print(json.dumps({k: st.get(k) for k in ("status", "disk", "consecutive_failures")}, ensure_ascii=True))
            if a.once:
                return 0 if st["ok"] else 1
            time.sleep(max(60.0, a.every_min * 60))
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
