"""Shadow Trading MT5 — виртуальные позиции без единой заявки брокеру.

    python scripts/mt5_shadow_cycle.py --replay [--days 90]   # replay: последние N дней закрытых баров
    python scripts/mt5_shadow_cycle.py --once                 # shadow: один проспективный проход
    python scripts/mt5_shadow_cycle.py --loop N               # shadow: N проходов (0 — без конца) после закрытия M15
    python scripts/mt5_shadow_cycle.py --report [--version all|<версия>]   # отчёт; по умолчанию текущая версия

Запуск — интерпретатором с пакетом MetaTrader5 (C:/Users/apkar/cp-mt5-venv/Scripts/python.exe). Терминал — только
чтение (свечи) с паузами между обращениями; журнал — отдельный файл ~/cp-private/mt5/shadow.db.
Контур shadow учитывает только условия на барах, открывшихся ПОСЛЕ регистрации варианта (первый --once).
Журнал не стирается: replay новой версии модели пишется под её собственными вариантами; повторный --replay той же
версии продолжает её с последнего решённого бара. Расхождения повторного расчёта — в trade_corrections.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.shadow import analytics as A  # noqa: E402
from brokers.mt5.shadow import engine as E  # noqa: E402
from brokers.mt5.shadow.feed import ReadOnlyFeed  # noqa: E402
from brokers.mt5.shadow.store import ShadowStore  # noqa: E402
from brokers.mt5.shadow.gate import run as run_gate  # noqa: E402

PRIVATE = Path.home() / "cp-private" / "mt5"


def watchdog(seconds: float):
    """Проход дольше `seconds` (терминал занят чужой загрузкой истории и т. п.) — аварийный выход процесса, чтобы
    запланированные проходы не копились. Незавершённая транзакция SQLite откатывается при следующем открытии."""
    def bail():
        print(f"shadow: проход дольше {seconds:.0f} с — аварийный выход (терминал занят?)", flush=True)
        os._exit(3)
    t = threading.Timer(seconds, bail)
    t.daemon = True
    t.start()
    return t


def connect(module=None, **kw):
    from brokers.mt5.client import MT5Client
    client = MT5Client(module, **kw) if module is not None else MT5Client()
    client.connect()
    st = client.status()
    if not st.get("connected") or (st.get("account") or {}).get("mode") != "demo":
        client.shutdown()
        raise SystemExit("shadow: нужен подключённый терминал с демо-счётом")
    return client


def cycle(store: ShadowStore, feed, specs: list[dict], sym_specs: dict, *, contour: str, now_s: int,
          days: int = 90) -> dict:
    t0 = time.time()
    store.ensure_versions(E.VERSION)
    run = store.start_run(contour)
    if contour == "replay":
        if days > E.MAX_SPAN_DAYS:
            raise SystemExit(f"shadow: --days не больше {E.MAX_SPAN_DAYS}")
        variants = [store.register(sp, "replay", now_s - days * 86400) for sp in specs]
    else:
        variants = [store.register(sp, "shadow", now_s) for sp in specs]
    first: dict[str, int] = {}
    for v in variants:
        first[v["tf"]] = min(first.get(v["tf"], v["start_t"]), v["start_t"])
    since = {tf: E.anchor(t, now_s) for tf, t in first.items()}
    rows = E.fetch(feed, E.SYMBOLS, E.TFS + (E.CONTEXT_TF,), now_s, since_s=since)
    m = E.market_from_rows(rows, sym_specs)
    tot = {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0}
    n_open = n_audit = 0
    skipped: dict[str, str] = {}
    audit = contour == "shadow"
    for sp, v in zip(specs, variants):
        r = E.run_variant(m, sp, contour, start_s=v["start_t"], state=store.state(v["variant_id"]), audit=audit)
        for k, x in store.record(v, r.trades, marks=r.marks, model_version=E.VERSION).items():
            tot[k] += x
        if audit:
            n_audit += store.audit(v, r.fresh, r.audited, model_version=E.VERSION)
        n_open += sum(t["status"] == "open" for t in r.trades)
        for s, why in r.skipped.items():
            skipped[f"{sp['family']}/{sp['tf']}/{s}"] = why
    res = {"contour": contour, "version": E.VERSION, "variants": len(variants),
           "families": len({sp["family"] for sp in specs}), "tfs": sorted({sp["tf"] for sp in specs}),
           "symbols_with_bars": len({s for (s, _tf) in rows}), "series_fetched": len(rows),
           "terminal_calls": getattr(feed, "calls", None), **tot, "audit_corrections": n_audit,
           "open_positions": n_open, "skipped_pairs": len(skipped), "dropped_bad_bars": m.dropped_bars,
           "seconds": round(time.time() - t0, 1)}
    store.finish_run(run, json.dumps(res, ensure_ascii=False))
    return res


def print_report(rep: dict) -> None:
    eff = rep["effective"]
    print(f"\n=== контур {rep['contour']}: закрытых {rep['closed_trades']}, эффективно независимых "
          f"{eff['effective_n']} ({eff['sample']}), ожидание по кластерам {eff['cluster_expectancy_r']} R "
          f"CI {eff['cluster_ci']}")
    hdr = f"{'':26}{'сделок':>7}{'приб':>6}{'убыт':>6}{'win%':>6}{'netR':>9}{'net$25':>10}{'PF':>6}{'E[R]':>8}" \
          f"{'CI E[R]':>18}{'DD R':>7}{'MFE':>6}{'MAE':>6}{'изд R':>7}  выборка"

    def line(name, b):
        ci = "" if not b["ci_expectancy"] else f"[{b['ci_expectancy'][0]:+.3f},{b['ci_expectancy'][1]:+.3f}]"
        wr = "" if b["win_rate"] is None else f"{100 * b['win_rate']:.0f}"
        print(f"{name[:26]:26}{b['trades']:>7}{b['effective_n']:>6}{b['wins']:>6}{b['losses']:>6}{wr:>6}{b['net_r']:>9.1f}"
              f"{b['net_usd_at_25']:>10.0f}{str(b['profit_factor'])[:5]:>6}{str(b['expectancy_r'])[:7]:>8}{ci:>18}"
              f"{str(b['max_drawdown_r'])[:6]:>7}{str(b['mean_mfe_r'])[:5]:>6}{str(b['mean_mae_r'])[:5]:>6}"
              f"{str(b['mean_cost_r'])[:6]:>7}  {b['sample']}")
    for tf, d in rep["by_tf"].items():
        e = d["effective"]
        print(f"\n-- {tf}: эффективно независимых {e['effective_n']}, вариантов на кластер {e['variants_per_cluster']}")
        print(hdr)
        for k, b in d["by_variant"].items():
            line(f"вариант {k}", b)
        for f, vs in d["by_family"].items():
            for k in ("fixed_rr2", "fixed_rr3"):
                if k in vs:
                    line(f"{f} {k[-3:]}", vs[k])
        for s, b in d[f"by_symbol_{A.REF_VARIANT}"].items():
            line(f"{s} rr2", b)
        for p in d["paired"]:
            print(f"   парно {p['b']} − {p['a']}: {p['mean_diff_r']} R, CI {p['ci_diff']}, кластеров "
                  f"{p['paired_clusters']} ({p['sample']})")


def main(argv=None, *, module=None, store_path=None, clock=time.time, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", type=int)
    g.add_argument("--replay", action="store_true")
    g.add_argument("--report", action="store_true")
    g.add_argument("--gate", action="store_true", help="только ворота Shadow → кандидаты (чтение журнала)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--tf", nargs="*", default=list(E.TFS))
    ap.add_argument("--registry", default=str(PRIVATE / "strategy_lab_mt5.db"))
    ap.add_argument("--history", default=str(PRIVATE / "history.db"))
    ap.add_argument("--pause", type=float, default=0.25, help="пауза между обращениями к терминалу, с")
    ap.add_argument("--max-seconds", type=float, default=600, help="предел одного прохода, с (0 — без предела)")
    ap.add_argument("--version", default=None, help="отчёт: версия модели (по умолчанию текущая; all — все по отдельности)")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    store = ShadowStore(store_path, clock=clock)
    gate_dir = PRIVATE if store_path is None else Path(store_path).parent
    if a.gate:
        rep = run_gate(store.path, gate_dir, now=int(clock()))
        print(json.dumps({k: rep.get(k) for k in ("gate_version", "model_version", "variants", "by_status")},
                         ensure_ascii=False))
        return 0
    if a.report:
        store.ensure_versions(E.VERSION)
        vers = {v["version"]: v for v in store.versions()}
        pick = list(vers) if a.version == "all" else [a.version or E.VERSION]
        out = {}
        for ver in pick:
            info = vers.get(ver) or {"status": "нет в журнале", "limitations": ""}
            print(f"\n##### модель {ver} ({info['status']}): {info['limitations']}")
            for contour in ("replay", "shadow"):
                rep = A.report(store.trades(contour, version=ver), contour, version=ver)
                out[f"{ver}/{contour}"] = rep
                print_report(rep)
            print("\nоткрытых виртуальных позиций:", {k: v for k, v in store.counts(ver).items() if k.endswith(":open")})
        n_corr = len(store.corrections())
        print(f"поправок в trade_corrections: {n_corr}")
        p = PRIVATE / f"shadow-report-{time.strftime('%Y%m%d-%H%M%S')}.json"
        if store_path is None:
            p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
            print("файл:", p)
        return 0
    specs = E.specs(E.registry_params(a.registry), tfs=tuple(a.tf))
    sym_specs = E.specs_from_history_db(a.history, E.SYMBOLS) if module is None else None
    client = connect(module, clock=clock, sleep=lambda s: None) if module is not None else connect()
    feed = ReadOnlyFeed(client, pause_s=a.pause, sleep=sleep)
    if sym_specs is None:                      # тестовый терминал: спецификации из него же
        sym_specs = {s: client.spec(client._select(s)) for s in E.SYMBOLS if module.symbol_info(s) is not None}
    guard = module is None and a.max_seconds > 0          # тестовый терминал — без аварийного выхода
    try:
        if a.replay:
            wd = watchdog(a.max_seconds) if guard else None
            print(json.dumps(cycle(store, feed, specs, sym_specs, contour="replay", now_s=int(clock()), days=a.days),
                             ensure_ascii=False))
            if wd:
                wd.cancel()
            return 0
        n = 1 if a.once else a.loop
        k = 0
        while True:
            wd = watchdog(a.max_seconds) if guard else None
            print(json.dumps(cycle(store, feed, specs, sym_specs, contour="shadow", now_s=int(clock())),
                             ensure_ascii=False), flush=True)
            if wd:
                wd.cancel()
            try:                                  # ворота после прохода; их сбой не влияет на журнал Shadow
                g = run_gate(store.path, gate_dir, now=int(clock()))
                print(json.dumps({"gate": g.get("by_status")}, ensure_ascii=False), flush=True)
            except Exception as e:  # noqa: BLE001
                print(json.dumps({"gate_error": f"{type(e).__name__}: {str(e)[:200]}"}, ensure_ascii=False), flush=True)
            k += 1
            if n and k >= n:
                return 0
            now = clock()
            sleep(900 - now % 900 + 30)           # следующий проход — через 30 с после закрытия бара M15
    finally:
        client.shutdown()                         # закрывает связь только этого процесса


if __name__ == "__main__":
    raise SystemExit(main())
