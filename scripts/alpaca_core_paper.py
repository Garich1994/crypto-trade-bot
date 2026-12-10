"""Alpaca CORE Paper — портфельный контур на ОТДЕЛЬНОМ paper-счёте. По умолчанию ТОЛЬКО РАСЧЁТ (dry-run): чтение
счёта, позиций, заявок, спецификаций и цен; ни одной заявки, ни одной записи.

    python scripts/alpaca_core_paper.py dry-run            # план: цели, текущие позиции, заявки, которые БЫЛИ БЫ
    python scripts/alpaca_core_paper.py approve            # владелец: показ плана + ввод ДА → файл утверждённых лимитов
    python scripts/alpaca_core_paper.py run --execute      # проход ребалансировки (только с утверждёнными лимитами)
    python scripts/alpaca_core_paper.py status             # состояние журнала, остановки, сверка (только чтение)
    python scripts/alpaca_core_paper.py stop               # аварийная остановка CORE (свой файл) + отмена заявок CORE
    python scripts/alpaca_core_paper.py flatten            # владелец, ДА: продать все позиции CORE (выход в деньги)
    python scripts/alpaca_core_paper.py resume             # владелец, ДА: снять остановку/заморозку CORE

Ключи счёта CORE — в отдельном личном файле ``~/cp-private/alpaca_core.env`` (или ``.env.txt``) вне git; создаёт его
владелец. Если файла нет, расчёт (dry-run, status) читает счёт SATELLITE (``alpaca.env``) — только чтение, и план
помечается «общий счёт: исполнение запрещено». Ключи, номер и id счёта не печатаются.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.alpaca import portfolio_paper as CP  # noqa: E402
from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError, AlpacaNotConfigured, keys_from_env  # noqa: E402
from brokers.guards import GuardDenied  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from scripts.alpaca_probe import default_env_file, read_env_file  # noqa: E402

SIDE_RU = {"buy": "покупка", "sell": "продажа"}
SKIP_RU = {"below_min_order": "меньше минимальной заявки", "below_min_order_after_caps": "после лимитов меньше минимума",
           "not_tradable": "не торгуется", "no_price": "нет цены", "max_orders_per_run": "лимит числа заявок",
           "rounds_below_min_order": "после округления меньше минимума", "integer_shares": "целые акции: 0"}
CAP_RU = {"max_weight": "потолок веса бумаги", "max_gross": "потолок суммарных вложений", "cash_floor": "запас денег",
          "budget_usd": "бюджет CORE", "max_turnover": "оборот за проход", "cash_available": "деньги без плеча",
          "max_orders_per_run": "число заявок за проход"}


def core_env_file(base: Path | None = None) -> Path:
    base = base or Path.home() / "cp-private"
    p = base / "alpaca_core.env"
    return p if p.exists() or not (base / "alpaca_core.env.txt").exists() else base / "alpaca_core.env.txt"


def paths(d: Path) -> dict:
    return {"journal": d / "core_paper.db", "ks": d / "core_paper.killswitch.json",
            "approval": d / "core_paper_limits.json"}


def _http(env_file: Path) -> tuple[AlpacaHTTP, dict]:
    env = {**os.environ, **read_env_file(env_file)}
    key, secret = keys_from_env(env)
    return AlpacaHTTP(key, secret), env


def satellite_fp(sat_env: Path) -> str | None:
    """Отпечаток счёта SATELLITE (только GET /v2/account). Нет файла ключей SATELLITE — 'no-satellite-keys'."""
    if not sat_env.exists():
        return "no-satellite-keys"
    try:
        h, env = _http(sat_env)
        return CP.account_fingerprint(CP.CoreReader(h, env=env).account())
    except (AlpacaNotConfigured, AlpacaHTTPError, AlpacaNetworkError, GuardDenied):
        return None


def public(r: dict) -> dict:
    """Отчёт без отпечатка счёта (номер и id счёта в отчёт не попадают вовсе)."""
    return {k: v for k, v in r.items() if k != "account_fingerprint"}


def print_report(r: dict, *, shared_note: str | None = None, out=print) -> None:
    a, p, st = r["account"], r["plan"], r["ledger"]
    out(f"CORE Paper ({CP.LABEL}). Реальных денег нет; режим: {r.get('mode')}; заявок отправлено: {r.get('orders_sent', 0)}")
    if shared_note:
        out(shared_note)
    out(f"Счёт paper: статус {a['status']}, средства ≈ {a['equity'] or 0:,.0f} USD, деньги ≈ {a['cash'] or 0:,.0f} USD "
        f"(номер счёта не показывается)")
    out(f"Рынок открыт: {'да' if r['market']['is_open'] else 'нет'}; сессия {r['today']}; пересмотр по расписанию: "
        f"{'да' if r['schedule']['due'] else 'нет'} ({r['schedule']['reason']})")
    out(f"Стратегия: {r['strategy']['id']} v{r['strategy']['version']}; журнал CORE: NAV {st['nav']}, деньги "
        f"{st['cash']}, вложено {st['invested']}, просадка {st['drawdown_pct']}%, заморозка: {'да' if st['frozen'] else 'нет'}")
    rec = r["reconciliation_before"]
    out(f"Сверка счёта с журналом CORE: {'чисто' if rec['ok'] else 'есть расхождения'}; чужие позиции "
        f"{rec['foreign_positions']}, чужие открытые заявки {rec['foreign_open_orders']}, расхождения {rec['mismatch']}")
    out(f"Бюджет расчёта {p['sizing_base']:,.2f} USD; вложено сейчас {p['gross_now']:.1%}, цель {p['gross_target']:.1%}")
    out(f"{'Бумага':6} {'вес цели':>9} {'после лим.':>10} {'цена':>9} {'источник':>11} {'сейчас USD':>11} "
        f"{'цель USD':>9}  заявка")
    for s, row in p["rows"].items():
        o = row.get("order")
        what = (f"{SIDE_RU[o['side']]} {o['qty']:.6f}".rstrip("0").rstrip(".") + f" ≈ {o['est_usd']:,.2f} USD" if o else
                f"нет ({SKIP_RU.get(row['skip'], row['skip'] or 'цель достигнута')})")
        out(f"{s:6} {row['target_weight_raw']:>9.2%} {row['target_weight']:>10.2%} {row['price'] or 0:>9.2f} "
            f"{row['price_source'] or '-':>11} {row['current_usd']:>11,.2f} {row['target_usd']:>9,.2f}  {what}")
    out(f"Заявки, которые были бы отправлены ({len(p['orders'])}): сначала продажи, затем покупки; оборот "
        f"{p['turnover_usd']:,.2f} USD; лимитная цена — не хуже котировки на {r['limits']['limit_collar_bps']:g} б.п.")
    for o in p["orders"]:
        out(f"  {o['client_order_id']}: {SIDE_RU[o['side']]} {o['qty_str']} {o['symbol']} лимит {o['limit_price']:.2f} "
            f"(≈ {o['est_usd']:,.2f} USD)")
    if p["binding"]:
        out("Сработавшие лимиты CORE: " + "; ".join(f"{CAP_RU.get(b['code'], b['code'])}" for b in p["binding"]))
    out(f"План {'полный' if p['complete'] else 'частичный — остаток в следующую сессию'}.")
    if r["blocks"]:
        out("Исполнение сейчас было бы остановлено:")
        for b in r["blocks"]:
            out(f"  [{b['code']}] {b['detail']}")
    out(r["fees_note"])


def build(args, *, write: bool) -> dict:
    d = Path(args.dir)
    P = paths(d)
    sat_env = Path(args.satellite_env_file)
    core_env = Path(args.env_file) if args.env_file else core_env_file()
    shared_note = None
    env_file = core_env
    if not core_env.exists():
        if write:
            raise SystemExit(f"[x] нет файла ключей отдельного paper-счёта CORE ({core_env}). См. docs/OWNER_CORE_PAPER.md")
        env_file = sat_env
        shared_note = ("Внимание: файла ключей CORE нет — читается paper-счёт SATELLITE (только чтение). Исполнение на "
                       "этом счёте запрещено; нужен отдельный paper-счёт.")
    h, env = _http(env_file)
    approval, approval_err = None, None
    try:
        approval = CP.load_approval(P["approval"])
    except CP.CoreBlocked as e:
        approval_err = e.msg
    limits = approval["limits_obj"] if approval else CP.CoreLimits()
    if getattr(args, "limits", None):
        limits = CP.CoreLimits.from_dict({**CP.CoreLimits().to_dict(),
                                          **json.loads(Path(args.limits).read_text(encoding="utf-8"))})
    journal = CP.CoreJournal(P["journal"], readonly=not write)
    core = CP.CorePaper(CP.CoreReader(h, env=env), journal, KillSwitch(P["ks"]), limits)
    return {"P": P, "http": h, "env": env, "core": core, "approval": approval, "approval_err": approval_err,
            "shared_note": shared_note, "sat_fp": satellite_fp(sat_env), "limits": limits}


def ask(prompt: str) -> str:
    return input(prompt)


def cmd_dry_run(args) -> int:
    ctx = build(args, write=False)
    r = ctx["core"].dry_run(approval_path=ctx["P"]["approval"], satellite_fp=ctx["sat_fp"])
    if args.json:
        print(json.dumps(public(r), ensure_ascii=False, indent=1, default=str))
    else:
        print_report(r, shared_note=ctx["shared_note"])
    if args.save:
        out = Path(args.dir) / f"core_dryrun-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(public(r), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print("Сохранено (вне git):", out)
    return 0


def cmd_approve(args) -> int:
    ctx = build(args, write=False)
    r = ctx["core"].dry_run(satellite_fp=ctx["sat_fp"])
    print_report(r)
    print("\nЛимиты CORE к утверждению (OWNER_CAPS исполнителя SATELLITE не меняются):")
    for k, v in ctx["limits"].to_dict().items():
        print(f"  {k} = {v}")
    print("Утверждение НЕ отправляет заявок. Заявки возможны только командой run --execute в часы работы рынка.")
    try:
        CP.approve_limits(ctx["P"]["approval"], ctx["limits"], account_fp=r["account_fingerprint"],
                          satellite_fp=ctx["sat_fp"], plan=r["plan"],
                          confirm=lambda: ask("Введите ДА, чтобы утвердить эти лимиты CORE (любой другой ответ — отмена): "))
    except CP.CoreBlocked as e:
        print(f"[x] {e}")
        return 3
    print("Лимиты утверждены:", ctx["P"]["approval"])
    return 0


def cmd_run(args) -> int:
    if not args.execute:
        return cmd_dry_run(args)
    ctx = build(args, write=True)
    if ctx["approval"] is None:
        print(f"[x] {ctx['approval_err']}")
        return 2
    try:
        ex = CP.CoreExecutor(ctx["core"], ctx["http"], ctx["P"]["approval"], env=ctx["env"])
        r = ex.run(satellite_fp=ctx["sat_fp"])
    except (CP.CoreBlocked, GuardDenied) as e:
        print(f"[x] {e}")
        return 3
    print_report(r)
    for s in r.get("submitted", []):
        print(f"  {s['client_order_id']}: {s['status']}")
    print("Итог прохода:", r["status"])
    return 0 if r["status"] == "done" else 4


def cmd_status(args) -> int:
    d = Path(args.dir)
    P = paths(d)
    core_env = Path(args.env_file) if args.env_file else core_env_file()
    journal = CP.CoreJournal(P["journal"], readonly=True)
    try:
        approval = CP.load_approval(P["approval"])
        appr = f"утверждены {approval['approved_at']}"
    except CP.CoreBlocked as e:
        approval, appr = None, f"не утверждены ({e.code})"
    limits = approval["limits_obj"] if approval else CP.CoreLimits()
    ks = KillSwitch(P["ks"])
    prices, recon = {}, None
    if core_env.exists() and not args.offline:
        try:
            h, env = _http(core_env)
            reader = CP.CoreReader(h, env=env)
            holdings, _ = journal.positions()
            prices = reader.prices(holdings) if holdings else {}
            recon = CP.reconcile_positions(reader.positions(), holdings, reader.open_orders())
        except (AlpacaNotConfigured, AlpacaHTTPError, AlpacaNetworkError, GuardDenied) as e:
            recon = {"error": type(e).__name__}
    s = CP.status(journal, ks, limits, prices)
    s["limits"] = appr
    s["reconciliation"] = recon if recon is not None else "нет ключей CORE или --offline: сверка со счётом не делалась"
    print(json.dumps(s, ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_stop(args) -> int:
    d = Path(args.dir)
    P = paths(d)
    journal = CP.CoreJournal(P["journal"]) if P["journal"].exists() else None
    st = CP.emergency_stop(KillSwitch(P["ks"]), journal, args.reason)
    print("Аварийная остановка CORE включена (свой файл, SATELLITE не затронут):", P["ks"], "—", st["reason"])
    if P["approval"].exists() and journal is not None:
        try:
            ctx = build(args, write=True)
            ex = CP.CoreExecutor(ctx["core"], ctx["http"], P["approval"], env=ctx["env"])
            print("Отменены заявки CORE:", ex.cancel_open(args.reason)["canceled"])
        except (SystemExit, CP.CoreBlocked, GuardDenied, AlpacaNotConfigured, AlpacaHTTPError, AlpacaNetworkError) as e:
            print(f"[!] отмена заявок не выполнена ({e}); проверьте открытые заявки на панели Alpaca Paper")
    return 0


def cmd_flatten(args) -> int:
    ctx = build(args, write=True)
    if ctx["approval"] is None:
        print(f"[x] {ctx['approval_err']}")
        return 2
    holdings, _ = ctx["core"].journal.positions()
    print("Позиции CORE по журналу:", holdings or "нет")
    if ask("Введите ДА, чтобы продать все позиции CORE (выход в деньги, CORE будет заморожен до resume): ").strip() \
            != CP.APPROVAL_PHRASE:
        print("Отменено, ничего не отправлено.")
        return 1
    try:
        ex = CP.CoreExecutor(ctx["core"], ctx["http"], ctx["P"]["approval"], env=ctx["env"])
        r = ex.flatten(satellite_fp=ctx["sat_fp"])
    except (CP.CoreBlocked, GuardDenied) as e:
        print(f"[x] {e}")
        return 3
    print("Итог:", r["status"], [b["code"] for b in r.get("blocks", [])], r.get("submitted"))
    return 0 if r["status"] == "done" else 4


def cmd_resume(args) -> int:
    ctx = build(args, write=True)
    core = ctx["core"]
    holdings, _ = core.journal.positions()
    state = core.ledger_state(core.reader.prices(holdings) if holdings else {})
    print("Состояние CORE:", {k: state[k] for k in ("nav", "drawdown_pct", "frozen")}, "остановка:", core.ks.state())
    try:
        r = CP.resume(core.journal, core.ks, state=state,
                      confirm=lambda: ask("Введите ДА, чтобы снять остановку и заморозку CORE: "))
    except CP.CoreBlocked as e:
        print(f"[x] {e}")
        return 1
    print("CORE снова в работе; портфель восстановится в ближайший плановый пересмотр:", r)
    return 0


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):                  # консоль Windows может быть не UTF-8
        if hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Alpaca CORE Paper (по умолчанию — только расчёт)")
    ap.add_argument("command", nargs="?", default="dry-run",
                    choices=("dry-run", "approve", "run", "status", "stop", "flatten", "resume"))
    ap.add_argument("--env-file", default=None, help="ключи отдельного paper-счёта CORE (по умолчанию alpaca_core.env)")
    ap.add_argument("--satellite-env-file", default=str(default_env_file()))
    ap.add_argument("--dir", default=str(CP.default_dir()))
    ap.add_argument("--limits", default=None, help="JSON с предлагаемыми лимитами (для dry-run/approve)")
    ap.add_argument("--execute", action="store_true", help="run: отправлять заявки (нужны утверждённые лимиты)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--save", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--reason", default="аварийная остановка CORE владельцем")
    a = ap.parse_args(argv)
    try:
        return {"dry-run": cmd_dry_run, "approve": cmd_approve, "run": cmd_run, "status": cmd_status, "stop": cmd_stop,
                "flatten": cmd_flatten, "resume": cmd_resume}[a.command](a)
    except AlpacaNotConfigured as e:
        print(f"[x] {e}")
        return 2
    except (CP.CoreBlocked, GuardDenied, ValueError) as e:
        print(f"[x] {e}")
        return 3
    except (AlpacaHTTPError, AlpacaNetworkError) as e:
        print(f"[x] Alpaca: {type(e).__name__} {getattr(e, 'status', '')}")
        return 5


if __name__ == "__main__":
    sys.exit(main())
