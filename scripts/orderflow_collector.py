"""Запуск сборщика Order Flow Gemini (ПК владельца). Один экземпляр (файл-замок), личный режим владельца.

    python scripts/orderflow_collector.py                 # бессрочно
    python scripts/orderflow_collector.py --duration 300  # проверочный прогон
    python scripts/orderflow_collector.py --status        # вывести status.json

Данные: ~/cp-private/orderflow/ (ORDERFLOW_DIR). owner.env — id владельца (не печатается).
Перед стартом проверяются права Source Policy gemini/spot: collect, private_store, private_research;
если хотя бы одно не разрешено — сборщик не запускается (код 3). Никаких заявок и торговых ключей.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import msvcrt
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = Path(os.environ.get("ORDERFLOW_DIR", Path.home() / "cp-private" / "orderflow"))
PURPOSES = ("collect", "private_store", "private_research")


def _owner_env() -> None:
    for f in (DATA / "owner.env", Path.home() / "cp-private" / "crypto-shadow" / "owner.env"):
        if os.environ.get("OWNER_TELEGRAM_IDS") or not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "OWNER_TELEGRAM_IDS" and v.strip():
                os.environ["OWNER_TELEGRAM_IDS"] = v.strip()


def _lock():
    DATA.mkdir(parents=True, exist_ok=True)
    fh = open(DATA / "collector.lock", "a+")
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return None
    return fh


async def main(duration: float | None, depth_speed: str) -> int:
    _owner_env()
    from core import roles
    from market_data import source_policy as sp
    from market_data.adapters.gemini import GeminiAdapter
    from orderflow.collector import Collector

    owners = sorted(roles.owner_ids())
    if not owners:
        print("нет OWNER_TELEGRAM_IDS — личный режим недоступен, сборщик не запущен")
        return 2
    with sp.owner_scope(owners[0]):
        for p in PURPOSES:
            ok, why = sp.decision("gemini", p, "spot")
            if not ok:
                print(f"Source Policy запрещает «{p}»: {why} — сборщик не запущен")
                return 3
        rest = GeminiAdapter().t
        col = Collector(DATA, rest=rest, depth_speed=depth_speed)
        try:
            fatal = await col.run(duration)
        finally:
            await rest.aclose()
    print(json.dumps({"fatal": fatal, "counters": col.counters}, ensure_ascii=True))
    return 4 if fatal else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float)
    ap.add_argument("--depth-speed", default="1s", choices=("1s", "100ms"))
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if a.status:
        print((DATA / "status.json").read_text(encoding="utf-8"))
        raise SystemExit(0)
    lk = _lock()
    if lk is None:
        print("сборщик уже работает (замок занят)")
        raise SystemExit(0)
    raise SystemExit(asyncio.run(main(a.duration, a.depth_speed)))
