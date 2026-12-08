"""Проверка миграций и отката на КОПИИ базы (Phase 07.1).

    python scripts/migration_check.py --db DIR/journal.db --code CHECKOUT [--schema prod_schema.sql] [--seed]

- `--schema` создаёт базу по DDL production (только структура, без данных пользователей) и `--seed` кладёт
  синтетические строки (условные пользователи 9001/9002), чтобы проверить сохранность данных.
- Затем в отдельном процессе запускается приложение из каталога CHECKOUT (create_app на 127.0.0.1) с
  CRYPTOPILOT_DB_PATH = копия и всеми путями данных Phase 03–07 во временном каталоге рядом с копией.
- Печатает JSON: таблицы до/после, новые таблицы и столбцы, хеши строк существующих таблиц (данные не должны
  измениться), ответы /healthz и личного эндпоинта, файлы баз, созданные этим кодом.
Боевые секреты, сеть к биржам и production-база не используются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile

CHILD = r'''
import asyncio, hashlib, hmac, json, os, sys, time
from urllib.parse import urlencode
sys.path.insert(0, os.getcwd())
os.environ["BOT_TOKEN"] = "123456:TEST_TOKEN_FOR_MIGRATION_CHECK_ONLY_xxxxxxxx"
def sign(uid):
    f = {"auth_date": str(int(time.time())), "query_id": "AAEtest",
         "user": json.dumps({"id": uid, "first_name": "T"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={f[k]}" for k in sorted(f))
    secret = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
    f["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(f)
async def main():
    from aiohttp.test_utils import TestClient, TestServer
    from miniapp import server
    server.AUTO_REFRESH = False
    c = TestClient(TestServer(server.create_app(), host="127.0.0.1"))
    await c.start_server()
    out = {}
    try:
        r = await c.get("/healthz"); out["healthz"] = r.status
        r = await c.post("/api/auth/webapp", json={"init_data": sign(9001)}, headers={"X-CP-Request": "1"})
        out["login"] = r.status
        tok = (await r.json()).get("token")
        c.session.cookie_jar.clear()
        h = {"Authorization": f"Bearer {tok}"}
        r = await c.get("/api/me/paper", headers=h); out["me_paper"] = r.status
        body = await r.json(); out["paper_balance_seen"] = (body.get("portfolio") or {}).get("balance")
        r = await c.get("/api/me/journal", headers=h); out["me_journal"] = r.status
        r = await c.get("/api/agents"); out["corp_agents"] = r.status
        # Strategy Lab (Phase 04, Phase 07.3): обычный пользователь — 403, владелец (9002) — 200;
        # в коде без лаборатории — 404.
        r = await c.get("/api/lab/overview", headers=h); out["lab_as_user"] = r.status
        r = await c.post("/api/auth/webapp", json={"init_data": sign(9002)}, headers={"X-CP-Request": "1"})
        otok = (await r.json()).get("token")
        c.session.cookie_jar.clear()
        r = await c.get("/api/lab/overview", headers={"Authorization": f"Bearer {otok}"})
        out["lab_as_owner"] = r.status
        if r.status == 200:
            out["lab_strategies"] = len((await r.json()).get("strategies") or [])
    finally:
        await c.close()
    print("CHILD_JSON " + json.dumps(out, default=str))
asyncio.run(main())
'''


def tables(path: str) -> dict:
    con = sqlite3.connect(path)
    out = {}
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                               "ORDER BY name"):
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')]
        rows = con.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
        out[name] = {"cols": cols, "rows": len(rows),
                     "hash": hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()[:16]}
    con.close()
    return out


def seed(path: str) -> None:
    con = sqlite3.connect(path)
    now = "2026-12-07T20:00:00"
    con.execute("INSERT INTO paper_balance(user_id, balance_usdt, updated_at) VALUES (9001, 9876.5, ?)", (now,))
    con.execute("INSERT INTO paper_balance(user_id, balance_usdt, updated_at) VALUES (9002, 10000, ?)", (now,))
    con.execute("INSERT INTO trades(user_id, symbol, side, entry, stop, take, qty, status, opened_at, source) "
                "VALUES (9001, 'BTCUSDT', 'long', 80000, 79000, 82000, 0.01, 'open', ?, 'manual')", (now,))
    con.execute("INSERT INTO alerts(user_id, symbol, condition_type, threshold, direction, status, created_at) "
                "VALUES (9002, 'ETHUSDT', 'price_above', 4000, 'above', 'active', ?)", (now,))
    con.execute("INSERT INTO audit_log(ts, actor_id, role, channel, action, target, result) "
                "VALUES (?, 9001, 'user', 'web', 'seed', 'x', 'ok')", (now,))
    con.commit()
    con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--code", required=True)
    ap.add_argument("--schema")
    ap.add_argument("--seed", action="store_true")
    a = ap.parse_args()
    db = os.path.abspath(a.db)
    side = os.path.join(os.path.dirname(db), "side")
    os.makedirs(side, exist_ok=True)
    if a.schema:
        con = sqlite3.connect(db)
        con.executescript(open(a.schema, encoding="utf-8").read())
        con.close()
    if a.seed:
        seed(db)
    before = tables(db)
    code_data = os.path.join(a.code, "data")
    data_before = set(os.listdir(code_data)) if os.path.isdir(code_data) else set()
    env = {**os.environ, "CRYPTOPILOT_DB_PATH": db, "CRYPTOPILOT_NO_DOTENV": "1", "PYTHONIOENCODING": "utf-8",
           "OWNER_TELEGRAM_IDS": "9002",                       # условный владелец синтетических данных
           "MDE_DB_PATH": os.path.join(side, "market_data.db"), "LAB_DB_PATH": os.path.join(side, "strategy_lab.db"),
           "BACKTEST_DB_PATH": os.path.join(side, "backtests.db"), "MI_DB_PATH": os.path.join(side, "market_intel.db"),
           "CORP_DATA_DIR": os.path.join(side, "corp"), "CORP_API_ENABLED": os.environ.get("CORP_API_ENABLED", "")}
    p = subprocess.run([sys.executable, "-c", CHILD], cwd=a.code, env=env, capture_output=True, text=True,
                       encoding="utf-8", timeout=180)
    child = next((json.loads(line[11:]) for line in p.stdout.splitlines() if line.startswith("CHILD_JSON ")),
                 {"error": (p.stderr or p.stdout)[-800:]})
    after = tables(db)
    data_after = set(os.listdir(code_data)) if os.path.isdir(code_data) else set()
    res = {"code": a.code, "child": child,
           "new_tables": sorted(set(after) - set(before)),
           "new_columns": {t: sorted(set(after[t]["cols"]) - set(before[t]["cols"])) for t in before
                           if t in after and set(after[t]["cols"]) - set(before[t]["cols"])},
           "dropped_tables": sorted(set(before) - set(after)),
           "existing_data_changed": sorted(t for t in before if t in after and before[t]["hash"] != after[t]["hash"]
                                           and t not in ("audit_log", "auth_sessions", "metrics", "heartbeats")),
           "side_files": sorted(os.path.relpath(os.path.join(r, f), side) for r, _, fs in os.walk(side) for f in fs),
           "wrote_into_checkout_data": sorted(data_after - data_before)}
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if (child.get("healthz") == 200 and child.get("me_paper") == 200 and not res["dropped_tables"]
                 and child.get("lab_as_user") in (403, 404)               # лаборатория — не для обычных
                 and child.get("lab_as_owner") in (200, 404)
                 and not res["existing_data_changed"] and not res["wrote_into_checkout_data"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
