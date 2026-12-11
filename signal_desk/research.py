"""Историческая проверка аналитических стратегий (research, НЕ live): Trend Pullback, Breakout, Reversal/Range и
базовое правило EMA20/50, обе стороны (SHORT — гипотетически: на споте короткая позиция не открывается).

Методика (зафиксирована до прогона, параметры стратегий v1 не подбирались):
- признаки причинные (`strategies.table`): решение на закрытии свечи i, вход — по открытию свечи i+1;
- выход — первое касание стопа или цели (обе в одной свече — стоп; гэп — по открытию), иначе через 48 свечей;
- одна позиция на (стратегия, направление, монета, ТФ) одновременно; сценарии с риском вне лимитов не считаются;
- хронологическое деление: первые 70% периода — train, последние 30% — test (по времени свечи решения);
- раздельно: качество прогноза (цель раньше стопа; направление через 12 свечей против базовой частоты),
  результат до издержек (R), результат после издержек по тарифам Gemini (базовый — профиль счёта; остальные —
  ГИПОТЕТИЧЕСКИЕ, для счёта не подтверждены) и проскальзывание — ПРЕДПОЛОЖЕНИЕ (исторического спреда нет);
- сравнение с базовым правилом и с «купить и держать» на тех же периодах.
Данные: архив Binance spot (Source Policy: research) и история Gemini (private_research, только владелец).
"""
from __future__ import annotations

import math
import time
import uuid

import numpy as np

from signal_desk import strategies as S

SPLIT = 0.7
SLIP_SIDE = 0.0007            # ПРЕДПОЛОЖЕНИЕ: ½ спреда 10 б.п. + задержка 2 б.п. на сторону (как engine.DEFAULT_SPREAD_BPS)


def fee_scenarios() -> list[dict]:
    from economics.fees import GEMINI
    t = {x.min_30d_volume_usd: x for x in GEMINI.tiers}
    return [
        {"id": "gemini_base_taker", "fee_side": t[0].taker, "hypothetical": False,
         "text": f"Gemini базовый уровень, taker {t[0].taker * 100:.2f}% — текущий профиль демосчёта"},
        {"id": "gemini_base_maker", "fee_side": t[0].maker, "hypothetical": True,
         "text": f"Gemini базовый уровень, maker {t[0].maker * 100:.2f}% — ГИПОТЕТИЧЕСКИ (лимитные заявки, исполнение "
                 "не гарантировано; стоп обычно исполняется как taker)"},
        {"id": "gemini_10k_taker", "fee_side": t[10_000].taker, "hypothetical": True,
         "text": f"Gemini уровень $10K/30 дней, taker {t[10_000].taker * 100:.2f}% — ГИПОТЕТИЧЕСКИ"},
        {"id": "gemini_75k_taker", "fee_side": t[75_000].taker, "hypothetical": True,
         "text": f"Gemini уровень $75K/30 дней, taker {t[75_000].taker * 100:.2f}% — ГИПОТЕТИЧЕСКИ"},
        {"id": "gemini_1m_taker", "fee_side": t[1_000_000].taker, "hypothetical": True,
         "text": f"Gemini уровень $1M/30 дней, taker {t[1_000_000].taker * 100:.2f}% — ГИПОТЕТИЧЕСКИ"},
    ]


