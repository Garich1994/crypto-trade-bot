"""Воспроизводимая проверка отсутствия заглядывания вперёд (look-ahead) для ВСЕХ семейств MT5 Strategy Lab.

Метод — усечённая история против полной: для точки отсечения k правило, посчитанное на барах 0..k−1 (и на
соседних инструментах, усечённых по тому же моменту времени), обязано дать ровно те же условия на барах
0..k−1, что и на полной истории. Любое расхождение означает, что значение на баре t зависело от баров после t.
То же для сделок: сделки, закрытые до отсечения, на усечённой истории совпадают с полными (симулятор не
использует будущие бары для входа и выхода). Для пар — то же по времени выхода.

Эквивалентная формулировка: изменение будущих баров не меняет прошлых решений. Проверка выполняется на
синтетических рядах в тестах (`tests/test_mt5_quant_p0.py`) и на реальных барах хранилища
(`scripts/mt5_quant_audit.py lookahead`).
"""
from __future__ import annotations

import numpy as np

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research.simulator import simulate, simulate_pair


def _cut_universe(uni: dict[str, F.Bars], t_last: int) -> dict[str, F.Bars]:
    out = {}
    for s, b in uni.items():
        n = int(np.searchsorted(b.t, t_last, side="right"))
        out[s] = b.cut(n)
    for b in out.values():
        b.cache["universe"] = out
    return out


def signal_params(fam_name: str) -> list[dict]:
    fam = FAM.PAIR_FAMILY if fam_name == FAM.PAIR_FAMILY.name else FAM.FAMILIES[fam_name][0]
    return fam.combos()


def check_family(uni: dict[str, F.Bars], fam_name: str, params: dict, cuts: list[int], symbols=None) -> dict:
    """Сравнить условия правила на полной и усечённой истории. `cuts` — индексы отсечения в ряду символа."""
    _, fn = FAM.FAMILIES[fam_name]
    sig_p = {k: v for k, v in params.items() if k not in ("stop_atr", "rr")}
    out = {"family": fam_name, "params": sig_p, "checked": 0, "mismatch": 0, "examples": []}
    for s in symbols or list(uni):
        b = uni[s]
        lo, sh = fn(b, sig_p)
        for k in cuts:
            if k < 2 or k > len(b):
                continue
            cu = _cut_universe(uni, int(b.t[k - 1]))
            lo2, sh2 = fn(cu[s], sig_p)
            out["checked"] += 1
            bad = np.flatnonzero((lo[:k] != lo2) | (sh[:k] != sh2))
            if len(bad):
                out["mismatch"] += 1
                if len(out["examples"]) < 3:
                    out["examples"].append({"symbol": s, "cut": int(k), "first_bad_index": int(bad[0]),
                                            "bad_count": int(len(bad))})
    return out


def check_simulator(b: F.Bars, long: np.ndarray, short: np.ndarray, costs, *, stop_atr: float, rr: float,
                    max_bars: int, cuts: list[int]) -> dict:
    full = simulate(b, long, short, costs, stop_atr=stop_atr, rr=rr, max_bars=max_bars)
    out = {"checked": 0, "mismatch": 0}
    for k in cuts:
        bc = b.cut(k)
        part = simulate(bc, long[:k], short[:k], costs, stop_atr=stop_atr, rr=rr, max_bars=max_bars)
        a = [t.to_dict() for t in full if t.exit_i < k - 1]
        c = [t.to_dict() for t in part if t.exit_i < k - 1 and t.reason != "end"]
        out["checked"] += 1
        if a != c:
            out["mismatch"] += 1
    return out


def check_pair(a: F.Bars, b: F.Bars, ca, cb, params: dict, cuts_t: list[int], max_bars: int) -> dict:
    kw = dict(n=params["n"], z_in=params["z_in"], max_bars=max_bars, **FAM.PAIR_EXIT)
    full = simulate_pair(a, b, ca, cb, **kw)
    out = {"checked": 0, "mismatch": 0}
    for t_cut in cuts_t:
        na, nb = int(np.searchsorted(a.t, t_cut, side="right")), int(np.searchsorted(b.t, t_cut, side="right"))
        part = simulate_pair(a.cut(na), b.cut(nb), ca, cb, **kw)
        last = min(int(a.t[na - 1]), int(b.t[nb - 1]))
        x = [t for t in full if t["exit_t"] < last]
        y = [t for t in part if t["exit_t"] < last]
        out["checked"] += 1
        if x != y:
            out["mismatch"] += 1
    return out


def real_data_check(hist, symbols, tfs, *, n_cuts: int = 2, seed: int = 7) -> dict:
    """Все семейства × сочетания параметров условий × таймфреймы на реальных барах; отсечения — случайные
    точки во второй половине ряда (seed фиксирован)."""
    from brokers.mt5.research import protocol as PR
    rng = np.random.default_rng(seed)
    rep: dict = {"seed": seed, "n_cuts": n_cuts, "results": [], "totals": {"checked": 0, "mismatch": 0}}
    for tf in tfs:
        data = PR.Data(hist, tf, symbols)
        if not data.bars:
            continue
        cuts = {s: sorted(rng.integers(len(b) // 2, len(b) - 5, size=n_cuts).tolist()) for s, b in data.bars.items()}
        for name, (fam, _) in FAM.FAMILIES.items():
            if not PR.tf_allowed(fam, tf):
                continue
            seen = []
            for p in fam.combos():
                if p in seen:
                    continue
                seen.append(p)
                r = {"tf": tf, **_check_cuts(data.bars, name, p, cuts)}
                rep["results"].append(r)
                rep["totals"]["checked"] += r["checked"]
                rep["totals"]["mismatch"] += r["mismatch"]
        if PR.tf_allowed(FAM.PAIR_FAMILY, tf):
            for pa, pb in FAM.PAIRS.values():
                if pa not in data.bars or pb not in data.bars:
                    continue
                for p in FAM.PAIR_FAMILY.combos():
                    t_cuts = [int(data.bars[pa].t[k]) for k in cuts[pa]]
                    r = {"tf": tf, "family": FAM.PAIR_FAMILY.name, "pair": f"{pa}/{pb}", "params": p,
                         **check_pair(data.bars[pa], data.bars[pb], data.costs(pa), data.costs(pb), p, t_cuts,
                                      FAM.PAIR_MAX_BARS.get(tf, 60))}
                    rep["results"].append(r)
                    rep["totals"]["checked"] += r["checked"]
                    rep["totals"]["mismatch"] += r["mismatch"]
        # симулятор: одно правило на каждом символе (выходы из сетки), отсечения те же
        for s, b in data.bars.items():
            lo, sh = FAM.donchian_breakout(b, {"n": 20})
            r = check_simulator(b, lo, sh, data.costs(s), stop_atr=1.5, rr=2.5, max_bars=FAM.MAX_BARS[tf],
                                cuts=cuts[s])
            rep["results"].append({"tf": tf, "family": "simulator", "symbol": s, **r})
            rep["totals"]["checked"] += r["checked"]
            rep["totals"]["mismatch"] += r["mismatch"]
        print(tf, rep["totals"], flush=True)
    return rep


def _check_cuts(uni, name, p, cuts_by_sym) -> dict:
    agg = {"family": name, "params": p, "checked": 0, "mismatch": 0, "examples": []}
    for s in uni:
        r = check_family(uni, name, p, cuts_by_sym[s], symbols=[s])
        agg["checked"] += r["checked"]
        agg["mismatch"] += r["mismatch"]
        agg["examples"] += r["examples"][: 3 - len(agg["examples"])]
    return agg
