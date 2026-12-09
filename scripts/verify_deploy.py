"""Проверка работающего приложения после деплоя (запускается ВНУТРИ контейнера бота).

    docker compose exec -T bot python - [--expected-version V] [--quick] < verify_deploy.py

Скрипт передаётся через stdin, поэтому работает и тогда, когда его нет в образе. Он ходит
на http://127.0.0.1:8080 (минуя Caddy; внешний путь проверяет deploy.sh) и ничего не
меняет в данных пользователей: единственная запись — короткая тестовая сессия служебного
пользователя (id 9000000000001), которая в конце отзывается.

Что проверяется (каждая проверка печатает [OK]/[WARN]/[FAIL]):
  версия · настройки владельца и лимитов · live выключен · рыночные данные · сканер ·
  подделка входа отклоняется · вход по подписи работает (токен бота не печатается) ·
  чужие данные недоступны (401/403) · обычный пользователь не может менять режим брокера,
  включать killswitch и открывать админ-эндпоинты · CSP-заголовок · Telegram-бот
  (getMe, нет webhook, пульс приёма сообщений) · копия БД создана и проверена.

Режим без Telegram (TELEGRAM_ENABLED=0 в окружении контейнера, процесс `python -m core.runtime`): проверки
BOT_TOKEN, getMe/webhook и пульса polling печатаются как [SKIP] с причиной (не OK); вход по подписи Telegram
проверяется, если BOT_TOKEN задан (подпись проверяется локально, без обращения к Telegram), иначе тоже [SKIP].
Всё остальное — как в режиме с ботом.

Код выхода: 0 — всё хорошо (WARN и SKIP допустимы), 1 — есть FAIL. Секреты и значения
финансовых лимитов в вывод не попадают (только имена переменных).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8080"
VERIFY_UID = 9000000000001          # служебный id: заведомо не реальный пользователь
REQUIRED_ENV = ("BOT_TOKEN", "DOMAIN")
OWNER_ENV = "OWNER_TELEGRAM_IDS"

_results: list[tuple[str, str, str]] = []

#: Режим с Telegram-ботом (TELEGRAM_ENABLED, по умолчанию 1). Определяется в main() до проверок.
TELEGRAM = True
_NO_TG = "TELEGRAM_ENABLED=0 — режим без Telegram"


def telegram_enabled() -> bool:
    """Как в приложении (core.config.telegram_enabled); старый образ без этой функции — по окружению."""
    try:
        from core.config import telegram_enabled as _te
        return _te()
    except Exception:  # noqa: BLE001
        return os.environ.get("TELEGRAM_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def report(status: str, name: str, detail: str = "") -> None:
    _results.append((status, name, detail))
    mark = {"OK": "[OK]  ", "WARN": "[WARN]", "FAIL": "[FAIL]", "SKIP": "[SKIP]"}[status]
    print(f"{mark} {name}" + (f" — {detail}" if detail else ""), flush=True)


# ------------------------------------------------------------------ HTTP

def http(method: str, path: str, *, headers: dict | None = None, body=None, timeout: float = 15):
    """(status, headers, json|text). Не бросает исключений на HTTP-ошибках."""
    data = None
    h = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    for attempt in range(4):
        req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, status, hdrs = r.read(), r.status, r.headers
        except urllib.error.HTTPError as e:
            raw, status, hdrs = e.read(), e.code, e.headers
        if status != 429 or attempt == 3:   # лимит запросов: подождать и повторить
            break
        try:
            time.sleep(min(float(hdrs.get("Retry-After", "5")), 20))
        except ValueError:
            time.sleep(5)
    try:
        return status, hdrs, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, hdrs, raw.decode("utf-8", "replace")


def sign_init_data(token: str, uid: int) -> str:
    fields = {"auth_date": str(int(time.time())), "query_id": "AAEdeploycheck",
              "user": json.dumps({"id": uid, "first_name": "DeployCheck"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


# ------------------------------------------------------------------ проверки

def check_version(expected: str | None) -> None:
    st, _, d = http("GET", "/api/config")
    if st != 200 or not isinstance(d, dict):
        return report("FAIL", "Версия приложения", f"/api/config вернул {st}")
    ver = str(d.get("version", ""))
    if expected and not ver.startswith(expected):
        return report("FAIL", "Версия приложения", f"работает {ver!r}, ожидалась {expected!r}*")
    report("OK", "Версия приложения", ver)
    st, _, h = http("GET", "/healthz")
    if st == 200 and isinstance(h, dict) and h.get("ok") and h.get("db"):
        report("OK", "Живость (/healthz)", "процесс отвечает, база читается")
    else:
        report("FAIL", "Живость (/healthz)", f"статус {st}: {h}")


ALLOW_UNCONFIGURED = False   # --allow-unconfigured: отсутствие настроек владельца — WARN, а не FAIL


def check_settings() -> None:
    soft = "WARN" if ALLOW_UNCONFIGURED else "FAIL"
    required = REQUIRED_ENV if TELEGRAM else tuple(k for k in REQUIRED_ENV if k != "BOT_TOKEN")
    missing = [k for k in required if not os.environ.get(k, "").strip()]
    if missing:
        report("FAIL", "Обязательные настройки", "не заданы: " + ", ".join(missing))
    else:
        report("OK", "Обязательные настройки", " и ".join(required) + (" заданы" if len(required) > 1 else " задан"))
    if not TELEGRAM:
        report("SKIP", "BOT_TOKEN", f"{_NO_TG}: токен бота не обязателен"
               + ("" if os.environ.get("BOT_TOKEN", "").strip() else " (не задан — вход по подписи Telegram недоступен)"))
    from core import roles
    if roles.owner_ids():
        report("OK", "Владелец", f"{OWNER_ENV}: задан ({len(roles.owner_ids())} id)")
    else:
        report(soft, "Владелец", f"{OWNER_ENV} не задан — действия владельца заблокированы для всех")
    from agents import safety_agent as safety
    st = safety.limits_status()
    if st.get("missing"):
        report(soft, "Лимиты Safety Engine",
               "не заданы: " + ", ".join(st["missing"]) + " — открытие позиций заблокировано")
    else:
        report("OK", "Лимиты Safety Engine", "все обязательные лимиты заданы владельцем")


def check_live_disabled() -> None:
    env_mode = os.environ.get("BROKER_MODE", "paper").strip().lower() or "paper"
    from agents.broker_agent import broker
    mode = broker.current_mode()
    if env_mode == "live" or mode == "live":
        return report("FAIL", "Live trading выключен", "РЕЖИМ LIVE АКТИВЕН")
    if mode == "testnet" or env_mode == "testnet":
        return report("WARN", "Live trading выключен", "live выключен; включён testnet (этим скриптом не менялся)")
    report("OK", "Live trading выключен", f"режим: {mode}")


def _policy_disabled(st: int, d) -> bool:
    return st == 451 and isinstance(d, dict) and d.get("policy_disabled") is True


def _display_allowed() -> bool:
    from core import data_policy
    return data_policy.display_allowed()


def check_source_policy() -> None:
    """Боевая Source Policy: сайт и CSP соответствуют решению владельца (показ/эталон Binance не подтверждены)."""
    from core import data_policy
    st, _, cfg = http("GET", "/api/config")
    md = (cfg or {}).get("market_data") if isinstance(cfg, dict) else None
    expected = data_policy.public_status()
    if st == 200 and isinstance(md, dict) and md.get("display") == expected["display"]             and md.get("reference") == expected["reference"]:
        report("OK", "Source Policy на сайте",
               f"показ {'разрешён' if md['display'] else 'отключён'}, эталон {'разрешён' if md['reference'] else 'отключён'}")
    else:
        report("FAIL", "Source Policy на сайте", f"/api/config: статус {st}, market_data={md}")
    _, hdrs, _ = http("GET", "/")
    pol = hdrs.get("Content-Security-Policy") or hdrs.get("Content-Security-Policy-Report-Only") or ""
    if not expected["display"] and "binance" in pol.lower():
        report("FAIL", "CSP без источников, показ которых не подтверждён", "в connect-src есть Binance")
    elif not expected["display"]:
        report("OK", "CSP без источников, показ которых не подтверждён", "браузер не подключается к Binance")


def check_market() -> None:
    st, _, d = http("GET", "/api/klines?symbol=BTCUSDT&tf=1h&limit=60", timeout=30)
    if not _display_allowed():
        if _policy_disabled(st, d):
            report("OK", "Рыночные данные на сайте", "показ отключён Source Policy (ожидаемо): 451 policy_disabled")
        else:
            report("FAIL", "Рыночные данные на сайте", f"показ должен быть отключён, а /api/klines: статус {st}")
        # Диагностика оператора: сервер достаёт до разрешённого зеркала (результат не показывается пользователям).
        try:
            import asyncio
            from agents.data_agent import get_klines
            from core import data_policy
            with data_policy.purpose("diagnostic"):
                n = len(asyncio.run(get_klines("BTCUSDT", "1h", 60)))
            report("OK", "Связь сервера с разрешённым источником (диагностика)", f"data-api.binance.vision: {n} свечей")
        except Exception as exc:  # noqa: BLE001 — внешний источник может быть недоступен, сайт при этом работает
            report("WARN", "Связь сервера с разрешённым источником (диагностика)", str(exc)[:120])
        return
    if st == 200 and isinstance(d, dict) and d.get("ok") and len(d.get("candles", [])) >= 50:
        report("OK", "Рыночные данные", f"BTCUSDT: {len(d['candles'])} свечей получено с сервера")
    else:
        report("FAIL", "Рыночные данные", f"/api/klines: статус {st}, {str(d)[:120]}")


def check_scanner(timeout: float) -> None:
    if not _display_allowed():
        st, _, d = http("GET", "/api/scan")
        return (report("OK", "Сканер", "отключён Source Policy (ожидаемо): 451 policy_disabled")
                if _policy_disabled(st, d) else report("FAIL", "Сканер", f"должен быть отключён, статус {st}"))
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        st, _, d = http("GET", "/api/scan")
        if st == 200 and isinstance(d, dict) and d.get("findings"):
            return report("OK", "Сканер", f"{len(d['findings'])} пар просканировано, updated_at {d.get('updated_at')}")
        last = "прогрев" if isinstance(d, dict) and d.get("warming") else f"статус {st}"
        time.sleep(8)
    report("FAIL", "Сканер", f"нет результатов за {int(timeout)} с ({last})")


def _no_bot_token() -> bool:
    """Режим без Telegram и BOT_TOKEN не задан: вход по подписи Telegram на сервере не настроен (503)."""
    if TELEGRAM:
        return False
    from core.config import require_bot_token
    try:
        require_bot_token()
        return False
    except RuntimeError:
        return True


def check_auth_and_isolation() -> None:
    no_token = _no_bot_token()
    # 1) Подделки отклоняются.
    for label, payload in (("мусор", "garbage"), ("подпись другого токена", sign_init_data("1:OTHER", VERIFY_UID))):
        st, _, d = http("POST", "/api/auth/webapp", headers={"X-CP-Request": "1"}, body={"init_data": payload})
        if st == 401:
            report("OK", f"Подделка входа отклонена ({label})", "401")
        elif no_token and st == 503:
            report("OK", f"Подделка входа отклонена ({label})", f"503: {_NO_TG}, вход по подписи не настроен")
        else:
            report("FAIL", f"Подделка входа отклонена ({label})", f"статус {st} вместо 401")

    # 2) Без входа личные данные закрыты.
    for path in ("/api/paper/1", "/api/journal/1", "/api/alerts/1", "/api/me/paper"):
        st, _, _ = http("GET", path)
        (report("OK", f"Без входа закрыто: {path}", "401") if st == 401
         else report("FAIL", f"Без входа закрыто: {path}", f"статус {st} вместо 401"))
    st, _, _ = http("POST", "/api/me/paper/open", headers={"X-CP-Request": "1"}, body={})
    (report("OK", "Без входа нельзя открыть позицию", "401") if st == 401
     else report("FAIL", "Без входа нельзя открыть позицию", f"статус {st}"))

    # 3) Настоящий вход по подписи (токен бота остаётся внутри процесса, не печатается).
    from core.config import require_bot_token
    if no_token:
        return report("SKIP", "Вход по подписи Telegram",
                      f"{_NO_TG}, BOT_TOKEN не задан: вход, сессия, изоляция и админ-эндпоинты под входом не проверены")
    token = None
    try:
        st, _, d = http("POST", "/api/auth/webapp", headers={"X-CP-Request": "1"},
                        body={"init_data": sign_init_data(require_bot_token(), VERIFY_UID)})
        token = d.get("token") if isinstance(d, dict) else None
        if st == 200 and token and d.get("role") == "user":
            report("OK", "Вход по подписи Telegram", "служебный пользователь вошёл с ролью user")
        else:
            report("FAIL", "Вход по подписи Telegram", f"статус {st}, роль {d.get('role') if isinstance(d, dict) else '?'}")
            return
        auth = {"Authorization": f"Bearer {token}"}
        st, _, d = http("GET", "/api/me", headers=auth)
        (report("OK", "Сессия распознаётся сервером", f"authenticated, роль {d.get('role')}")
         if st == 200 and d.get("authenticated") else report("FAIL", "Сессия распознаётся сервером", f"{st} {d}"))
        st, _, _ = http("GET", "/api/paper/1", headers=auth)
        (report("OK", "Чужие данные недоступны вошедшему", "403")
         if st == 403 else report("FAIL", "Чужие данные недоступны вошедшему", f"статус {st} вместо 403"))
        st, _, _ = http("POST", "/api/me/paper/open", headers=dict(auth), body={})
        (report("OK", "Запрос без CSRF-заголовка отклонён", "403")
         if st == 403 else report("FAIL", "Запрос без CSRF-заголовка отклонён", f"статус {st}"))
        for path in ("/api/admin/limits", "/api/admin/audit", "/api/admin/health"):
            st, _, _ = http("GET", path, headers=auth)
            (report("OK", f"Админ-эндпоинт закрыт для пользователя: {path}", "403")
             if st == 403 else report("FAIL", f"Админ-эндпоинт закрыт для пользователя: {path}", f"статус {st}"))
    finally:
        if token:
            http("POST", "/api/auth/logout", headers={"Authorization": f"Bearer {token}", "X-CP-Request": "1"}, body={})


def check_forbidden_operations() -> None:
    """Обычный пользователь не может управлять брокером и killswitch (состояние не меняется)."""
    from agents.broker_agent import broker
    from core import roles
    before = (broker.current_mode(), broker.is_killed())
    ok = True
    for label, fn in (("смена режима брокера", lambda: broker.set_mode("testnet", actor_id=VERIFY_UID)),
                      ("killswitch", lambda: broker.engage_killswitch(actor_id=VERIFY_UID))):
        try:
            fn()
            report("FAIL", f"Запрещено обычному пользователю: {label}", "операция ВЫПОЛНИЛАСЬ")
            ok = False
        except broker.BrokerPermissionError:
            report("OK", f"Запрещено обычному пользователю: {label}", "отказ")
    after = (broker.current_mode(), broker.is_killed())
    if before != after:
        report("FAIL", "Состояние брокера не изменилось", f"{before} → {after}")
    elif ok:
        report("OK", "Состояние брокера не изменилось", "режим и killswitch прежние")
    if roles.can(VERIFY_UID, "broker.manage") or roles.can(None, "killswitch.engage"):
        report("FAIL", "Права ролей", "посторонний получил права владельца")


def check_csp() -> None:
    st, hdrs, _ = http("GET", "/")
    pol = hdrs.get("Content-Security-Policy") or hdrs.get("Content-Security-Policy-Report-Only")
    if st == 200 and pol:
        mode = "enforce" if hdrs.get("Content-Security-Policy") else "report-only"
        report("OK", "Content Security Policy", f"заголовок отдаётся ({mode})")
    elif os.environ.get("CSP_MODE", "").strip().lower() == "off":
        report("WARN", "Content Security Policy", "выключена (CSP_MODE=off)")
    else:
        report("FAIL", "Content Security Policy", f"заголовка нет (статус {st})")


def check_telegram() -> None:
    if not TELEGRAM:
        report("SKIP", "Telegram API (getMe, webhook)", f"{_NO_TG}: бот не запускается")
        report("SKIP", "Бот принимает сообщения", f"{_NO_TG}: polling нет")
        from core import health
        deadline, ages = time.time() + 120, {}
        while time.time() < deadline:
            ages = health.ages()
            if ages.get("alerts", 1e9) < 400:
                break
            time.sleep(5)
        if ages.get("alerts", 1e9) < 400:
            report("OK", "Фоновые задачи работают", f"Сторож {ages['alerts']:.0f} с назад")
        else:
            report("FAIL", "Фоновые задачи работают", "нет пульса Сторожа")
        return
    from core.config import require_bot_token
    token = require_bot_token()

    def tg(method: str):
        last = "?"
        for _ in range(3):
            try:
                with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", timeout=10) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                if e.code in (401, 404):
                    break
            except Exception as e:  # noqa: BLE001 — текст исключения может содержать токен
                last = type(e).__name__
            time.sleep(2)
        raise RuntimeError(last)

    try:
        me = tg("getMe")
        if me.get("ok"):
            report("OK", "Telegram: токен принят", f"бот @{me['result'].get('username')}")
        else:
            return report("FAIL", "Telegram: токен принят", "getMe вернул ok=false")
        wh = tg("getWebhookInfo").get("result", {})
        if wh.get("url"):
            report("FAIL", "Telegram: webhook не задан", "задан webhook — long polling работать не будет")
        else:
            report("OK", "Telegram: webhook не задан", f"режим long polling, в очереди {wh.get('pending_update_count', 0)}")
    except RuntimeError as exc:
        return report("FAIL", "Telegram API", f"недоступен ({exc})")

    from core import health
    deadline, ages = time.time() + 120, {}
    while time.time() < deadline:
        ages = health.ages()
        if ages.get("polling", 1e9) < 90 and ages.get("alerts", 1e9) < 400:
            break
        time.sleep(5)
    if ages.get("polling", 1e9) < 90:
        report("OK", "Бот принимает сообщения", f"пульс polling {ages['polling']:.0f} с назад")
    else:
        report("FAIL", "Бот принимает сообщения", "нет свежего пульса polling")
    if ages.get("alerts", 1e9) < 400:
        report("OK", "Фоновые задачи работают", f"Сторож {ages['alerts']:.0f} с назад")
    else:
        report("FAIL", "Фоновые задачи работают", "нет пульса Сторожа")


def check_backup() -> None:
    from core import maintenance
    if not maintenance.enabled():
        return report("WARN", "Резервные копии", "выключены (BACKUP_ENABLED=0)")
    deadline, st = time.time() + 150, {}
    while time.time() < deadline:
        st = maintenance.status()
        if st.get("latest") and st.get("last_verify_ok") and (st.get("latest_age_hours") or 99) < 24:
            break
        time.sleep(5)
    if st.get("latest") and st.get("last_verify_ok"):
        report("OK", "Резервные копии", f"свежая копия {st['latest']} проверена, всего {st['count']}")
    else:
        report("FAIL", "Резервные копии", f"нет проверенной копии младше суток ({st.get('last_error')})")


# Таблицы, строки которых не должны исчезать при перезапуске.
_SNAP_TABLES = ("paper_positions", "paper_balance", "paper_orders", "trades", "alerts",
                "brief_subs", "push_subs")


def snapshot() -> dict:
    from core.db import CORE_DB
    out = {}
    with CORE_DB.connect() as con:
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in _SNAP_TABLES:
            if t in have:
                out[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
    return out


def compare(before: dict) -> None:
    after = snapshot()
    bad = {t: (n, after.get(t)) for t, n in before.items() if (after.get(t) or 0) < n}
    if bad:
        report("FAIL", "Данные после перезапуска", "строк стало меньше: " + json.dumps(bad))
    else:
        report("OK", "Данные после перезапуска", "позиции, балансы, сделки, алерты и подписки на месте: "
               + ", ".join(f"{t}={n}" for t, n in after.items()))
    from core import audit
    ev = audit.recent(50, "system.recover")
    if ev and time.time() - _iso_epoch(ev[0]["ts"]) < 600:
        report("OK", "Восстановление после старта", "Safety Engine выполнил recover_on_startup")
    else:
        report("FAIL", "Восстановление после старта", "нет свежей записи system.recover")


def _iso_epoch(ts: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(ts).timestamp()


# ------------------------------------------------------------------ main

def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--expected-version")
    ap.add_argument("--quick", action="store_true", help="без сканера, Telegram и копий (после отката)")
    ap.add_argument("--scan-timeout", type=float, default=240)
    ap.add_argument("--allow-unconfigured", action="store_true")
    ap.add_argument("--snapshot", action="store_true", help="напечатать счётчики таблиц (JSON) и выйти")
    ap.add_argument("--compare", help="JSON счётчиков «до» — сравнить после перезапуска")
    a = ap.parse_args(sys.argv[1:])

    global ALLOW_UNCONFIGURED, TELEGRAM
    ALLOW_UNCONFIGURED = a.allow_unconfigured
    sys.path.insert(0, os.getcwd())
    TELEGRAM = telegram_enabled()
    if a.snapshot:
        print(json.dumps(snapshot()))
        return 0
    if a.compare:
        compare(json.loads(a.compare))
    else:
        steps = [lambda: check_version(a.expected_version), check_settings, check_live_disabled,
                 check_market, check_source_policy, check_auth_and_isolation, check_forbidden_operations, check_csp]
        if not a.quick:
            steps += [lambda: check_scanner(a.scan_timeout), check_telegram, check_backup]
        for step in steps:
            try:
                step()
            except Exception as exc:  # noqa: BLE001
                report("FAIL", getattr(step, "__name__", "проверка"), f"{type(exc).__name__}: {str(exc)[:120]}")
    n = {k: sum(1 for r in _results if r[0] == k) for k in ("OK", "WARN", "FAIL", "SKIP")}
    verdict = "PASS" if n["FAIL"] == 0 else "FAIL"
    skip = f", skip {n['SKIP']}" if n["SKIP"] else ""   # в режиме с Telegram строка прежняя
    print(f"RESULT: {verdict} (ok {n['OK']}, warn {n['WARN']}, fail {n['FAIL']}{skip})")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