def trades_for_series(rows: list, tf: str, symbol: str, source: str) -> tuple[list[dict], dict]:
    """Все сделки стратегий по одной серии свечей + базовые частоты направления и «купить и держать» по выборкам."""
    from signal_desk.engine import frame
    df = frame(rows)
    n = len(df)
    if n < S.MIN_BARS + 60:
        return [], {}
    t = S.table(df)
    c = t["c"].to_numpy()
    o, h, lo = t["o"].to_numpy(), t["h"].to_numpy(), t["l"].to_numpy()
    tt = t["t"].to_numpy()
    t0, t1 = int(tt[S.MIN_BARS]), int(tt[-1])
    split_t = t0 + int((t1 - t0) * SPLIT)
    fut = np.full(n, np.nan)
    fut[:-S.HORIZON] = c[S.HORIZON:]
    bars = np.column_stack([tt, o, h, lo, c, t["v"].to_numpy()])
    out = []
    for s, p in S.PREFIX.items():
        for d in ("long", "short"):
            fired = np.flatnonzero(t[f"{p}_{d}"].to_numpy(dtype=bool))
            busy = -1
            for i in fired:
                if i <= busy or i >= n - 1:
                    continue
                lv = S.levels_at(t, int(i), s, d)
                if lv is None:
                    continue
                entry_ref, stop, take = lv
                a = S.assess(entry_ref, stop, take, float(t["atr"].iat[i]), d, 0.0)
                if a["status"] == "BLOCKED BY RISK":
                    continue
                res = S.simulate(bars[i + 1:i + 1 + S.MAX_HOLD].tolist(), d, stop, take)
                if res["outcome"] in ("pending", "no_entry"):
                    if res["outcome"] == "no_entry":
                        out.append({"strategy": s, "direction": d, "tf": tf, "symbol": symbol, "source": source,
                                    "split": "train" if tt[i] < split_t else "test", "outcome": "no_entry"})
                    continue
                busy = int(i) + res["bars"]
                e = res["entry"]
                rec = {"strategy": s, "direction": d, "tf": tf, "symbol": symbol, "source": source,
                       "split": "train" if tt[i] < split_t else "test", "t": int(tt[i]), "outcome": res["outcome"],
                       "entry": e, "stop": stop, "take": take, "exit": res["exit"], "bars": res["bars"],
                       "r_gross": S.r_multiple(d, e, stop, res["exit"]),
                       "dir_ok": (None if math.isnan(fut[i]) else bool((fut[i] > c[i]) if d == "long" else (fut[i] < c[i]))),
                       "rr": a["rr"], "atr": float(t["atr"].iat[i]), "entry_ref": entry_ref}
                out.append(rec)
    ref = {}
    for sp, (a_, b_) in (("train", (t0, split_t)), ("test", (split_t, t1))):
        m = (tt >= a_) & (tt < b_)
        idx = np.flatnonzero(m)
        valid = idx[~np.isnan(fut[idx])]
        ref[sp] = {"bars": int(len(idx)), "up_rate": float(np.mean(fut[valid] > c[valid])) if len(valid) else None,
                   "down_rate": float(np.mean(fut[valid] < c[valid])) if len(valid) else None,
                   "buy_hold": float(c[idx[-1]] / o[idx[0]] - 1) if len(idx) else None,
                   "start": int(tt[idx[0]]) if len(idx) else None, "end": int(tt[idx[-1]]) if len(idx) else None}
    return out, ref


def _stats(tr: list[dict], scen: list[dict]) -> dict:
    done = [x for x in tr if x["outcome"] in ("target", "stop", "time")]
    n = len(done)
    out = {"n": n, "no_entry": sum(1 for x in tr if x["outcome"] == "no_entry")}
    if not n:
        return out
    rg = np.array([x["r_gross"] for x in done])
    dirs = [x["dir_ok"] for x in done if x["dir_ok"] is not None]
    out.update(hit_rate=round(sum(x["outcome"] == "target" for x in done) / n, 4),
               time_exits=sum(x["outcome"] == "time" for x in done),
               dir_acc=round(float(np.mean(dirs)), 4) if dirs else None,
               avg_r_gross=round(float(rg.mean()), 4), sum_r_gross=round(float(rg.sum()), 2),
               t_gross=round(float(rg.mean() / (rg.std(ddof=1) / math.sqrt(n))), 2) if n > 2 and rg.std(ddof=1) > 0 else None,
               pf_gross=round(float(rg[rg > 0].sum() / -rg[rg < 0].sum()), 3) if (rg < 0).any() else None,
               avg_risk_pct=round(float(np.mean([abs(x["entry"] - x["stop"]) / x["entry"] for x in done]) * 100), 3))
    nets = {}
    for sc in scen:
        cs = sc["fee_side"] + SLIP_SIDE
        rn = np.array([S.r_multiple(x["direction"], x["entry"], x["stop"], x["exit"], cs) for x in done])
        passing = [x for x in done if S.assess(x["entry_ref"], x["stop"], x["take"], x["atr"], x["direction"], cs)["status"]
                   not in ("BLOCKED BY COSTS", "BLOCKED BY RISK")]
        rp = np.array([S.r_multiple(x["direction"], x["entry"], x["stop"], x["exit"], cs) for x in passing])
        nets[sc["id"]] = {"avg_r_net": round(float(rn.mean()), 4), "sum_r_net": round(float(rn.sum()), 2),
                          "n_pass_cost_filter": len(passing),
                          "avg_r_net_pass": round(float(rp.mean()), 4) if len(rp) else None}
    out["net"] = nets
    return out


def verdict(test: dict, train: dict) -> str:
    n = test.get("n", 0)
    if n < 30:
        return "недостаточно сделок"
    g, tg = test.get("avg_r_gross", 0), test.get("t_gross")
    base = ((test.get("net") or {}).get("gemini_base_taker") or {}).get("avg_r_net")
    if g <= 0 or (tg is not None and tg < 2):
        return "нет устойчивого преимущества до издержек"
    if base is None or base <= 0:
        return "до издержек плюс, после базовых издержек Gemini — минус"
    if train.get("avg_r_gross", 0) <= 0:
        return "плюс только на test — неустойчиво"
    return "плюс после базовых издержек на test (не доказательство; нужна проверка вперёд)"


