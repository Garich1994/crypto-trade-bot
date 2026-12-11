"""Цикл Crypto Shadow: закрытые D1-свечи Gemini → хранилище → пересчёт журнала виртуальных сделок → отчёт.

Запуск (ПК владельца, ежечасно в :20 — идемпотентно, не зависит от перехода на летнее время):  python scripts/crypto_shadow_cycle.py
Никаких заявок и ключей. Источник проверяется Source Policy (личный режим владельца: collect, private_store,
private_reference). Личные данные: ~/cp-private/crypto-shadow/ (owner.env — id владельца, не печатается).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PRIVATE = Path(os.environ.get("CRYPTO_SHADOW_DIR", Path.home() / "cp-private" / "crypto-shadow"))


def _owner_env() -> None:
    f = PRIVATE / "owner.env"
    if not os.environ.get("OWNER_TELEGRAM_IDS") and f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "OWNER_TELEGRAM_IDS" and v.strip():
                os.environ["OWNER_TELEGRAM_IDS"] = v.strip()


async def fetch(adapter, symbol: str) -> list[dict]:
    rows = await adapter.candles("spot", symbol, "1d", limit=1000)
    return [{"t": c.open_time, "o": c.open, "h": c.high, "l": c.low, "c": c.close, "v": c.volume}
            for c in rows if c.closed]


async def main() -> int:
    _owner_env()
    from core import roles
    from market_data import source_policy as sp
    from market_data.adapters.gemini import GeminiAdapter
    from strategy_lab import crypto_shadow as cs

    owners = sorted(roles.owner_ids())
    if not owners:
        print("нет OWNER_TELEGRAM_IDS (личный режим недоступен) — цикл не выполнен")
        return 2
    now = int(time.time() * 1000)
    con = cs.connect(PRIVATE / "shadow.db")
    new = conf = 0
    errors = []
    with sp.owner_scope(owners[0]):
        for purpose in ("collect", "private_store", "private_reference"):
            ok, why = sp.decision("gemini", purpose, "spot")
            if not ok:
                print(f"Source Policy: {why}")
                return 3
        ad = GeminiAdapter()
        try:
            with sp.purpose("collect"):
                for s in cs.SYMBOLS:
                    try:
                        n, c = cs.store_bars(con, "gemini", s, await fetch(ad, s), now)
                        new, conf = new + n, conf + c
                    except Exception as e:  # noqa: BLE001 — один символ не останавливает цикл
                        errors.append(f"{s}: {type(e).__name__}: {str(e)[:120]}")
        finally:
            await ad.t.aclose()
        rep = cs.journal(con, "gemini", now_ms=now)
        cs.record_observed(con, rep["trades"], now)
        rep["reconcile"] = cs.reconcile(con, rep["trades"])
    con.execute("insert into runs values(?,?,?,?,?)", (now, rep["code_hash"], new, conf, "; ".join(errors)))
    con.commit()
    rep.update(generated_at=now, new_bars=new, conflicts=conf, errors=errors)
    out = PRIVATE / "crypto-shadow.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)
    print(json.dumps({"version": rep["version"], "new_bars": new, "conflicts": conf, "errors": errors,
                      "stale": [s for s, v in rep["stale"].items() if v],
                      "vanished": len(rep["reconcile"]["vanished"]),
                      "rules": {k: {x: v[x] for x in ("closed", "open", "pending", "data_gap", "sum_r", "status")}
                                for k, v in rep["rules"].items()}}, ensure_ascii=True))
    return 1 if errors or any(rep["stale"].values()) or rep["reconcile"]["vanished"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
