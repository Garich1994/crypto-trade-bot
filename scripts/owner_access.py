"""Доступ владельца с сервера (восстановление без Telegram и без старого passkey).

Запуск на сервере внутри контейнера приложения:
    docker compose exec bot python scripts/owner_access.py enroll-link     # одноразовая ссылка: добавить passkey
    docker compose exec bot python scripts/owner_access.py status          # passkeys и остаток кодов
    docker compose exec bot python scripts/owner_access.py revoke-all      # отозвать все passkeys (потеря устройства)
    docker compose exec bot python scripts/owner_access.py logout-all      # завершить все сессии владельца
    docker compose exec bot python scripts/owner_access.py unlock          # снять блокировку после перебора кодов

Ссылка живёт 15 минут, срабатывает один раз и печатается только в терминал сервера (доступ к которому — уже
доказательство владения: SSH-ключ деплоя). Ссылку не пересылать в чатах. Публичной регистрации нет.
Владелец — первый id из OWNER_TELEGRAM_IDS (или --owner N для N-го); номер в выводе маскируется.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import auth as core_auth  # noqa: E402
from core import passkeys as PK  # noqa: E402
from core import roles  # noqa: E402
from core.audit import audit  # noqa: E402


def _mask(uid: int) -> str:
    s = str(uid)
    return s[:2] + "…" + s[-2:] if len(s) > 4 else "…"


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):
        if hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=("enroll-link", "status", "revoke-all", "logout-all", "unlock"))
    ap.add_argument("--owner", type=int, default=1, help="какой по счёту id из OWNER_TELEGRAM_IDS (с 1)")
    a = ap.parse_args(argv)
    owners = sorted(roles.owner_ids())
    if not owners:
        print("[!] OWNER_TELEGRAM_IDS не задан — владельца нет, доступ не выдаётся.")
        return 2
    if not 1 <= a.owner <= len(owners):
        print(f"[!] владельцев {len(owners)}; --owner от 1 до {len(owners)}")
        return 2
    uid = owners[a.owner - 1]
    if a.cmd == "enroll-link":
        if not PK.enabled():
            print("[!] passkeys не настроены: задайте WEBAUTHN_RP_ID (домен платформы) в .env и перезапустите.")
            return 3
        tok = PK.new_enroll_token(uid)
        audit("auth.enroll_link_issued", actor_id=uid, channel="cli", result="ok")
        origin = PK.origins()[0]
        print(f"Владелец {_mask(uid)}. Откройте ссылку в браузере устройства, где будет храниться passkey "
              f"(действует {PK.ENROLL_TTL_S // 60} минут, один раз):")
        print(f"{origin}/#/enroll?t={tok}")
        return 0
    if a.cmd == "status":
        keys = PK.list_passkeys(uid)
        print(f"Владелец {_mask(uid)}; passkeys включены на сервере: {'да' if PK.enabled() else 'нет'}")
        for k in keys:
            when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(k["created_at"]))
            print(f"  {k['credential_ref']}  {k['label']:<24} добавлен {when} UTC  "
                  f"{'ОТОЗВАН' if k['revoked'] else 'действует'}")
        print(f"  кодов восстановления осталось: {PK.recovery_left(uid)}")
        return 0
    if a.cmd == "revoke-all":
        n = 0
        for k in PK.list_passkeys(uid):
            if not k["revoked"] and PK.revoke(uid, k["credential_ref"]):
                n += 1
        audit("auth.passkey_revoke_all", actor_id=uid, channel="cli", result="ok", details={"count": n})
        print(f"[ok] отозвано passkeys: {n}")
        return 0
    if a.cmd == "unlock":
        n = PK.unlock()
        audit("auth.unlock", actor_id=uid, channel="cli", result="ok", details={"cleared": n})
        print(f"[ok] блокировка снята (удалено записей о неудачах: {n})")
        return 0
    n = core_auth.revoke_all(uid)
    audit("auth.logout_all", actor_id=uid, channel="cli", result="ok", details={"count": n})
    print(f"[ok] завершено сессий: {n}")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
