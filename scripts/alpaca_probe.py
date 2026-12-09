"""Проверка ключей Alpaca Paper и бесплатных данных IEX — только чтение, никаких заявок.

Ключи владелец кладёт сам в личный файл вне git (по умолчанию ~/cp-private/alpaca.env):

    ALPACA_API_KEY_ID=...
    ALPACA_API_SECRET_KEY=...

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/alpaca_probe.py [--env-file PATH]

В консоль — только счётчики, статус счёта (без номера), спреды и возраст котировок. Сырые данные — в
~/cp-private/alpaca (вне git).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.alpaca.data import INSTRUMENTS, AlpacaData  # noqa: E402
from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError, AlpacaNotConfigured, keys_from_env  # noqa: E402
from brokers.alpaca.paper import _money  # noqa: E402
from brokers.alpaca.data import PAPER_BASE  # noqa: E402


def default_env_file() -> Path:
    """alpaca.env; Проводник Windows по умолчанию прячет расширение, поэтому принимается и alpaca.env.txt."""
    base = Path.home() / "cp-private"
    return base / "alpaca.env" if (base / "alpaca.env").exists() or not (base / "alpaca.env.txt").exists()         else base / "alpaca.env.txt"


def read_env_file(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main() -> int:
    for st in (sys.stdout, sys.stderr):                  # консоль Windows может быть не UTF-8
        if hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default=str(default_env_file()))
    ap.add_argument("--out", default=str(Path.home() / "cp-private" / "alpaca"))
    a = ap.parse_args()
    import os
    env = {**os.environ, **read_env_file(Path(a.env_file))}
    try:
        key, secret = keys_from_env(env)
    except AlpacaNotConfigured as e:
        print(f"[x] {e}\n    Создайте файл {a.env_file} с двумя строками (см. docs/MT5_ALPACA_OWNER_SETUP.md).")
        return 2
    h = AlpacaHTTP(key, secret)
    d = AlpacaData(h)
    try:
        acc = _money(h.call("GET", f"{PAPER_BASE}/v2/account"))
    except AlpacaHTTPError as e:
        print(f"[x] paper-счёт: {e} (ключи от paper-счёта? live-ключи сюда не подходят)")
        return 3
    except AlpacaNetworkError as e:
        print(f"[x] нет связи с Alpaca: {e}")
        return 4
    print(f"Paper-счёт: статус {acc.get('status')}, {acc.get('currency')}, средства {acc.get('equity'):,.0f}, "
          f"торговля заблокирована: {bool(acc.get('trading_blocked'))}")
    reg = d.registry()
    ok = [r for r in reg if "error" not in r]
    print(f"Реестр: {len(ok)}/{len(reg)} инструментов; ETF: {[r['symbol'] for r in ok if r['is_etf']]}")
    syms = list(INSTRUMENTS)
    quotes = d.latest_quotes(syms)
    now = int(time.time())
    for s in syms:
        q = quotes.get(s)
        print(f"  {s:5} {q.nature if q else '-':15} спред {round(q.spread_bps, 1) if q and q.spread_bps else '-'} б.п.,"
              f" возраст {round(q.age_s(), 0) if q else '-'} с")
    bars = d.bars(syms, "1d", now - 40 * 86400, now)
    counts = {s: len(v) for s, v in bars["bars"].items()}
    print(f"Дневные свечи IEX за 40 дней: {counts}")
    print(f"Примечание: {bars['note']}")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (out / f"probe-{stamp}.json").write_text(json.dumps({"registry": reg, "quotes": {k: v.to_dict() for k, v in
                                                                                     quotes.items()},
                                                         "bar_counts": counts}, ensure_ascii=False, indent=1,
                                                        default=str), encoding="utf-8")
    print(f"Сохранено (вне git): {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