def summarize(trades: list[dict], refs: dict, scen: list[dict]) -> dict:
    keys = sorted({(x["source"], x["tf"], x["strategy"], x["direction"]) for x in trades})
    table, detail = [], []
    for src, tf, s, d in keys:
        grp = [x for x in trades if (x["source"], x["tf"], x["strategy"], x["direction"]) == (src, tf, s, d)]
        st = {sp: _stats([x for x in grp if x["split"] == sp], scen) for sp in ("train", "test")}
        v = verdict(st["test"], st["train"])
        base_rate = [r[sp]["up_rate" if d == "long" else "down_rate"] for (rs, rtf, _), r in refs.items()
                     if rs == src and rtf == tf for sp in ("test",) if r.get(sp, {}).get("up_rate") is not None]
        for sp in ("train", "test"):
            x = st[sp]
            table.append({"source": src, "tf": tf, "strategy": s, "direction": d, "split": sp, "n": x.get("n", 0),
                          "hit_rate": x.get("hit_rate"), "dir_acc": x.get("dir_acc"), "avg_r_gross": x.get("avg_r_gross"),
                          "t_gross": x.get("t_gross"), "pf_gross": x.get("pf_gross"), "avg_risk_pct": x.get("avg_risk_pct"),
                          "avg_r_net_base": ((x.get("net") or {}).get("gemini_base_taker") or {}).get("avg_r_net"),
                          "net": x.get("net"), "verdict": v if sp == "test" else "—",
                          "base_dir_rate_test": round(float(np.mean(base_rate)), 4) if base_rate and sp == "test" else None})
        detail.append({"source": src, "tf": tf, "strategy": s, "direction": d, "stats": st, "verdict": v})
    bh = {}
    for (src, tf, sym), r in refs.items():
        for sp in ("train", "test"):
            if r.get(sp, {}).get("buy_hold") is not None:
                bh.setdefault(f"{src}:{tf}:{sp}", []).append(r[sp]["buy_hold"])
    buy_hold = {k: {"avg_return": round(float(np.mean(v)), 4), "symbols": len(v)} for k, v in bh.items()}
    return {"table": table, "detail": detail, "buy_hold": buy_hold,
            "periods": {f"{k[0]}:{k[1]}:{k[2]}": {sp: {"start": v[sp]["start"], "end": v[sp]["end"], "bars": v[sp]["bars"]}
                                                  for sp in ("train", "test")} for k, v in refs.items()}}


def load_binance(path: str, symbols: dict, tfs: tuple) -> dict:
    """Архив Binance spot (HistoryStore). Source Policy: research разрешён для binance/spot — проверяется явно."""
    from market_data import source_policy
    from market_data.history import HistoryStore
    source_policy.check("binance", "research", "spot")
    hs = HistoryStore(path)
    out = {}
    for sym, bsym in symbols.items():
        for tf in tfs:
            cs = hs.query("binance", "spot", bsym, tf)
            if cs:
                out[(sym, tf)] = [[c.open_time, c.open, c.high, c.low, c.close, c.volume] for c in cs]
    return out


def run(series: dict, source: str, journal=None, note: str = "") -> dict:
    """series: {(symbol, tf): rows}. Возвращает сводку; при journal — сохраняет как mode='historical'."""
    t0 = time.time()
    scen = fee_scenarios()
    trades, refs = [], {}
    for (sym, tf), rows in series.items():
        tr, ref = trades_for_series(rows, tf, sym, source)
        trades += tr
        if ref:
            refs[(source, tf, sym)] = ref
    res = summarize(trades, refs, scen)
    params = {"source": source, "series": {f"{s}:{tf}": len(r) for (s, tf), r in series.items()},
              "split": SPLIT, "max_hold": S.MAX_HOLD, "horizon": S.HORIZON, "slip_side_assumption": SLIP_SIDE,
              "fee_scenarios": scen, "strategies": {k: v["version"] for k, v in S.STRATEGIES.items()},
              "seconds": round(time.time() - t0, 1),
              "note": note or ("ИСТОРИЧЕСКАЯ ПРОВЕРКА (не live): вход по открытию следующей свечи, train 70% / test 30% по "
                               "времени, проскальзывание — предположение, альтернативные тарифы — гипотетические")}
    if journal is not None:
        journal.save_research("rs_" + uuid.uuid4().hex[:12], params, res)
    return {"params": params, "results": res}
