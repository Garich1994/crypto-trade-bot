"""Проверка достоверности исследований (strategy_lab/validation.py) — только чтение, без ордеров и записей в рабочие базы.

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/research_validation.py dir  ~/cp-private/research/portfolio-x/series [--trials N] [--registry]
    $PY scripts/research_validation.py usage      # нетронутые периоды истории + начало проспективной выборки
    $PY scripts/research_validation.py evidence [--trades NAME=CSV ...]   # допущенные правила, наводки, Shadow

Источники (все открываются `mode=ro`): реестр ~/cp-private/mt5/strategy_lab_mt5.db, история ~/cp-private/mt5/history.db,
журнал Shadow ~/cp-private/mt5/shadow.db (рабочий — только чтение). Терминал MT5 не используется. Отчёты (JSON и
таблица на русском) — в ~/cp-private/research/validation/. Допуски, права, лимиты и настройки отдела не меняются.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from strategy_lab import validation as V  # noqa: E402

HOME = Path(os.path.expanduser("~"))
MT5 = HOME / "cp-private" / "mt5"
OUT = HOME / "cp-private" / "research" / "validation"
ADMITTED = {"hy_c9a53c9f2f9d4e0e": "volatility_breakout 1d (допущено)",
            "hy_6c6338eaa6374b86": "supply_demand 1d (допущено)"}
LEADS = {"hy_e37559c1b6db45cb": "shock_reversion 1d (наводка)"}
CLEAN = {"hy_e37559c1b6db45cb"}          # пакет HTF2 считался на истории без битых свечей (htf2_families.CleanHistory)


# ============================================================================================ доступ только на чтение
class ROHistory:
    """Замена MT5History для чтения: тот же интерфейс spec()/bars(), соединение `mode=ro`."""

    def __init__(self, path=None):
        self.path = Path(path or MT5 / "history.db")
        self.con = V.ro_connect(self.path)

    def spec(self, symbol: str) -> dict | None:
        r = self.con.execute("SELECT spec FROM specs WHERE symbol=?", (symbol,)).fetchone()
        return json.loads(r[0]) if r else None

    def bars(self, symbol: str, tf: str, start_ms=None, end_ms=None, *, allow_tz_uncertain: bool = False):
        q = ("SELECT open_time, open, high, low, close, tick_volume, spread_points, real_volume, tz_uncertain "
             "FROM bars WHERE symbol=? AND tf=?")
        a: list = [symbol, tf]
        if start_ms is not None:
            q, a = q + " AND open_time>=?", a + [start_ms]
        if end_ms is not None:
            q, a = q + " AND open_time<?", a + [end_ms]
        keys = ("open_time_ms", "open", "high", "low", "close", "tick_volume", "spread_points", "real_volume",
                "tz_uncertain")
        out = [dict(zip(keys, r)) for r in self.con.execute(q + " ORDER BY open_time", a).fetchall()]
        return out if allow_tz_uncertain else [b for b in out if not b["tz_uncertain"]]

    def inventory(self) -> list[dict]:
        rows = self.con.execute("SELECT symbol, tf, MIN(open_time), MAX(open_time), COUNT(*) FROM bars "
                                "GROUP BY symbol, tf").fetchall()
        return [{"symbol": r[0], "tf": r[1], "first_s": r[2] // 1000, "last_s": r[3] // 1000, "bars": r[4]}
                for r in rows]


class RORegistry:
    def __init__(self, path=None):
        self.path = Path(path or V.default_registry())
        self.con = V.ro_connect(self.path)

    def hypothesis(self, hid: str) -> dict:
        r = dict(self.con.execute("SELECT * FROM hypotheses WHERE hypothesis_id=?", (hid,)).fetchone())
        r["params"] = json.loads(r["params"])
        return r

    def study(self, sid: str) -> dict:
        r = dict(self.con.execute("SELECT * FROM studies WHERE study_id=?", (sid,)).fetchone())
        for k in ("split", "symbols", "config", "report"):
            r[k] = json.loads(r[k]) if r.get(k) else {}
        return r

    def runs(self, hid: str) -> dict:
        return {r["segment"]: dict(r) for r in self.con.execute("SELECT * FROM runs WHERE hypothesis_id=?", (hid,))}

    def studies_for_usage(self) -> list[dict]:
        opened = {r[0] for r in self.con.execute(
            "SELECT DISTINCT h.study_id FROM runs r JOIN hypotheses h USING (hypothesis_id) WHERE r.segment='oos'")}
        opened |= {r[0] for r in self.con.execute("SELECT DISTINCT study_id FROM period_usage WHERE segment='oos' "
                                                  "AND study_id IS NOT NULL")}
        out = []
        for r in self.con.execute("SELECT study_id, tf, source, symbols, split, config FROM studies"):
            sp = json.loads(r["split"] or "{}")
            out.append({"study_id": r["study_id"], "tf": r["tf"], "source": r["source"],
                        "symbols": json.loads(r["symbols"]), "dev": sp.get("dev"), "oos": sp.get("oos"),
                        "oos_opened": r["study_id"] in opened,
                        "family": json.loads(r["config"] or "{}").get("family")})
        return out

    def usage(self) -> list[dict]:
        return [{"source": r["source"], "symbol": r["symbol"], "tf": r["tf"], "segment": r["segment"],
                 "start_s": r["start_ms"] // 1000, "end_s": r["end_ms"] // 1000, "note": r["note"] or ""}
                for r in self.con.execute("SELECT * FROM period_usage")]


def shadow_usage(path) -> list[dict]:
    """Что уже видел Shadow (replay и проспективный контур): (symbol, tf) → [первый вход, последний выход]."""
    try:
        con = V.ro_connect(path)
    except FileNotFoundError:
        return []
    rows = con.execute("SELECT contour, symbol, tf, MIN(entry_t), MAX(COALESCE(exit_t, entry_t)) FROM trades "
                       "GROUP BY contour, symbol, tf").fetchall()
    con.close()
    return [{"source": "shadow", "symbol": r[1], "tf": r[2], "segment": r[0], "start_s": int(r[3]),
             "end_s": int(r[4]) + 1, "note": f"shadow_{r[0]}|{r[2]}"} for r in rows]


# ============================================================================================ usage
def cmd_usage(a) -> dict:
    from brokers.mt5.research import protocol as PR
    hist, reg = ROHistory(a.history), RORegistry(a.registry)
    inv = hist.inventory()
    studies = [s for s in reg.studies_for_usage() if s["source"].startswith("mt5:")]
    usage_all = reg.usage()
    usage = [u for u in usage_all if u["source"].startswith("mt5:")]
    sh = shadow_usage(a.shadow)
    m = V.usage_map(inv, studies, usage, extra=sh)
    for r in m["rows"]:
        r["shared_leg_usage"] = sorted({x for a0, b0 in r["_free_any_s"]
                                        for x in V.shared_leg_usage(r["symbol"], (a0, b0), usage_all)})
        r["in_universe"] = r["symbol"] in PR.UNIVERSE
        del r["_free_any_s"], r["_free_tf_s"]
    hold = V.prospective_holdout(m["rows"])
    non_mt5 = sorted({(u["source"], u["tf"]) for u in usage_all if not u["source"].startswith("mt5:")})
    rep = {"generated_at": _now(), "registry": str(reg.path), "history": str(hist.path), "shadow": str(a.shadow),
           "trials": V.registry_trials(reg.path), "rows": m["rows"], "holdout": hold,
           "non_mt5_sources_fully_used": [{"source": s, "tf": t, "note": "внешние наборы (xinst2) использованы на "
                                           "всём загруженном периоде — нетронутой истории нет"} for s, t in non_mt5],
           "warmup_bars": 250}
    _write(rep, "usage", usage_md(rep))
    return rep


def usage_md(rep: dict) -> str:
    h = rep["holdout"]
    out = ["# Нетронутая история и проспективная выборка", "",
           f"Создан {rep['generated_at']}; реестр — только чтение; испытаний (нижняя граница) "
           f"{rep['trials']['total_trials_lower_bound']}, OOS-проверок в глобальном семействе "
           f"{rep['trials']['global_oos_family']}.", "",
           "«Использовано» = отрезок разработки любого исследования реестра, OOS — если открыт, все строки журнала "
           "периодов (включая внешние проверки xinst и просмотр при проверке кода) и всё, что видел Shadow (replay и "
           "проспективный контур). Прогрев индикаторов (250 баров) и аудиты данных/заглядывания вперёд результатов "
           "сделок не оценивали и использованием не считаются. Ранние ручные прогоны до появления реестра не "
           "журналировались (учёт испытаний: unknown_history) — исключить их нельзя.", "",
           "## Вселенная исследований (14 инструментов)", "",
           "| инструмент | ТФ | история | не использовано на этом ТФ | не использовано ни на каком ТФ | общие валюты "
           "использованы (xinst) |", "|---|---|---|---|---|---|"]
    for r in sorted(rep["rows"], key=lambda x: (not x["in_universe"], x["symbol"], _tf_order(x["tf"]))):
        if not r["in_universe"]:
            continue
        out.append(_usage_row(r))
    out += ["", "## Прочие инструменты хранилища", "", "| инструмент | ТФ | история | не использовано на этом ТФ | "
            "не использовано ни на каком ТФ | общие валюты использованы (xinst) |", "|---|---|---|---|---|---|"]
    out += [_usage_row(r) for r in sorted(rep["rows"], key=lambda x: (x["symbol"], _tf_order(x["tf"])))
            if not r["in_universe"]]
    out += ["", "Внешние наборы: " + "; ".join(f"{x['source']} {x['tf']} — {x['note']}"
                                               for x in rep["non_mt5_sources_fully_used"]), "",
            "## Проспективная выборка", "",
            f"Последний использованный день: {h['last_used_day']}. Независимыми считаются только наблюдения, у "
            f"которых условие выполнилось на баре, открытом не раньше **{h['holdout_start_utc']}**, по правилу, "
            "отпечаток (хеш кода и параметров) которого зафиксирован до этого момента. Любое изменение правила или "
            "параметров — новая версия и новый отсчёт; прошлые наблюдения в выборку новой версии не входят.", ""]
    return "\n".join(out) + "\n"


def _usage_row(r) -> str:
    fmt = lambda iv: "; ".join(f"{a}…{b} ({d} дн.)" for a, b, d in iv) or "—"  # noqa: E731
    syms = sorted({x.split(" (")[0] for x in r["shared_leg_usage"]})
    fams = sorted({x.split(" (")[1].rstrip(")") for x in r["shared_leg_usage"] if " (" in x})
    sh = (f"{len(syms)}: {', '.join(syms[:5])}{' …' if len(syms) > 5 else ''} (правила: {', '.join(fams)})"
          if syms else "")
    return (f"| {r['symbol']} | {r['tf']} | {r['first']}…{r['last']} | {fmt(r['untouched_this_tf'])} | "
            f"{fmt(r['untouched_any_tf'])} | {sh or '—'} |")


def _tf_order(tf: str) -> int:
    return {"1m": 0, "5m": 1, "15m": 2, "30m": 3, "1h": 4, "4h": 5, "1d": 6, "1w": 7}.get(tf, 9)


# ============================================================================================ evidence
def mt5_hypothesis(hist, reg, hid: str, label: str, trials: dict, n_boot: int) -> dict:
    from brokers.mt5.research import families as FAM
    from brokers.mt5.research import htf2_families as H2
    from brokers.mt5.research import protocol as PR
    from brokers.mt5.research.costs import STRESS, CostScenario
    from strategy_lab import overfit as O
    h = reg.hypothesis(hid)
    st = reg.study(h["study_id"])
    tf, fam, p = st["tf"], h["strategy"], h["params"]
    data = PR.Data(H2.CleanHistory(hist) if hid in CLEAN else hist, tf, PR.UNIVERSE)
    (dev0, dev1), (oos0, oos1) = st["split"]["dev"], st["split"]["oos"]
    grid = FAM.combos(PR._family(fam))
    is_runs = [(g, PR.run(data, fam, g, t0=dev0, t1=dev1)) for g in grid]
    oos = PR.run(data, fam, p, t0=oos0, t1=oos1)
    reg_sha = reg.runs(hid).get("oos", {}).get("trades_sha")
    canon = PR._sha(PR._trade_dicts(oos))
    legacy = PR._sha(PR._trade_dicts(PR.run_single_legacy_order(data, fam, p, t0=oos0, t1=oos1,
                                                                  symbols=list(data.bars))))
    zero = CostScenario("zero", spread_mult=0.0, slip_frac=0.0, commission_per_lot=0.0, swap_mult=0.0)
    oos_g = PR.run(data, fam, p, t0=oos0, t1=oos1, scenario=zero)
    oos_s = PR.run(data, fam, p, t0=oos0, t1=oos1, scenario=STRESS)
    srs = [float(np.mean(PR._r(tr)) / np.std(PR._r(tr), ddof=1)) for _, tr in is_runs
           if len(tr) >= 3 and np.std(PR._r(tr), ddof=1) > 0]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else None
    wk = O.weekly_matrix([(np.array([t.exit_t for t in tr], np.int64), PR._r(tr)) for _, tr in is_runs], dev0, dev1)
    sel_is = next(tr for g, tr in is_runs if g == p)
    common = dict(n_trials=trials["total_trials_lower_bound"], var_sr=var_sr, n_grid=len(grid), grid_matrix=wk,
                  extra_n={"oos_family": trials["global_oos_family"]}, n_boot=n_boot)
    rep = V.validate_trades(f"{label} — OOS", [t.entry_t for t in oos], PR._r(oos),
                            exit_t=[t.exit_t for t in oos], symbols=[t.symbol for t in oos],
                            r_gross=PR._r(oos_g), gross_entry_t=[t.entry_t for t in oos_g], **common)
    rep_is = V.validate_trades(f"{label} — разработка (IS, выбранные параметры)", [t.entry_t for t in sel_is],
                               PR._r(sel_is), exit_t=[t.exit_t for t in sel_is], **common)
    srep = st.get("report") or {}
    rep.update({"hypothesis_id": hid, "family": fam, "tf": tf, "params": p, "status": h["status"],
                "split": {"dev": [PR._iso(dev0), PR._iso(dev1)], "oos": [PR._iso(oos0), PR._iso(oos1)]},
                "reproduction": {"registry_trades_sha": reg_sha, "canonical_sha": canon, "legacy_sha": legacy,
                                 "matches": reg_sha in (canon, legacy), "symbols": sorted(data.bars),
                                 "clean_history": hid in CLEAN},
                "stress_mean_r": float(np.mean(PR._r(oos_s))) if oos_s else None,
                "random_control_p95": (srep.get("random_control") or {}).get("p95"),
                "grid_size": len(grid)})
    return {"oos": rep, "is": rep_is}


def shadow_evidence(path, contour: str, n_boot: int) -> dict:
    con = V.ro_connect(path)
    rows = con.execute("SELECT variant_id, tf, family, policy, symbol, entry_t, exit_t, r, cost_r FROM trades "
                       "WHERE contour=? AND status='closed' AND r IS NOT NULL", (contour,)).fetchall()
    versions = [r[0] for r in con.execute("SELECT DISTINCT version FROM variants WHERE contour=?", (contour,))]
    nvar = {r[0]: r[1] for r in con.execute("SELECT tf, COUNT(*) FROM variants WHERE contour=? GROUP BY tf",
                                            (contour,))}
    con.close()
    total_var = int(sum(nvar.values()))
    out = {"contour": contour, "versions": versions, "variants": nvar, "by_tf": {}}
    for tf in sorted({r[1] for r in rows}, key=_tf_order):
        rr = [r for r in rows if r[1] == tf]
        et = np.array([r[5] for r in rr], np.int64)
        xt = np.array([r[6] for r in rr], np.int64)
        x = np.array([r[7] for r in rr], float)
        g = np.array([r[7] + (r[8] or 0.0) for r in rr], float)
        vid = np.array([r[0] for r in rr])
        pooled = V.validate_trades(f"Shadow {contour} {tf}: все варианты", et, x, exit_t=xt, r_gross=g,
                                   n_trials=nvar.get(tf, 1), extra_n={"all_variants": total_var}, n_boot=n_boot)
        res = {"pooled": pooled}
        if contour == "replay":
            days = np.unique(xt // V.DAY_S)
            pos = {d: i for i, d in enumerate(days.tolist())}
            names = sorted(set(vid.tolist()))
            col = {v: j for j, v in enumerate(names)}
            mat = np.zeros((len(days), len(names)))
            np.add.at(mat, ([pos[d] for d in (xt // V.DAY_S).tolist()], [col[v] for v in vid.tolist()]), x)
            pooled["pbo"] = V.pbo(mat)
            pooled["verdict"] = V.verdict(pooled)
            best, best_t = None, -np.inf
            for v in names:
                xv = x[vid == v]
                if len(xv) >= 3 and xv.std(ddof=1) > 0:
                    tv = xv.mean() / xv.std(ddof=1) * np.sqrt(len(xv))
                    if tv > best_t:
                        best, best_t = v, tv
            if best is not None:
                mk = vid == best
                fam = next(r[2] for r in rr if r[0] == best)
                pol = next(r[3] for r in rr if r[0] == best)
                b = V.validate_trades(f"Shadow replay {tf}: лучший вариант ({fam}, {pol})", et[mk], x[mk],
                                      exit_t=xt[mk], r_gross=g[mk], n_trials=nvar.get(tf, 1),
                                      extra_n={"all_variants": total_var}, grid_matrix=mat, n_boot=n_boot)
                b["variant_id"] = best
                res["best_variant"] = b
        out["by_tf"][tf] = res
    return out


def cmd_evidence(a) -> dict:
    reg, hist = RORegistry(a.registry), ROHistory(a.history)
    trials = V.registry_trials(reg.path)
    rep = {"generated_at": _now(), "trials": trials, "mt5": {}, "shadow": {}, "external": {}}
    for hid, label in {**ADMITTED, **LEADS}.items():
        t0 = time.time()
        rep["mt5"][hid] = mt5_hypothesis(hist, reg, hid, label, trials, a.n_boot)
        print(f"[ok] {label}: {time.time() - t0:.0f} с, воспроизведение "
              f"{rep['mt5'][hid]['oos']['reproduction']['matches']}", flush=True)
    for contour in ("replay", "shadow"):
        rep["shadow"][contour] = shadow_evidence(a.shadow, contour, a.n_boot)
        print(f"[ok] Shadow {contour}", flush=True)
    for spec in a.trades or []:
        name, path = spec.split("=", 1)
        d = V.read_csv(path)
        gp = Path(path).with_name(Path(path).stem + "-gross.csv")
        g = V.read_csv(gp) if gp.exists() else None
        r = V.validate_trades(name, d["entry_t"], d["r"], exit_t=d.get("exit_t"), symbols=d.get("symbol"),
                              r_gross=g["r"] if g else d.get("r_gross"),
                              gross_entry_t=g["entry_t"] if g else None, n_trials=trials["total_trials_lower_bound"],
                              extra_n={"oos_family": trials["global_oos_family"]}, n_boot=a.n_boot)
        if "r_stress" in open(path, encoding="utf-8").readline():
            import csv as _csv
            with open(path, encoding="utf-8") as f:
                rs = [float(x["r_stress"]) for x in _csv.DictReader(f) if x.get("r_stress")]
            r["stress_mean_r"] = float(np.mean(rs)) if rs else None
        r["source_csv"] = str(path)
        rep["external"][name] = r
        print(f"[ok] {name}", flush=True)
    _write(rep, "evidence", evidence_md(rep))
    return rep


def _all_rows(rep):
    for v in rep["mt5"].values():
        yield v["oos"]
        yield v["is"]
    for v in rep["external"].values():
        yield v
    for c in rep["shadow"].values():
        for tf, v in c["by_tf"].items():
            yield v["pooled"]
            if v.get("best_variant"):
                yield v["best_variant"]


def evidence_md(rep: dict) -> str:
    t = rep["trials"]
    out = ["# Проверка достоверности имеющихся результатов", "",
           f"Создан {rep['generated_at']}. Испытаний в реестре (нижняя граница): {t['total_trials_lower_bound']}; "
           f"OOS-проверок (глобальное семейство): {t['global_oos_family']}. Всё — только чтение.", "",
           "## Сводка (R на сделку)", "", V.HEAD]
    out += [V.row_md(r) for r in _all_rows(rep)]
    out += ["", "DSR в таблице — при полном числе испытаний (для Shadow — при числе вариантов таймфрейма). "
            "«нужно набл.» — сделок этого ряда при той же волатильности и той же доле независимых наблюдений.", ""]
    out.append("## Подробности")
    out.append("")
    for r in _all_rows(rep):
        d = r.get("dsr") or {}
        out.append(f"### {r['name']} — {r['verdict']['label']}")
        out.append("")
        rp = r.get("reproduction")
        if rp:
            out.append(f"* воспроизведение сделок реестра: {'совпало' if rp['matches'] else 'НЕ совпало'} "
                       f"(хеш {str(rp['registry_trades_sha'])[:12]}…); период OOS {r['split']['oos'][0]}…"
                       f"{r['split']['oos'][1]}; параметры {json.dumps(r['params'], ensure_ascii=False)}")
        if r.get("stress_mean_r") is not None:
            out.append(f"* стресс-издержки: среднее {r['stress_mean_r']:+.4f} R")
        if r.get("random_control_p95") is not None:
            out.append(f"* случайный вход (контроль), 95-й перцентиль среднего: {r['random_control_p95']:+.4f} R")
        c = r.get("cost")
        if c:
            out.append(f"* gross {c['gross_mean']:+.4f} R → net {c['net_mean']:+.4f} R")
        ne = r["neff"]
        out.append(f"* сделок {ne['n']}, кластеров (день входа) {ne.get('clusters')}, эффект плана "
                   f"{V._f(ne.get('design_effect'), 2, False)}, n_eff {ne['n_eff']:.0f}"
                   + (f", групп пересекающихся удержаний {ne['overlap_groups']}" if ne.get("overlap_groups") else ""))
        if d.get("applicable"):
            parts = [f"N={d['total']['n_trials']}: {V._f(d['total']['dsr'], 3, False)}"]
            for k in ("grid", "oos_family", "all_variants"):
                if d.get(k):
                    parts.append(f"{k} N={d[k]['n_trials']}: {V._f(d[k]['dsr'], 3, False)}")
            out.append(f"* DSR — {'; '.join(parts)} (дисперсия Sharpe: {d['var_sr_source']}); PSR(0) "
                       f"{V._f(d['total']['psr0'], 3, False)}; MinTRL против нуля {V._f(d.get('min_trl_vs_zero'), 0, False)}")
        p = r.get("pbo") or {}
        out.append(f"* PBO: {V._f(p['pbo'], 2, False)} ({p['n_configs']} вариантов, {p['splits']} разбиений)"
                   if p.get("applicable") else f"* PBO: неприменимо — {p.get('reason')}")
        ms = r.get("min_sample") or {}
        if ms.get("applicable"):
            out.append(f"* минимальная выборка при текущей волатильности (σ = {ms['sd']:.3f} R, среднее "
                       f"{ms['mean']:+.4f} R): {ms['n_independent_ci']} независимых ≈ {ms['n_raw_ci']} сделок"
                       + (f" ≈ {ms['years_ci']:.1f} лет при текущей частоте" if ms.get("years_ci") else "")
                       + f"; с мощностью 80 % — {ms['n_raw_power']} сделок")
        else:
            out.append(f"* минимальная выборка: {ms.get('reason')}")
        out.append("* не выполнено: " + (", ".join(V.CRIT_RU.get(k, k) for k in r["verdict"]["failed"]) or "—"))
        out.append("")
    return "\n".join(out) + "\n"


# ============================================================================================ общее
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write(rep: dict, kind: str, md: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (OUT / f"{kind}-{stamp}.json").write_text(json.dumps(V._jsonable(rep), ensure_ascii=False, indent=1),
                                              encoding="utf-8")
    (OUT / f"{kind}-{stamp}.md").write_text(md, encoding="utf-8")
    print(f"[ok] {OUT / f'{kind}-{stamp}.md'}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--registry", default=str(V.default_registry()))
    ap.add_argument("--history", default=str(MT5 / "history.db"))
    ap.add_argument("--shadow", default=str(MT5 / "shadow.db"))
    ap.add_argument("--n-boot", type=int, default=V.N_BOOT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dir")
    d.add_argument("path")
    d.add_argument("--trials", type=int, default=None)
    d.add_argument("--lab", action="store_true", help="добавить DSR при всех испытаниях реестра")
    d.add_argument("--out", default=None)
    sub.add_parser("usage")
    e = sub.add_parser("evidence")
    e.add_argument("--trades", action="append", help="ИМЯ=CSV сделок (entry_t, exit_t, symbol, r[, r_gross, r_stress])")
    a = ap.parse_args(argv)
    if a.cmd == "dir":
        rep = V.validate_dir(a.path, n_trials=a.trials, registry=a.registry if a.lab else None, out=a.out,
                             n_boot=a.n_boot)
        print(V.markdown(rep))
        print(f"[ok] {rep.get('out')}")
    elif a.cmd == "usage":
        cmd_usage(a)
    else:
        cmd_evidence(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
