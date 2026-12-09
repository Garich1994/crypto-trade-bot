"""Проспективная проверка кандидатов на НОВЫХ котировках MT5 (режим наблюдения, внутренняя симуляция).

Правила — как у перспективных проверок проекта (backtest_engine/prospective.py):
* регистрация до данных: начало наблюдения — строго в будущем, на границе бара таймфрейма;
* конец фиксирован заранее: начало + 90 дней; минимум 30 сделок; меньше — «мало данных», не «успех»;
* параметры, издержки и код — те, что прошли OOS (code_hash сохраняется; при изменении кода — новая регистрация);
* только виртуальные сделки по закрытым барам (тот же симулятор, что в исследовании). Ордеров нет.

Пересчёт детерминирован: каждый шаг заново проигрывает правило по барам [начало, последний закрытый бар],
поэтому результат воспроизводим и не зависит от того, как часто запускался цикл.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import BASE, SymbolCosts
from brokers.mt5.research.simulator import simulate
from brokers.mt5.client import TF_SECONDS

MIN_DAYS = 90.0
MIN_TRADES = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    hypothesis_id TEXT PRIMARY KEY, family TEXT NOT NULL, tf TEXT NOT NULL, params TEXT NOT NULL,
    symbols TEXT NOT NULL, code_hash TEXT NOT NULL, registered_at INTEGER NOT NULL, start_t INTEGER NOT NULL,
    end_t INTEGER NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    hypothesis_id TEXT NOT NULL, at INTEGER NOT NULL, last_bar_t INTEGER, trades INTEGER NOT NULL,
    expectancy_r REAL, sum_r REAL, win_rate REAL, trades_sha TEXT, body TEXT NOT NULL
);
"""


class ForwardError(Exception):
    pass


class ForwardJournal:
    def __init__(self, path: str | Path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def register(self, hyp: dict, study: dict) -> dict:
        """Кандидат из реестра (статус confirmed_oos, источник MT5) → наблюдение с ближайшего будущего бара."""
        if hyp["status"] != "confirmed_oos":
            raise ForwardError("в наблюдение переходят только гипотезы, подтверждённые OOS")
        if study.get("source") != PR.SOURCE:
            raise ForwardError("гипотеза не из исследования MT5")
        tf = study["tf"]
        step = TF_SECONDS[tf]
        now = int(self.clock())
        start = (now // step + 1) * step
        end = start + int(MIN_DAYS * 86400)
        with self._db() as con:
            if con.execute("SELECT 1 FROM candidates WHERE hypothesis_id=?", (hyp["hypothesis_id"],)).fetchone():
                raise ForwardError("кандидат уже в наблюдении")
            con.execute("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (hyp["hypothesis_id"], hyp["strategy"], tf, json.dumps(hyp["params"]),
                         json.dumps(study["symbols"]), hyp["code_hash"], now, start, end, "observing"))
        return {"hypothesis_id": hyp["hypothesis_id"], "start_t": start, "end_t": end}

    def candidates(self) -> list[dict]:
        with self._db() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM candidates ORDER BY registered_at")]
        for r in rows:
            r["params"], r["symbols"] = json.loads(r["params"]), json.loads(r["symbols"])
        return rows

    def evaluate(self, hist, *, fx=None) -> list[dict]:
        out = []
        now = int(self.clock())
        for c in self.candidates():
            if c["code_hash"] != PR.code_hash():
                body = {"status": "code_changed", "note": "код исследования изменился — нужна новая регистрация"}
                out.append({"hypothesis_id": c["hypothesis_id"], **body})
                continue
            trades, last_bar = [], None
            for s in c["symbols"]:
                spec = hist.spec(s)
                rows = [r for r in hist.bars(s, c["tf"]) if not r.get("tz_uncertain")]
                if spec is None or len(rows) < F.WARMUP + 10:
                    continue
                b = F.from_rows(s, c["tf"], rows)
                a = int(np.searchsorted(b.t, c["start_t"]))
                z = int(np.searchsorted(b.t, c["end_t"]))
                if a >= len(b):
                    continue
                last_bar = max(last_bar or 0, int(b.t[-1]))
                fam_name = c["family"]
                if fam_name == FAM.PAIR_FAMILY.name:
                    continue                                   # пары: отдельный учёт (обе ноги) — не в этой версии
                _, fn = FAM.FAMILIES[fam_name]
                p = c["params"]
                lo, sh = fn(b, {k: v for k, v in p.items() if k not in ("stop_atr", "rr")})
                tr = simulate(b, lo, sh, SymbolCosts(spec, b.spread, BASE, fx=fx), stop_atr=p["stop_atr"],
                              rr=p["rr"], max_bars=FAM.MAX_BARS[c["tf"]], start_i=a, end_i=z)
                trades += [t for t in tr if t.exit_t <= int(b.t[-1]) + TF_SECONDS[c["tf"]]]
            rs = np.array([t.r for t in trades])
            days = max(0.0, (min(now, c["end_t"]) - c["start_t"]) / 86400)
            status = ("waiting_start" if now < c["start_t"] else
                      "observing" if now < c["end_t"] else
                      "insufficient_data" if len(rs) < MIN_TRADES else
                      "passed" if rs.mean() > 0 else "failed")
            body = {"hypothesis_id": c["hypothesis_id"], "family": c["family"], "tf": c["tf"], "status": status,
                    "days": round(days, 1), "min_days": MIN_DAYS, "trades": len(rs), "min_trades": MIN_TRADES,
                    "expectancy_r": round(float(rs.mean()), 4) if len(rs) else None,
                    "sum_r": round(float(rs.sum()), 3) if len(rs) else 0.0,
                    "win_rate": round(float(np.mean(rs > 0)), 4) if len(rs) else None,
                    "start_t": c["start_t"], "end_t": c["end_t"], "last_bar_t": last_bar,
                    "note": "виртуальные сделки по новым барам; ордера не отправляются"}
            sha = PR._sha([t.to_dict() for t in trades])
            with self._db() as con:
                con.execute("INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?)",
                            (c["hypothesis_id"], now, last_bar, len(rs), body["expectancy_r"], body["sum_r"],
                             body["win_rate"], sha, json.dumps(body, ensure_ascii=False)))
                if status in ("passed", "failed", "insufficient_data"):
                    con.execute("UPDATE candidates SET status=? WHERE hypothesis_id=?", (status, c["hypothesis_id"]))
            out.append(body)
        return out
