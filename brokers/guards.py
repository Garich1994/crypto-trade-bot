"""Защитные проверки внешних учебных контуров. Любое несоответствие — блокировка исполнения.

MT5 Demo (перед КАЖДОЙ торговой операцией):
1. владелец включил контур: `MT5_DEMO_EXECUTION=1`;
2. владелец указал конкретный разрешённый номер счёта: `MT5_DEMO_ALLOWED_LOGIN` (одно число);
3. терминал подключён именно к этому счёту (`account_info().login`);
4. `account_info().trade_mode == ACCOUNT_TRADE_MODE_DEMO` (реальный и конкурсный счёт — отказ);
5. сервер — из разрешённого списка (`MT5_DEMO_ALLOWED_SERVERS`, по умолчанию только `MetaQuotes-Demo`);
6. в терминале и на счёте разрешена автоторговля (иначе сервер всё равно откажет — проверяем заранее);
7. `BROKER_MODE` не `live` (режима реальной торговли нет; строка live в окружении — признак ошибки конфигурации).

Alpaca Paper: базовый адрес торгового API — только `https://paper-api.alpaca.markets`; адрес live
(`api.alpaca.markets`) заблокирован в коде независимо от настроек; контур включается `ALPACA_PAPER_EXECUTION=1`.
"""
from __future__ import annotations

import os
from urllib.parse import urlparse

MT5_DEFAULT_SERVERS = ("MetaQuotes-Demo",)
ALPACA_PAPER_HOST = "paper-api.alpaca.markets"
ALPACA_LIVE_HOSTS = ("api.alpaca.markets",)


class GuardDenied(PermissionError):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


def _env(name: str, env=None) -> str:
    return ((env if env is not None else os.environ).get(name) or "").strip()


def _no_live(env=None) -> None:
    if _env("BROKER_MODE", env).lower() == "live":
        raise GuardDenied("LIVE_MODE", "BROKER_MODE=live: реальная торговля не реализована, внешнее исполнение заблокировано")


# ------------------------------------------------------------------------------------------------------------ MT5
def mt5_allowed_servers(env=None) -> tuple[str, ...]:
    raw = _env("MT5_DEMO_ALLOWED_SERVERS", env)
    return tuple(s.strip() for s in raw.split(",") if s.strip()) or MT5_DEFAULT_SERVERS


def mt5_check_account(account, *, demo_mode_const: int, env=None, require_enabled: bool = True,
                      terminal=None) -> dict:
    """account — объект/словарь account_info(). Возвращает краткое описание (без имени и e-mail владельца)."""
    _no_live(env)
    if require_enabled and _env("MT5_DEMO_EXECUTION", env) != "1":
        raise GuardDenied("NOT_ENABLED", "внешнее демо-исполнение MT5 не включено владельцем (MT5_DEMO_EXECUTION≠1)")
    if account is None:
        raise GuardDenied("NO_ACCOUNT", "терминал не подключён к счёту")
    get = (lambda k: account.get(k)) if isinstance(account, dict) else (lambda k: getattr(account, k, None))
    allowed = _env("MT5_DEMO_ALLOWED_LOGIN", env)
    if not allowed.isdigit():
        raise GuardDenied("NO_ALLOWED_LOGIN", "владелец не указал разрешённый демо-счёт (MT5_DEMO_ALLOWED_LOGIN)")
    if str(get("login")) != allowed:
        raise GuardDenied("WRONG_LOGIN", "терминал подключён не к разрешённому демо-счёту")
    if get("trade_mode") != demo_mode_const:
        raise GuardDenied("NOT_DEMO", "счёт не демонстрационный (ACCOUNT_TRADE_MODE ≠ DEMO) — исполнение запрещено")
    server = str(get("server") or "")
    if server not in mt5_allowed_servers(env):
        raise GuardDenied("WRONG_SERVER", f"сервер {server!r} не в списке разрешённых")
    if get("trade_allowed") is False or get("trade_expert") is False:
        raise GuardDenied("TRADING_OFF", "на счёте запрещена торговля или автоторговля")
    if terminal is not None:
        tget = (lambda k: terminal.get(k)) if isinstance(terminal, dict) else (lambda k: getattr(terminal, k, None))
        if tget("trade_allowed") is False:
            raise GuardDenied("TERMINAL_ALGO_OFF", "в терминале выключена кнопка «Алготорговля»")
    return {"login_tail": allowed[-3:], "server": server, "mode": "demo", "currency": get("currency"),
            "leverage": get("leverage")}


# --------------------------------------------------------------------------------------------------------- Alpaca
def alpaca_trading_base(url: str, *, env=None, require_enabled: bool = True) -> str:
    """Проверить и вернуть базовый адрес торгового API. Только paper; live — отказ всегда."""
    _no_live(env)
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host in ALPACA_LIVE_HOSTS:
        raise GuardDenied("LIVE_ENDPOINT", "адрес реальной торговли Alpaca заблокирован")
    if p.scheme != "https" or host != ALPACA_PAPER_HOST:
        raise GuardDenied("NOT_PAPER", f"разрешён только https://{ALPACA_PAPER_HOST}")
    if require_enabled and _env("ALPACA_PAPER_EXECUTION", env) != "1":
        raise GuardDenied("NOT_ENABLED", "исполнение Alpaca Paper не включено владельцем (ALPACA_PAPER_EXECUTION≠1)")
    return f"https://{ALPACA_PAPER_HOST}"
