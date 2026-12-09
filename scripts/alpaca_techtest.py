"""Техническая проверка исполнения Alpaca Paper (ОТПРАВЛЯЕТ ДЕМО-ЗАЯВКИ на paper-счёт). Запускает только владелец.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/alpaca_techtest.py [--symbol SPY] [--env-file PATH]

Что произойдёт: 2 технические позиции по 1 акции ETF (≈ 600 USD, стоп 0,5 %, тейк 1 %), обе сразу закрываются;
paper-деньги, комиссий и реальных денег нет. Рынок США должен быть открыт (09:30–16:00 по Нью-Йорку, 14:30–21:00 UTC, будни).
Нужно ввести ДА. Результат — в ~/cp-private/alpaca/techtest-<время>.json (вне git); ключи нигде не печатаются.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.alpaca import techtest  # noqa: E402
from brokers.alpaca.http import AlpacaHTTP, AlpacaNotConfigured, keys_from_env  # noqa: E402
from scripts.alpaca_probe import default_env_file, read_env_file  # noqa: E402


def main() -> int:
    for st in (sys.stdout, sys.stderr):                  # консоль Windows может быть не UTF-8
        if hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="SPY", choices=techtest.ALLOWED)
    ap.add_argument("--env-file", default=str(default_env_file()))
    ap.add_argument("--out", default=str(Path.home() / "cp-private" / "alpaca"))
    a = ap.parse_args()
    env = {**os.environ, **read_env_file(Path(a.env_file)), "ALPACA_PAPER_EXECUTION": "1"}
    env.pop("BROKER_MODE", None)
    try:
        key, secret = keys_from_env(env)
    except AlpacaNotConfigured as e:
        print(f"[x] {e}")
        return 2
    print("Техническая проверка Alpaca PAPER: будут отправлены 2 демо-заявки по 1 акции", a.symbol,
          "(обе закрываются сразу). Реальных денег нет, адрес реальной торговли заблокирован в коде.")
    if input("Введите ДА для запуска (любой другой ответ — отмена): ").strip() != "ДА":
        print("Отменено, ничего не отправлено.")
        return 1
    r = techtest.run(AlpacaHTTP(key, secret), Path(a.out), symbol=a.symbol, env=env)
    for c in r["checks"]:
        print(("OK  " if c["ok"] else "НЕТ ") + c["name"])
    if not r["passed"]:
        print(f"Проверка НЕ пройдена: {r.get('failed_at')} — {r.get('error')}")
        if r.get("leftovers_note"):
            print(r["leftovers_note"])
    else:
        print("Все 7 проверок пройдены. Эксперименты Alpaca всё равно выключены до отдельного разрешения.")
    p = Path(a.out) / f"techtest-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json"
    p.write_text(json.dumps(r, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print("Сохранено (вне git):", p)
    return 0 if r["passed"] else 3


if __name__ == "__main__":
    sys.exit(main())
