"""Alpaca Shadow Desk — один проход ВИРТУАЛЬНОГО отдела акций/ETF США. Заявок нет: ни на paper-счёт, ни куда-либо ещё.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/alpaca_shadow_cycle.py --once
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/alpaca_shadow_cycle.py --report

--once    календарь биржи и дневные свечи IEX (только чтение) → виртуальные исполнения → оценка → ребалансировка
          по расписанию → сверка. Повтор в тот же день ничего не дублирует. Задание Windows создаёт владелец
          (docs/ALPACA_SHADOW_DESK.md). В том же проходе — профиль CORE (портфельные модели, docs/CORE_PORTFOLIO.md):
          свои книги и таблицы core_*, корпоративные действия Alpaca (только чтение); новых параметров нет.
--report  результаты из журнала, без сети.

Ключи Paper — из ~/cp-private/alpaca.env(.txt) тем же загрузчиком, что у scripts/alpaca_probe.py; нигде не печатаются.
Журнал — ~/cp-private/alpaca/shadow_desk.db (вне git); строка о каждом проходе — в shadow_desk.log рядом.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.alpaca import shadow_desk as SD  # noqa: E402
from brokers.alpaca.http import AlpacaHTTP, AlpacaNotConfigured, keys_from_env  # noqa: E402

LOCK_STALE_S = 2 * 3600


class Busy(RuntimeError):
    pass


class FileLock:
    """Один проход за раз (задание могло наложиться на ручной запуск). Замок старше 2 ч считается брошенным."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and time.time() - path.stat().st_mtime > LOCK_STALE_S:
            path.unlink(missing_ok=True)
        try:
            self.fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise Busy("другой проход Alpaca Shadow ещё работает") from None
        os.write(self.fd, str(os.getpid()).encode())

    def release(self) -> None:
        os.close(self.fd)
        self.path.unlink(missing_ok=True)


def brief(summary: dict) -> list[dict]:
    return [{k: b.get(k) for k in ("strategy_id", "kind", "equity_usd", "net_pnl_usd", "return_pct", "max_drawdown_pct",
                                   "open_total", "closed_trades", "last_mark_session")} for b in summary["books"]]


def brief_core(rep: dict | None, summary: dict) -> dict | None:
    """Профиль CORE (портфельные модели, виртуально): итог шага и книги одной строкой журнала прохода."""
    if not rep and not (summary.get("core") or {}).get("books"):
        return None
    rep = rep or {}
    return {"status": rep.get("status"), "fills": rep.get("fills"), "dividends": rep.get("dividends"),
            "rebalances": len(rep.get("rebalances") or []), "waiting": len(rep.get("waiting") or []),
            "reconcile_ok": (rep.get("reconcile") or {}).get("ok"), "error": rep.get("error"),
            "books": [{k: b.get(k) for k in ("strategy_id", "equity_usd", "return_pct", "max_drawdown_pct",
                                             "exposure_pct", "last_mark_session")}
                      for b in (summary.get("core") or {}).get("books") or []]}


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):                  # консоль Windows (cp1252) и pythonw (вывода нет)
        if st is not None and hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    from scripts.alpaca_probe import default_env_file, read_env_file
    ap = argparse.ArgumentParser(description="Alpaca Shadow Desk (виртуально, без заявок)")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true", help="один проход")
    g.add_argument("--report", action="store_true", help="результаты из журнала, без сети")
    ap.add_argument("--journal", default=str(SD.default_path()))
    ap.add_argument("--env-file", default=str(default_env_file()))
    ap.add_argument("--capital", type=float, default=None,
                    help="капитал новой книги (по умолчанию — средства paper-счёта при регистрации книги)")
    ap.add_argument("--half-spread-bps", type=float, default=SD.CostModel.half_spread_bps)
    ap.add_argument("--slippage-bps", type=float, default=SD.CostModel.slippage_bps)
    a = ap.parse_args(argv)
    path = Path(a.journal)
    log = path.with_name("shadow_desk.log")
    if a.report:
        if not path.exists():
            print("[x] журнала Alpaca Shadow ещё нет — сначала --once")
            return 2
        import sqlite3
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            print(json.dumps(SD.summarize(con), ensure_ascii=False, indent=1, default=str))
        finally:
            con.close()
        return 0
    env = {**os.environ, **read_env_file(Path(a.env_file))}
    try:
        key, secret = keys_from_env(env)
    except AlpacaNotConfigured as e:
        print(f"[x] {e}")
        return 2
    try:
        lock = FileLock(path.with_suffix(".lock"))
    except Busy as e:
        print(f"[!] {e}")
        return 4
    journal = SD.ShadowJournal(path)
    try:
        desk = SD.ShadowDesk(SD.MarketSource(AlpacaHTTP(key, secret), env=env), journal, env=env,
                             costs=SD.CostModel(a.half_spread_bps, a.slippage_bps), capital_usd=a.capital)
        try:
            rep = desk.run_once()
            code = 0
        except Exception as e:  # noqa: BLE001 — причина записана в журнал прохода; ключи в текст ошибки не попадают
            rep, code = {"status": "error", "error": type(e).__name__, "detail": str(e)[:300]}, 3
        out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "status": rep.get("status"),
               "last_session": rep.get("last_session"), "stale_symbols": rep.get("stale_symbols"),
               "fills": rep.get("fills"), "canceled": rep.get("canceled"), "marks": rep.get("marks"),
               "rebalances": rep.get("rebalances"), "waiting": rep.get("waiting"),
               "reconcile_ok": (rep.get("reconcile") or {}).get("ok"), "error": rep.get("error"),
               "books": brief(summ := SD.summarize(journal.con)), "core": brief_core(rep.get("core"), summ)}
    finally:
        journal.close()
        lock.release()
    line = json.dumps(out, ensure_ascii=False, default=str)
    print(line)
    with log.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
