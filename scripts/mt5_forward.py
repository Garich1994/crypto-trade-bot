"""Проспективное наблюдение кандидатов MT5 (режим наблюдения, виртуальные сделки) + сводка для владельца.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_forward.py [--no-terminal]

1. Гипотезы реестра MT5 со статусом confirmed_oos, ещё не наблюдаемые, регистрируются в журнале наблюдения
   (начало — следующий бар, конец — через 90 дней).
2. История символов кандидатов дополняется новыми закрытыми барами из терминала (только чтение).
3. Кандидаты пересчитываются; пишется сводка ~/cp-private/mt5/research_summary.json.
Ордеров нет ни в каком режиме.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research import summary  # noqa: E402
from brokers.mt5.research.costs import FX  # noqa: E402
from brokers.mt5.research.forward import ForwardError, ForwardJournal  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private"


def _latest(pattern: str, exclude: str = "scratch"):
    files = [f for f in sorted(glob.glob(pattern)) if exclude not in Path(f).name]
    return json.loads(Path(files[-1]).read_text(encoding="utf-8")) if files else None


def connection(client) -> dict:
    if client is None:
        probe = _latest(str(PRIVATE / "mt5" / "probe-*.json"))
        st = (probe or {}).get("status") or {}
    else:
        st = client.status()
    acc = st.get("account") or {}
    ok = st.get("connected") and acc.get("mode") == "demo"
    return {"status": "connected_demo" if ok else ("not_demo" if st.get("connected") else "offline"),
            "server": acc.get("server"), "account_mode": acc.get("mode"),
            "detail": "демо-счёт владельца (…" + str(acc.get("login_tail") or "?") + "); реальная торговля заблокирована",
            "live": client is not None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-terminal", action="store_true")
    a = ap.parse_args()
    reg = Registry(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "mt5" / "strategy_lab_mt5.db")
    fj = ForwardJournal(PRIVATE / "mt5" / "forward.db")
    hist = MT5History()
    have = {c["hypothesis_id"] for c in fj.candidates()}
    for h in reg.hypotheses():
        if h["status"] == "confirmed_oos" and h["hypothesis_id"] not in have:
            s = reg.study(h["study_id"])
            try:
                print("в наблюдение:", fj.register(h, s))
            except ForwardError as e:
                print("пропуск:", h["hypothesis_id"], e)
    client = None
    if not a.no_terminal:
        try:
            from brokers.mt5.client import MT5Client, MT5Unavailable
            client = MT5Client()
            client.connect()
            if (client.status().get("account") or {}).get("mode") != "demo":
                print("[!] счёт не демонстрационный — остановлено")
                return 3
            for c in fj.candidates():
                for sym in c["symbols"]:
                    hist.import_series(client, sym, c["tf"])
        except Exception as e:  # noqa: BLE001 — без терминала наблюдение считается по уже сохранённым барам
            print(f"[i] терминал недоступен ({type(e).__name__}: {e}); пересчёт по сохранённой истории")
            client = None
    fw = fj.evaluate(hist, fx=FX.from_history(hist))
    rep = _latest(str(PRIVATE / "mt5" / "research" / "report-*.json"))
    cyc, desk_view = None, None
    p = PRIVATE / "brokers" / "mt5_desk.json"                      # состояние шага торгового отдела
    if p.exists():
        cyc = json.loads(p.read_text(encoding="utf-8"))
        cyc["status"] = cyc.get("stopped") or cyc.get("idle_reason") or "ok"
    if (PRIVATE / "mt5" / "trading_desk.db").exists():
        from brokers.mt5 import desk as D
        store = D.DeskStore(PRIVATE / "mt5" / "trading_desk.db")
        desk_view = D.owner_view(store, cyc)
        store.close()
    s = summary.build(rep, cyc, fw, connection(client), desk=desk_view)
    out = PRIVATE / "mt5" / "research_summary.json"
    out.write_text(json.dumps(s, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"forward": fw, "summary": str(out), "studies": s["studies"], "by_status": s["by_status"]},
                     ensure_ascii=False, default=str))
    if client is not None:
        client.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
