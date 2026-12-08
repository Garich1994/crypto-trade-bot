"""Исследовательский пакет дневных свечей для сервера: из локального хранилища истории копируются только дневные
спот-свечи источника, у которого Source Policy разрешает хранение и исследование (по умолчанию Binance).

    python scripts/export_research_daily.py --src data/market_data.db --out research_daily.db

Пакет — обычное хранилище `HistoryStore` (та же схема), поэтому на сервере его читает `LocalHistoryDaily`
(переменная MDE_DB_PATH). Цены не показываются: вид использования только research (display/reference выключены).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from market_data import source_policy  # noqa: E402
from market_data.history import HistoryStore  # noqa: E402


def export(src: str, out: str, *, source: str = "binance", tf: str = "1d") -> dict:
    for purpose in ("store", "research"):
        source_policy.check(source, purpose, "spot")
    if Path(out).exists():
        raise FileExistsError(f"{out} уже существует — пакет не перезаписывается")
    a, b = HistoryStore(src), HistoryStore(out)
    total, per = 0, {}
    for sym in a.symbols(source, "spot", tf):
        rows = [c for c in a.query(source, "spot", sym, tf) if c.closed]
        if rows:
            b.write(rows, source_version="export_research_daily")
            per[sym] = len(rows)
            total += len(rows)
    return {"out": out, "source": source, "tf": tf, "symbols": len(per), "candles": total,
            "size_mb": round(b.size_mb(), 2)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    print(json.dumps(export(a.src, a.out), ensure_ascii=True))
