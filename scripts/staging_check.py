"""Проверки Phase 03 в staging-контейнере (Phase 07.2). Запускается ВНУТРИ staging-контейнера:

    docker compose -p cpstaging exec -T app python - < scripts/staging_check.py

Работает только при CP_STAGING=1 — на production не запускается. Ходит на http://127.0.0.1:8080 и читает
КОПИЮ базы. Записи в копию: сессии входа, одна отклонённая попытка открыть позицию, аудит. Идентификаторы
пользователей и токены не печатаются (только счётчики и короткие хэши).

Проверки:
 1. Существующие позиции и балансы реальных пользователей (из копии) отдаются API без изменений.
 2. Изоляция: чужие данные — 403, без входа — 401.
 3. Нет разрешённой котировки → новая позиция отклоняется (409 DATA_UNAVAILABLE), баланс и позиции не меняются,
    отказ записан Safety Engine.
 4. Рыночные эндпоинты → 451 policy_disabled без чисел-цен в ответе (нет выдуманных данных).
 5. MDE: какие адаптеры созданы и почему пропущены; разрешённые хосты Binance — только публичное зеркало;
    USDT-M (fapi) и api.binance.com не разрешены; прокси не настроен (нет обхода региональных ограничений).
 6. Telegram: в staging нет polling-процесса (PID 1 — staging_app), пульса polling нет.
 7. Режим брокера paper, killswitch не изменился, реальная торговля выключена.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8080"
W = {"X-CP-Request": "1"}
_results: list[tuple[str, str, str]] = []
PRICE_KEYS = {"price", "close", "open", "high", "low", "last", "last_price", "mark", "bid", "ask", "vwap"}


def report(status: str, name: str, detail: str = "") -> None:
    _results.append((status, name, detail))
    print({"OK": "[OK]  ", "WARN": "[WARN]", "FAIL": "[FAIL]"}[status] + f" {name}" + (f" — {detail}" if detail else ""),
          flush=True)


def http(method: str, path: str, *, headers=None, body=None, timeout: float = 20):
    data = None if body is None else json.dumps(body).encode()
    h = dict(headers or {})
    if body is not None:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, st = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, st = e.read(), e.code
    try:
        return st, json.loads(raw.decode() or "null")
    except ValueError:
        return st, raw.decode(errors="replace")[:200]


def sign(token: str, uid: int) -> str:
    fields = {"auth_date": str(int(time.time())), "query_id": "AAstaging",
              "user": json.dumps({"id": uid, "first_name": "Staging"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


def tag(uid: int) -> str:
    return "u_" + hashlib.sha256(str(uid).encode()).hexdigest()[:8]


def login(uid: int) -> dict:
    from core.config import require_bot_token
    st, d = http("POST", "/api/auth/webapp", headers=W, body={"init_data": sign(require_bot_token(), uid)})
    if st != 200 or not isinstance(d, dict) or not d.get("token"):
        raise RuntimeError(f"вход {tag(uid)}: статус {st}")
    return {"Authorization": f"Bearer {d['token']}"}


def db_state(con, uid: int) -> dict:
    bal = con.execute("SELECT balance_usdt FROM paper_balance WHERE user_id=?", (uid,)).fetchone()
    pos = con.execute("SELECT id, symbol, side, entry_price, qty FROM paper_positions WHERE user_id=? AND "
                      "status='open' ORDER BY id", (uid,)).fetchall()
    return {"balance": None if bal is None else round(bal[0], 6),
            "positions": [(r[0], r[1], r[2], round(r[3], 8), round(r[4], 10)) for r in pos]}


def rejections(con, uid: int) -> int:
    try:
        return con.execute("SELECT COUNT(*) FROM safety_rejections WHERE user_id=?", (uid,)).fetchone()[0]
    except sqlite3.OperationalError:  # таблицы ещё нет — отказов не было
        return 0


def numbers_under_price_keys(obj, path="") -> list[str]:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in PRICE_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool):
                out.append(f"{path}.{k}")
            out += numbers_under_price_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        if obj and all(isinstance(x, list) and x and all(isinstance(y, (int, float)) for y in x) for x in obj[:3]):
            out.append(f"{path}[] (ряды чисел)")
        for i, v in enumerate(obj[:20]):
            out += numbers_under_price_keys(v, f"{path}[{i}]")
    return out


AUTOPILOT_JOBS = {"market_review", "trading_research", "paper_exits", "news_scan", "director_review",
                  "global_markets", "onchain_review", "signal_desk", "market_scan", "alpaca_scan", "trend_r4"}
CHART_STATUSES = {"LONG SETUP", "SHORT SETUP", "WAIT", "NO DATA", "BLOCKED BY RISK", "BLOCKED BY COSTS"}


def check_chart_analysis(own: dict, other_uid: int) -> None:
    """Chart Analysis: только владелец; анализ 5 монет по ТФ, журнал, историческая проверка, выключатель."""
    q = "/api/owner/analysis?symbol=BTC&tf=15m"
    st, _ = http("GET", q)
    report("OK" if st == 401 else "FAIL", "Chart Analysis без входа закрыт", f"{st}")
    try:
        oth = login(other_uid)
        st, _ = http("GET", q, headers=oth)
        report("OK" if st == 403 else "FAIL", "Chart Analysis не владельцу закрыт", f"{st}")
        st, _ = http("POST", "/api/owner/analysis/auto-exec", headers={**oth, **W}, body={"enabled": False})
        report("OK" if st == 403 else "FAIL", "Выключатель автоисполнения не владельцу закрыт", f"{st}")
        http("POST", "/api/auth/logout", headers={**oth, **W}, body={})
    except Exception as exc:  # noqa: BLE001
        report("FAIL", "Вход не владельца (Chart Analysis)", str(exc)[:120])
    for sym, tf in (("BTC", "15m"), ("ETH", "1h"), ("SOL", "4h"), ("XRP", "1d"), ("DOGE", "5m")):
        st, a = http("GET", f"/api/owner/analysis?symbol={sym}&tf={tf}", headers=own, timeout=120)
        an = (a or {}).get("analysis") if isinstance(a, dict) else None
        ok = st == 200 and isinstance(an, dict) and an.get("status") in CHART_STATUSES \
            and (an.get("execution") or {}).get("allowed") is False
        report("OK" if ok else "FAIL", f"Анализ {sym} · {tf.upper()}",
               f"{st}; статус {(an or {}).get('status')}; качество {((an or {}).get('quality') or {}).get('status')}")
    st, j = http("GET", "/api/owner/analysis/journal", headers=own)
    report("OK" if st == 200 and isinstance(j, dict) and "counts" in j and "setup_stats" in j else "FAIL",
           "Журнал решений и live forward", f"{st}; решений {((j or {}).get('counts') or {}).get('total')}")
    st, r = http("GET", "/api/owner/analysis/research", headers=own)
    rows = (((r or {}).get("research") or {}).get("results") or {}).get("table") if isinstance(r, dict) else None
    report("OK" if st == 200 and rows else "FAIL", "Историческая проверка стратегий", f"{st}; строк {len(rows or [])}")
    st, d = http("GET", "/api/owner/analysis/demo", headers=own)
    before = ((d or {}).get("auto_exec") or {}).get("enabled") if isinstance(d, dict) else None
    st1, _ = http("POST", "/api/owner/analysis/auto-exec", headers={**own, **W}, body={"enabled": not before})
    _, d1 = http("GET", "/api/owner/analysis/demo", headers=own)
    st2, _ = http("POST", "/api/owner/analysis/auto-exec", headers={**own, **W}, body={"enabled": bool(before)})
    _, d2 = http("GET", "/api/owner/analysis/demo", headers=own)
    flipped = ((d1 or {}).get("auto_exec") or {}).get("enabled") is (not before)
    back = ((d2 or {}).get("auto_exec") or {}).get("enabled") == before
    report("OK" if st == 200 and st1 == 200 and st2 == 200 and flipped and back else "FAIL",
           "Выключатель автоисполнения (переключение и возврат)",
           f"{st}/{st1}/{st2}; было {before}, переключено {flipped}, возвращено {back}")
    report("OK" if before is False else "WARN", "Автоисполнение при запуске выключено", f"было {before}")


def check_terminal(own: dict, other_uid: int) -> None:
    """Простой терминал: только владелец; экраны отвечают; лимиты выше Safety Engine не принимаются; автоторговля выключена."""
    gets = ("/api/owner/terminal/overview", "/api/owner/terminal/agents", "/api/owner/terminal/demo",
            "/api/owner/terminal/settings", "/api/owner/terminal/chart?symbol=ZEC&tf=4h")
    st, _ = http("GET", gets[0])
    report("OK" if st == 401 else "FAIL", "Терминал без входа закрыт", f"{st}")
    try:
        oth = login(other_uid)
        st, _ = http("GET", gets[0], headers=oth)
        st2, _ = http("POST", "/api/owner/terminal/settings", headers={**oth, **W}, body={"usd": 100})
        report("OK" if st == 403 and st2 == 403 else "FAIL", "Терминал не владельцу закрыт", f"{st}/{st2}")
        http("POST", "/api/auth/logout", headers={**oth, **W}, body={})
    except Exception as exc:  # noqa: BLE001
        report("FAIL", "Вход не владельца (терминал)", str(exc)[:120])
    for g in gets:
        st, b = http("GET", g, headers=own, timeout=120)
        report("OK" if st == 200 and isinstance(b, dict) and b.get("ok") else "FAIL", f"Терминал: {g.split('/')[-1]}", f"{st}")
    _, ov = http("GET", gets[0], headers=own)
    ov = ov if isinstance(ov, dict) else {}
    report("OK" if ov.get("total") == 71 else "FAIL", "Терминал: монет Gemini в обходе", f"{ov.get('total')}; разобрано {ov.get('scanned_this_hour')}")
    report("OK" if (ov.get("auto_exec") or {}).get("enabled") is False else "WARN", "Терминал: автоторговля при запуске выключена",
           f"{(ov.get('auto_exec') or {}).get('enabled')}")
    _, c = http("GET", gets[4], headers=own, timeout=120)
    rows = (c or {}).get("rows") if isinstance(c, dict) else None
    report("OK" if rows else "FAIL", "Терминал: график ZEC 4H", f"свечей {len(rows or [])}")
    st, e = http("POST", "/api/owner/terminal/settings", headers={**own, **W}, body={"max_open": 99})
    report("OK" if st == 400 else "FAIL", "Терминал: лимит выше Safety Engine не принимается", f"{st}")
    check_alpaca_venue(own)
    check_trend_r4(own)


def check_alpaca_venue(own: dict) -> None:
    """Вторая площадка (Alpaca Paper): экраны отвечают; без ключей в .env — честное «не настроено», не ошибка."""
    for g in ("/api/owner/terminal/overview?venue=alpaca", "/api/owner/terminal/agents?venue=alpaca",
              "/api/owner/terminal/demo?venue=alpaca"):
        st, b = http("GET", g, headers=own, timeout=120)
        report("OK" if st == 200 and isinstance(b, dict) and b.get("ok") else "FAIL",
               f"Терминал Alpaca: {g.split('/')[-1]}", f"{st}")
    _, ov = http("GET", "/api/owner/terminal/overview?venue=alpaca", headers=own)
    ov = ov if isinstance(ov, dict) else {}
    al = (ov.get("venues") or {}).get("alpaca") or {}
    report("OK" if ov.get("total") == 32 else "FAIL", "Терминал Alpaca: монет в списке", f"{ov.get('total')}")
    report("OK" if al.get("configured") else "WARN", "Терминал Alpaca: исполнение на paper-счёте",
           al.get("text") or "нет сведений")
    st, c = http("GET", "/api/owner/terminal/chart?symbol=BTC&tf=4h&venue=alpaca", headers=own, timeout=180)
    rows = (c or {}).get("rows") if isinstance(c, dict) else None
    report("OK" if st == 200 and rows else "FAIL", "Терминал Alpaca: график BTC 4H", f"{st}; свечей {len(rows or [])}")
    st, _ = http("GET", "/api/owner/terminal/overview?venue=binance", headers=own)
    report("OK" if st == 400 else "FAIL", "Терминал: неизвестная площадка отклоняется", f"{st}")


R4_HYPOTHESIS = "гипотеза после исследования R3; оценка не раньше 2027-06-14; не доказанная стратегия"


def check_trend_r4(own: dict) -> None:
    """Проверка вперёд R4 (тренд BTC/ETH): карточка на «Демосчёте» обеих площадок. С выключенной автоторговлей —
    видно состояние и доходность за 28 дней, позиции правилом не открываются (Alpaca без ключей — «не настроено»)."""
    for v in ("gemini", "alpaca"):
        st, b = http("GET", f"/api/owner/terminal/demo?venue={v}", headers=own, timeout=120)
        t = (b or {}).get("trend") if isinstance(b, dict) else None
        ok = st == 200 and isinstance(t, dict) and not t.get("error") and t.get("hypothesis") == R4_HYPOTHESIS \
            and len(t.get("coins") or []) == 2
        report("OK" if ok else "FAIL", f"R4 {v}: карточка проверки вперёд", f"{st}; {(t or {}).get('error') or ''}")
        if not ok:
            continue
        coins = "; ".join(f"{c['coin']}: {c['state']}, 28 дн. "
                          + ("—" if c.get("ret28") is None else f"{c['ret28'] * 100:+.2f}%") for c in t["coins"])
        report("OK" if t.get("configured") else "WARN", f"R4 {v}: состояние", (t.get("text") or coins)[:200])
        if not t.get("auto_exec"):
            opened = [d for d in t.get("decisions") or [] if d.get("action") == "open"]
            report("OK" if not opened else "WARN", f"R4 {v}: автоторговля выключена — правило позиций не открывает",
                   f"решений с открытием: {len(opened)}")


def check_corporation(non_owner_uids: list[int]) -> None:
    """Глобальный центр, 3D-финансы, реестр, автопилот, базы корпорации. Входы владельца — в КОПИИ базы."""
    if os.environ.get("CORP_API_ENABLED") != "1":
        report("WARN", "Корпорация владельца выключена (CORP_API_ENABLED≠1) — проверки корпорации пропущены")
        return
    owners = [int(x) for x in os.environ.get("OWNER_TELEGRAM_IDS", "").replace(" ", "").split(",") if x.isdigit()]
    if not owners:
        report("FAIL", "OWNER_TELEGRAM_IDS не задан — корпорация без владельца")
        return
    try:
        own = login(owners[0])
    except Exception as exc:  # noqa: BLE001
        report("FAIL", "Вход владельца", str(exc)[:120])
        return
    for path in ("/api/owner/global", "/api/3d/finance", "/api/owner/intel"):
        st, _ = http("GET", path)
        report("OK" if st == 401 else "FAIL", "Без входа закрыто", f"{path}: {st}")
    other = non_owner_uids[0] if non_owner_uids else 777000001        # в копии; не владелец
    try:
        oth = login(other)
        for path in ("/api/owner/global", "/api/3d/finance"):
            st, _ = http("GET", path, headers=oth)
            report("OK" if st == 403 else "FAIL", "Не владельцу закрыто", f"{path}: {st}")
        http("POST", "/api/auth/logout", headers={**oth, **W}, body={})
    except Exception as exc:  # noqa: BLE001
        report("FAIL", "Вход не владельца", str(exc)[:120])

    st, g = http("GET", "/api/owner/global", headers=own, timeout=60)
    keys = sorted(g) if isinstance(g, dict) else []
    need = {"markets", "intermarket", "corporation", "workflows", "onchain", "arbitrage"}
    report("OK" if st == 200 and need <= set(keys) else "FAIL", "Глобальный центр /api/owner/global",
           f"{st}; блоков {len(keys)}" + ("" if need <= set(keys) else f"; нет {sorted(need - set(keys))}"))
    st, f3 = http("GET", "/api/3d/finance", headers=own)
    leaks = numbers_under_price_keys(f3) + [k for k in ("entry_price", "exit_price", "bids", "asks", "quotes")
                                            if isinstance(f3, (dict, list)) and f"\"{k}\"" in json.dumps(f3)]
    report("OK" if st == 200 and isinstance(f3, dict) and f3.get("contract") == "cp-3d-finance/1" and not leaks
           else "FAIL", "3D-финансы: только чтение, без рыночных данных", f"{st}" + (f"; утечка {leaks[:3]}" if leaks else ""))
    st, _ = http("POST", "/api/3d/finance", headers={**own, **W}, body={})
    report("OK" if st == 405 else "FAIL", "3D-финансы: запись запрещена", f"POST {st}")
    check_chart_analysis(own, other)
    check_terminal(own, other)
    for page in ("/owner/global", "/owner/intel", "/owner/command"):
        st, body = http("GET", page, headers=own)
        report("OK" if st == 200 else "FAIL", f"Страница {page}", f"{st}")

    st, ag = http("GET", "/api/agents", headers=own)
    rows = (ag or {}).get("agents", []) if isinstance(ag, dict) else []
    report("OK" if st == 200 and len(rows) >= 37 else "FAIL", "Реестр сотрудников",
           f"{st}; записей {len(rows)}, включено {sum(1 for r in rows if r.get('enabled'))}")
    st, ov = http("GET", "/api/corp/overview", headers=own, timeout=60)
    sch = (ov or {}).get("scheduler", {}) if isinstance(ov, dict) else {}
    if os.environ.get("CORP_OWNER_AUTOPILOT") == "1":
        got = set(sch.get("autopilot_jobs") or [])
        report("OK" if got == AUTOPILOT_JOBS else "FAIL", f"Автопилот: все {len(AUTOPILOT_JOBS)} заданий в расписании",
               f"{len(got)}: {', '.join(sorted(got))}")
        for j in sorted(sch.get("jobs") or [], key=lambda r: r.get("name", "")):
            if j.get("name") not in AUTOPILOT_JOBS:
                continue
            ls = j.get("last_status")
            report("OK" if ls in ("ok", "succeeded") else ("WARN" if ls in (None, "running") else "FAIL"),
                   f"Задание {j['name']}", f"статус {ls or 'ещё не запускалось'}, за сутки {j.get('runs_today')}"
                   + (f"; ошибка: {str(j.get('last_error'))[:100]}" if j.get("last_error") else ""))
    else:
        report("WARN", "Автопилот выключен (CORP_OWNER_AUTOPILOT≠1)")
    http("POST", "/api/auth/logout", headers={**own, **W}, body={})

    corp_dir = os.environ.get("CORP_DATA_DIR") or os.path.join("data", "corp")
    dbs = sorted(f for f in os.listdir(corp_dir) if f.endswith(".db")) if os.path.isdir(corp_dir) else []
    bad = []
    for f in dbs:
        c = sqlite3.connect(f"file:{os.path.join(corp_dir, f)}?mode=ro", uri=True)
        try:
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                bad.append(f)
        finally:
            c.close()
    report("OK" if dbs and not bad else "FAIL", "Базы корпорации: целостность",
           f"{len(dbs)}: {', '.join(dbs)}" + (f"; повреждены {bad}" if bad else ""))
    rp = os.environ.get("RESEARCH_DAILY_DB_PATH")
    if rp:
        try:
            c = sqlite3.connect(f"file:{rp}?mode=ro", uri=True)
            n = c.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
            c.close()
            report("OK" if n else "FAIL", "Исследовательская история (дневные свечи)", f"{n} свечей")
        except Exception as exc:  # noqa: BLE001
            report("FAIL", "Исследовательская история", str(exc)[:120])
    else:
        report("WARN", "RESEARCH_DAILY_DB_PATH не задан — торговая команда без дневной истории")


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get("CP_STAGING") != "1":
        print("[x] только для staging (CP_STAGING=1)")
        return 2
    sys.path.insert(0, os.getcwd())
    from core.db import CORE_DB
    con = sqlite3.connect(f"file:{CORE_DB.path}?mode=ro", uri=True)

    # 1. Существующие пользователи, позиции и балансы
    uids = [r[0] for r in con.execute(
        "SELECT user_id FROM paper_balance UNION SELECT user_id FROM paper_positions WHERE status='open' "
        "ORDER BY 1 LIMIT 5")]
    report("OK" if uids else "WARN", "Пользователи с виртуальными балансами/позициями в копии", f"{len(uids)}")
    tokens = {}
    for uid in uids:
        try:
            tokens[uid] = login(uid)
        except Exception as exc:  # noqa: BLE001
            report("FAIL", f"Вход {tag(uid)}", str(exc)[:120])
            continue
        before = db_state(con, uid)
        st, d = http("GET", "/api/me/paper", headers=tokens[uid])
        pf = (d or {}).get("portfolio", {}) if isinstance(d, dict) else {}
        api_pos = [(p["id"], p["symbol"], p["side"], round(p["entry_price"], 8), round(p["qty"], 10))
                   for p in pf.get("positions", [])]
        api_bal = None if pf.get("balance") is None else round(pf["balance"], 6)
        same = st == 200 and api_pos == before["positions"] and (before["balance"] is None or api_bal == before["balance"])
        report("OK" if same else "FAIL", f"Портфель {tag(uid)} совпадает с базой",
               f"позиций {len(api_pos)}, баланс {'совпадает' if api_bal == before['balance'] else 'по умолчанию'}"
               if same else f"статус {st}: API {len(api_pos)} поз., база {len(before['positions'])}")

    # 2. Изоляция
    if len(tokens) >= 2:
        a, b = list(tokens)[:2]
        for path in (f"/api/paper/{b}", f"/api/journal/{b}", f"/api/alerts/{b}"):
            st, _ = http("GET", path, headers=tokens[a])
            report("OK" if st == 403 else "FAIL", "Чужие данные закрыты", f"{path.split('/')[2]}: {st}")
    else:
        st, _ = http("GET", "/api/paper/1", headers=next(iter(tokens.values()))) if tokens else (None, None)
        report("OK" if st == 403 else "WARN", "Чужие данные закрыты", f"статус {st}")
    for path in ("/api/me/paper", "/api/me/journal"):
        st, _ = http("GET", path)
        report("OK" if st == 401 else "FAIL", "Без входа закрыто", f"{path}: {st}")

    # 3. Нет разрешённой котировки → отказ, данные не меняются
    if tokens:
        uid = next(iter(tokens))
        before = db_state(con, uid)
        n_rej = rejections(con, uid)
        st, d = http("POST", "/api/me/paper/open", headers={**tokens[uid], **W},
                     body={"symbol": "BTCUSDT", "side": "long", "qty": 0.001, "stop": 50000, "take": 200000,
                           "idempotency_key": f"stg-{time.time()}"})
        code = d.get("code") if isinstance(d, dict) else None
        report("OK" if st == 409 and code == "DATA_UNAVAILABLE" else "FAIL",
               "Новая позиция без разрешённой котировки отклонена", f"{st} {code}")
        con2 = sqlite3.connect(f"file:{CORE_DB.path}?mode=ro", uri=True)
        after = db_state(con2, uid)
        n_rej2 = rejections(con2, uid)
        con2.close()
        report("OK" if after == before else "FAIL", "Баланс и позиции после отказа не изменились")
        report("OK" if n_rej2 == n_rej + 1 else "FAIL", "Отказ записан Safety Engine", f"+{n_rej2 - n_rej}")

    # 4. Рыночные эндпоинты: 451 и без чисел-цен
    for path in ("/api/scan", "/api/klines?symbol=BTCUSDT&tf=1h&limit=60", "/api/ta?symbol=BTCUSDT&tf=1h",
                 "/api/market_index", "/api/brief", "/api/market", "/api/best", "/api/whales?symbol=BTCUSDT",
                 "/api/timemachine?symbol=BTCUSDT&tf=1h&side=long&entry=1&stop=0.9&take=1.2",
                 "/api/entry?symbol=BTCUSDT&side=long", "/api/exit?symbol=BTCUSDT&side=long&entry=1"):
        st, d = http("GET", path, timeout=40)
        nums = numbers_under_price_keys(d)
        ok = st == 451 and isinstance(d, dict) and d.get("policy_disabled") is True and not nums
        report("OK" if ok else "FAIL", f"Без показа рыночных данных: {path.split('?')[0]}",
               f"{st}" + (f", числа: {nums[:3]}" if nums else ""))
    st, cfg = http("GET", "/api/config")
    md = (cfg or {}).get("market_data", {}) if isinstance(cfg, dict) else {}
    report("OK" if md.get("display") is False and md.get("reference") is False else "FAIL",
           "/api/config: показ и эталон выключены", json.dumps(md, ensure_ascii=False)[:120])

    # 5. MDE, хосты, регион
    from market_data import source_policy as sp
    from market_data.adapters import binance as bn
    from market_data.engine import MarketDataEngine
    eng = MarketDataEngine()
    report("OK", "MDE: созданные адаптеры", ", ".join(sorted(eng.adapters)) or "нет")
    report("OK", "MDE: пропущенные источники", "; ".join(f"{k}: {v[:60]}" for k, v in sorted(eng.skipped.items())) or "нет")
    spot = [h for h in bn.SPOT_HOSTS if sp.allowed("binance", "diagnostic", "spot", h)]
    lin = [h for h in bn.LINEAR_HOSTS if sp.allowed("binance", "diagnostic", "linear", h)]
    report("OK" if spot == ["https://data-api.binance.vision"] else "FAIL", "Binance spot: разрешён только публичный хост",
           ", ".join(spot))
    report("OK" if not lin else "FAIL", "Binance USDT-M (fapi) запрещён", ", ".join(lin) or "нет разрешённых хостов")
    for src, purpose in (("binance", "display"), ("binance", "reference"), ("bybit", "collect"),
                         ("coinbase", "display"), ("kraken", "display")):
        report("OK" if not sp.allowed(src, purpose) else "FAIL", f"Source Policy MDE: {src} {purpose} запрещено")
    proxies = [k for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
               if os.environ.get(k)]
    report("OK" if not proxies else "FAIL", "Прокси не настроен (нет обхода региональных ограничений)",
           ", ".join(proxies) or "нет")
    try:
        import asyncio
        from agents.data_agent import get_klines
        from core import data_policy
        with data_policy.purpose("diagnostic"):
            n = len(asyncio.run(get_klines("BTCUSDT", "1h", 20)))
        report("OK", "Диагностика оператора через публичное зеркало", f"{n} свечей (пользователям не показываются)")
    except Exception as exc:  # noqa: BLE001
        report("WARN", "Диагностика оператора через публичное зеркало", str(exc)[:120])

    # 8. Корпорация владельца (только при CORP_API_ENABLED=1)
    check_corporation([u for u in tokens if str(u) not in os.environ.get("OWNER_TELEGRAM_IDS", "").split(",")])

    # 6. Telegram
    try:
        cmd = open("/proc/1/cmdline", "rb").read().replace(b"\0", b" ").decode()
    except OSError:
        cmd = "?"
    report("OK" if "staging_app" in cmd and "bot.main" not in cmd else "FAIL", "Нет Telegram polling в staging",
           cmd.strip()[:60])
    from core import health
    report("OK" if "polling" not in health.ages() else "FAIL", "Пульса polling в staging нет")

    # 7. Брокер
    from agents.broker_agent import broker
    report("OK" if broker.current_mode() == "paper" else "FAIL", "Режим брокера", broker.current_mode())
    report("OK", "Killswitch", "включён" if broker.is_killed() else "выключен")

    for t in tokens.values():
        http("POST", "/api/auth/logout", headers={**t, **W}, body={})
    con.close()
    n = {k: sum(1 for r in _results if r[0] == k) for k in ("OK", "WARN", "FAIL")}
    print(f"RESULT: {'PASS' if n['FAIL'] == 0 else 'FAIL'} (ok {n['OK']}, warn {n['WARN']}, fail {n['FAIL']})")
    return 0 if n["FAIL"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
