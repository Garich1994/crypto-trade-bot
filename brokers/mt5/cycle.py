"""Автономный цикл учебной торговли на демо-счёте MT5 (контур `mt5_demo`) для правил Strategy Lab.

ВНИМАНИЕ: гипотезы исследования MT5 (семейства brokers/mt5/research/families.py) этот цикл НЕ исполняет —
их исполняет торговый отдел `brokers/mt5/desk.py` (обе стороны, режимы experimental/validated, журнал решений).
Рабочий запуск — scripts/mt5_demo_cycle.py (торговый отдел).

Один шаг цикла (`step`, запускается по расписанию на компьютере с терминалом):
1. Состояние: терминал подключён, счёт ДЕМО (иначе шаг останавливается), аварийная остановка.
2. Сверка журнала с терминалом (только чтение у брокера).
3. Допущенные стратегии — строго по правилам Strategy Lab, все условия сразу:
   - гипотеза в статусе `confirmed_oos` (подтверждена вне выборки);
   - исследование выполнено на данных ЭТОГО сервера MT5 (`source` = `mt5:<сервер>`) и этом таймфрейме;
   - символ включён в исследование;
   - владелец выдал стратегии право `paper` (`trading_permission`) — программа выдать его не может.
   Нет допущенных стратегий — нет сделок (сделки ради активности не совершаются).
4. Для каждой допущенной стратегии и символа: условие на последнем ЗАКРЫТОМ баре → решение
   (стоп = цена − stop_atr·ATR, тейк = цена + rr·(цена − стоп), минимальный лот; только long — как в Strategy Lab).
   Один бар — одно решение (id решения содержит время бара: повтор шага не создаёт новую сделку).
5. Режимы:
   - `observe` (по умолчанию): решения записываются как «кандидаты», заявки не отправляются;
   - `execute`: только если владелец задал `MT5_DEMO_EXECUTION=1`, `MT5_DEMO_ALLOWED_LOGIN=<номер демо-счёта>` и
     `MT5_DEMO_AUTOCYCLE=1`; каждая заявка проходит все проверки `MT5DemoEngine` (демо, сервер, счёт, лимиты
     владельца, свежесть котировки, риск).
6. Выход по времени (`max_bars` стратегии) — закрытие своих позиций; стоп и тейк стоят у брокера.
7. Состояние шага пишется в JSON (для панели владельца) — без номера счёта.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from brokers.guards import GuardDenied
from brokers.mt5.client import TF_SECONDS, MT5Unavailable
from brokers.mt5.demo_engine import Decision, DemoBlocked
from brokers.mt5.research.families import FAMILIES as RESEARCH_FAMILIES
from brokers.mt5.research.families import PAIR_FAMILY
from strategy_lab import features as fx
from strategy_lab import strategies as st

AGENTS = ("strategy_lab", "risk_manager", "execution_agent", "financial_controller")
RESEARCH_PAIR = PAIR_FAMILY.name


def mode(env=None) -> str:
    e = env if env is not None else os.environ
    on = lambda k: (e.get(k) or "").strip() == "1"  # noqa: E731
    return "execute" if on("MT5_DEMO_EXECUTION") and on("MT5_DEMO_AUTOCYCLE") and \
        (e.get("MT5_DEMO_ALLOWED_LOGIN") or "").strip().isdigit() else "observe"


def admitted(registry, server: str, tf: str) -> list[dict]:
    """Допущенные гипотезы: confirmed_oos + исследование на данных этого сервера MT5 + право paper от владельца."""
    out = []
    for h in registry.hypotheses():
        if h.get("status") != "confirmed_oos":
            continue
        study = registry.study(h["study_id"]) or {}
        if study.get("source") != f"mt5:{server}" or study.get("tf") != tf:
            continue
        if registry.trading_permission(h["strategy"], h["strategy_version"]) != "paper":
            continue
        if h["strategy"] in RESEARCH_FAMILIES or h["strategy"] == RESEARCH_PAIR:
            continue        # семейства исследования MT5 исполняет торговый отдел (brokers/mt5/desk.py): одноимённая
            #                 стратегия Strategy Lab (например momentum) — другое правило, подменять нельзя
        params = h["params"] if isinstance(h["params"], dict) else json.loads(h["params"])
        out.append({"hypothesis_id": h["hypothesis_id"], "strategy": h["strategy"], "version": h["strategy_version"],
                    "params": params, "symbols": list(study.get("symbols") or [])})
    return out


class DemoCycle:
    def __init__(self, client, engine, registry, *, env=None, tf: str = "1h", status_path: str | Path | None = None,
                 history_bars: int = 1000):
        self.c, self.eng, self.reg = client, engine, registry
        self.env = env if env is not None else os.environ
        self.tf, self.history_bars = tf, history_bars
        self.status_path = Path(status_path) if status_path else None

    def _features(self, symbol: str):
        now = int(self.c.clock())
        span = int(self.history_bars * TF_SECONDS[self.tf] * 7 / 5) + 7 * 86400   # выходные без баров
        rows = [[b["open_time_ms"], b["open"], b["high"], b["low"], b["close"], b["tick_volume"]]
                for b in self.c.candles(symbol, self.tf, now - span, now) if b["closed"]]
        if len(rows) < fx.DEFAULT_WARMUP + 50:
            raise MT5Unavailable(f"{symbol}: мало истории ({len(rows)} баров)")
        return fx.compute(rows, symbol, self.tf)

    def _decision(self, h: dict, symbol: str, f, t: int, spec) -> Decision:
        price, atr = float(f.close[t]), float(f.atr[t])
        p = h["params"]
        sl = price - float(p.get("stop_atr", 1.5)) * atr
        tp = price + float(p.get("rr", 2.0)) * (price - sl)
        digits = int(getattr(spec, "digits", 5) if not isinstance(spec, dict) else spec.get("digits", 5))
        did = f"{h['hypothesis_id']}:{symbol}:{int(f.open_time[t])}"
        return Decision(did, symbol, "buy", float(getattr(spec, "volume_min", None) or spec["volume_min"]),
                        round(sl, digits), round(tp, digits), f"{h['strategy']}@{h['version']}",
                        f"{st.get(h['strategy']).title}: условие на закрытии бара "
                        f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(f.open_time[t] / 1000))} UTC",
                        AGENTS)

    def _time_exits(self, hyps: dict) -> list:
        out = []
        now_ms = int(self.c.clock() * 1000)
        for it in self.eng.ledger.intents(("open",)):
            hid = it["decision_id"].split(":")[0]
            h = hyps.get(hid)
            max_bars = int((h or {}).get("params", {}).get("max_bars", 48))
            if now_ms - it["created_ms"] >= max_bars * TF_SECONDS[self.tf] * 1000:
                out.append(self.eng.close(it["decision_id"], reason=f"выход по времени: {max_bars} баров")["status"])
        return out

    def step(self) -> dict:
        md = mode(self.env)
        rep = {"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.c.clock())), "mode": md,
               "tf": self.tf, "admitted": [], "candidates": [], "actions": [], "blocked": [], "errors": [],
               "real_money": False}
        status = self.c.status()
        acc = status.get("account") or {}
        rep["account"] = {k: acc.get(k) for k in ("server", "mode", "currency", "balance", "equity")}
        rep["terminal_connected"] = status.get("connected")
        if acc.get("mode") != "demo":
            rep["stopped"] = "счёт не демонстрационный — цикл остановлен"
            return self._save(rep)
        rep["kill_switch"] = self.eng.ks.state()
        try:
            rep["reconcile"] = self.eng.reconcile()
        except Exception as e:  # noqa: BLE001 — сверка не должна ронять цикл; новые сделки тогда не открываются
            rep["errors"].append(f"сверка: {type(e).__name__}: {e}")
            return self._save(rep)
        hyps = admitted(self.reg, acc.get("server") or "", self.tf)
        rep["admitted"] = [{k: h[k] for k in ("hypothesis_id", "strategy", "version", "symbols")} for h in hyps]
        if not hyps:
            rep["idle_reason"] = ("нет допущенных стратегий: нужна гипотеза confirmed_oos на истории этого сервера MT5 "
                                  "и право paper от владельца; сделки ради активности не совершаются")
        if md == "execute":
            try:
                rep["time_exits"] = self._time_exits({h["hypothesis_id"]: h for h in hyps})
            except (DemoBlocked, GuardDenied) as e:
                rep["blocked"].append({"stage": "time_exit", "code": e.code, "reason": str(e)})
        for h in hyps:
            if h["strategy"] not in st.STRATEGIES:
                # семейства исследования MT5 (brokers/mt5/research) проходят сначала проспективное наблюдение;
                # их исполнение в демо-цикле не подключено — гипотеза не торгуется, а не «падает»
                rep["blocked"].append({"hypothesis_id": h["hypothesis_id"], "strategy": h["strategy"],
                                       "code": "NOT_WIRED", "reason": "исполнение этого семейства в демо-цикле "
                                       "не подключено (сначала проспективное наблюдение и решение владельца)"})
                continue
            strat = st.get(h["strategy"])
            for sym in h["symbols"]:
                try:
                    f = self._features(sym)
                    t = len(f) - 1
                    if not bool(strat.mask(f, h["params"])[t]):
                        continue
                    d = self._decision(h, sym, f, t, self.c.mt5.symbol_info(sym))
                except (MT5Unavailable, ValueError) as e:
                    rep["errors"].append(f"{sym}: {e}")
                    continue
                cand = {"decision_id": d.decision_id, "symbol": sym, "strategy": d.strategy, "reason": d.reason,
                        "volume": d.volume, "sl": d.sl, "tp": d.tp}
                rep["candidates"].append(cand)
                if md != "execute":
                    continue
                if self.eng.ks.engaged:
                    rep["blocked"].append({**cand, "code": "KILL_SWITCH"})
                    continue
                try:
                    r = self.eng.open(d)
                    rep["actions"].append({**cand, "status": r["status"]})
                except (DemoBlocked, GuardDenied) as e:
                    rep["blocked"].append({**cand, "code": e.code, "reason": str(e)})
        rep["report"] = {k: v for k, v in self.eng.report().items() if k in ("balance", "equity", "net_pnl", "fees",
                                                                             "swaps", "max_drawdown_pct")}
        return self._save(rep)

    def _save(self, rep: dict) -> dict:
        if self.status_path:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
            os.replace(tmp, self.status_path)
        return rep
