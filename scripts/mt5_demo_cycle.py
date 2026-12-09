"""Торговый отдел MT5 в цикле — на компьютере с терминалом владельца (brokers/mt5/desk.py).

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --once
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --loop 60 [--log PATH]

По умолчанию — режим наблюдения (observe): решения и кандидаты пишутся в журнал, заявки НЕ отправляются.
Исполнение на демо-счёте включает только владелец одной командой:
    scripts/mt5_trading.py activate-experimental
(полный номер счёта …986, подтверждение в терминале, расширенная техническая проверка). Ключи исполнения из файлов
окружения здесь не действуют — только решение владельца в журнале отдела. Реальных счетов и денег нет.

Автозапуск после входа в Windows и при сбое — задание Планировщика (`mt5_trading.py install-autostart`).
Один экземпляр (файл блокировки); терминал недоступен — повтор, цикл не завершается.
Каждые 5 минут — сводка результатов для платформы и 3D (brokers/mt5/sync.py), если настроена.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5 import activation as A  # noqa: E402
from brokers.mt5 import desk as D  # noqa: E402
from brokers.mt5 import risk_engine as RE  # noqa: E402
from brokers.mt5 import sync as SY  # noqa: E402
from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.demo_engine import DemoLimits, Ledger, MT5DemoEngine  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from scripts.mt5_trading import PRIVATE, paths  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

SYNC_EVERY_S = 300


class SingleInstance:
    """Блокировка файла: второй экземпляр цикла не запускается (иначе два процесса принимали бы решения)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("[x] цикл торгового отдела уже запущен (второй экземпляр не нужен)")


def log_to(path: str | None):
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f


def connect(c: MT5Client, once: bool) -> bool:
    delay = 30
    while True:
        try:
            c.connect()
            return True
        except MT5Unavailable as e:
            print(f"{time.strftime('%FT%TZ', time.gmtime())} [!] терминал недоступен: {e}", flush=True)
            if once:
                return False
            time.sleep(delay)
            delay = min(delay * 2, 600)


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", type=int, metavar="SEC", help="повторять каждые SEC секунд (≥ 30)")
    ap.add_argument("--log", default=None, help="писать вывод в файл (для автозапуска)")
    a = ap.parse_args()
    log_to(a.log)
    P = paths(os.environ)
    _lock = SingleInstance(P["data"] / "mt5_desk.lock")  # noqa: F841 — держится до завершения процесса
    store = D.DeskStore(P["desk"])
    c = MT5Client()
    if not connect(c, a.once):
        return 2
    last_sync = 0.0
    sync_cfg = SY.load_cfg(PRIVATE / "mt5" / "sync.env")
    while True:
        env = A.executor_env(store, dict(os.environ))          # решение владельца перечитывается на каждом шаге
        # Risk Engine v2 — только если владелец включил его командой activate-risk-v2 (настройка читается каждый шаг)
        v2 = store.setting("risk_engine", "v1") == "v2"
        eng = MT5DemoEngine(c, Ledger(P["ledger"]), KillSwitch(P["ks"]), env=env,
                            limits=DemoLimits.v2() if v2 else DemoLimits.owner(env))
        desk = D.TradingDesk(c, eng, Registry(P["lab"]), store, env=env,
                             forward_stats=D.forward_stats_from(P["forward"]), status_path=P["status"],
                             risk_book=RE.RiskBook(P["risk"], RE.RiskConfig()) if v2 else None)
        rep = None
        try:
            rep = desk.step()
            brief = {k: rep.get(k) for k in ("ts_utc", "mode", "idle_reason", "stopped")}
            brief.update(rep.get("director") or {}, errors=rep["errors"][:3])
            print(json.dumps(brief, ensure_ascii=False), flush=True)
        except MT5Unavailable as e:
            store.error(None, "terminal", f"терминал недоступен: {e}")
            print(f"[!] терминал недоступен: {e} — переподключение", flush=True)
            if not a.once:
                connect(c, False)
                try:
                    eng.recover()
                except Exception as e2:  # noqa: BLE001
                    store.error(None, "recover", f"{type(e2).__name__}: {e2}")
        except Exception as e:  # noqa: BLE001 — ошибка шага записывается, цикл продолжается (позиции под SL/TP)
            store.error(None, "step", f"{type(e).__name__}: {e}")
            print(f"[!] ошибка шага: {type(e).__name__}: {e}", flush=True)
        finally:
            eng.ledger.close()
        if time.time() - last_sync >= SYNC_EVERY_S or a.once:
            try:
                st = rep or (json.loads(P["status"].read_text(encoding="utf-8")) if P["status"].exists() else None)
                res = SY.push(SY.export(PRIVATE / "mt5", store, st,
                                        connection={"status": "connected", "server": (st or {}).get("account", {})
                                                    .get("server")}), sync_cfg)
                if res["status"] == "error":
                    store.error(None, "sync", json.dumps(res, ensure_ascii=False))
            except Exception as e:  # noqa: BLE001
                store.error(None, "sync", f"{type(e).__name__}: {e}")
            last_sync = time.time()
        if a.once:
            break
        time.sleep(max(30, a.loop))
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
