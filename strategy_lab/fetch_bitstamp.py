"""Публичные свечи Bitstamp → data/{SYM}_{tf}.json, строки [open_ms, o, h, l, c, v]."""
import json, sys, time, urllib.request, pathlib
OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "liq") / "data"
OUT.mkdir(parents=True, exist_ok=True)
STEP = {"15m": 900, "4h": 14400, "1d": 86400}
START, END = 1546300800, int(time.time())
for sym in ("btcusd", "ethusd", "solusd", "xrpusd"):
    for tf, st in STEP.items():
        f = OUT / f"{sym[:3].upper()}_{tf}.json"
        if f.exists():
            continue
        rows, t = {}, START
        while t < END:
            url = f"https://www.bitstamp.net/api/v2/ohlc/{sym}/?step={st}&limit=1000&start={t}"
            for k in range(5):
                try:
                    d = json.load(urllib.request.urlopen(url, timeout=60)); break
                except Exception as e:
                    print("повтор", sym, tf, e, flush=True); time.sleep(5 * (k + 1))
            else:
                raise SystemExit("нет данных")
            got = d["data"]["ohlc"]
            for b in got:
                rows[int(b["timestamp"]) * 1000] = [int(b["timestamp"]) * 1000, float(b["open"]), float(b["high"]), float(b["low"]), float(b["close"]), float(b["volume"])]
            t = (int(got[-1]["timestamp"]) + st) if got else t + 1000 * st
            time.sleep(0.25)
        out = [rows[k] for k in sorted(rows)]
        f.write_text(json.dumps(out)); print(sym, tf, len(out), flush=True)
