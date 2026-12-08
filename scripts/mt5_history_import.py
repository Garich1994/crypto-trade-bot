"""Импорт и обновление истории MT5 приоритетных инструментов (M1…W1) в личное хранилище + проверка качества.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_history_import.py [--symbols EURUSD,XAUUSD] [--tfs 1h,1d]

Только чтение у терминала; торговых операций нет. Хранилище: ~/cp-private/mt5/history.db (вне git).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.history import PRIORITY, TFS, MT5History  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(PRIORITY))
    ap.add_argument("--tfs", default=",".join(TFS))
    a = ap.parse_args()
    c = MT5Client()
    try:
        st = c.connect()
    except MT5Unavailable as e:
        print(f"[x] {e}")
        return 2
    if st.get("account", {}).get("mode") != "demo":
        print("[!] счёт не демонстрационный — остановлено")
        return 3
    h = MT5History()
    cat = {s["name"]: s for s in c.catalog()}
    t0 = time.time()
    for sym in a.symbols.split(","):
        if sym not in cat:
            print(json.dumps({"symbol": sym, "status": "нет на сервере"}, ensure_ascii=False))
            continue
        h.save_spec(cat[sym])
        for tf in a.tfs.split(","):
            r = h.import_series(c, sym, tf)
            q = h.check(sym, tf)
            print(json.dumps({**{k: r[k] for k in ("symbol", "tf", "new", "stored", "first", "last", "conflicts",
                                                    "rejected", "status")},
                              "quality": q.get("status"), "gaps": q.get("gaps"), "spikes": q.get("range_spikes"),
                              "jumps": q.get("price_jumps"), "tz_uncertain": q.get("tz_uncertain")},
                             ensure_ascii=False), flush=True)
    print(f"Готово за {time.time() - t0:.0f} с; размер хранилища {h.size_mb():.0f} МБ; файл {h.path}")
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
