"""Роли и права (RBAC). Проверяется ТОЛЬКО на сервере/в боте, не на фронте.

Роли:
- owner — владелец платформы: брокер, системные настройки, лимиты, killswitch.
- admin — администратор с ограниченными правами (чтение аудита/отклонений).
- user  — авторизованный пользователь: свои данные, paper-торговля.
- guest — неавторизованный посетитель: только публичная аналитика.

Владельцы и админы задаются Telegram-id в окружении:
  OWNER_TELEGRAM_IDS=123456789          (через запятую, если несколько)
  ADMIN_TELEGRAM_IDS=111,222
Если OWNER_TELEGRAM_IDS не задан — владельца нет, и все owner-действия
заблокированы для всех (fail-closed), пока владелец не впишет свой id в .env.
"""
from __future__ import annotations

import os

OWNER = "owner"
ADMIN = "admin"
USER = "user"
GUEST = "guest"
ROLES = (OWNER, ADMIN, USER, GUEST)

#: Право → роли, которым оно разрешено. Новое право добавляется одной строкой.
PERMISSIONS: dict[str, frozenset[str]] = {
    # Брокер и система — только владелец.
    "broker.manage": frozenset({OWNER}),          # смена режима paper/testnet
    "broker.exchange": frozenset({OWNER}),        # ордера testnet/live на ключах владельца
    "killswitch.engage": frozenset({OWNER}),
    "killswitch.reset": frozenset({OWNER}),
    "limits.manage": frozenset({OWNER}),
    "system.settings": frozenset({OWNER}),
    # Strategy Laboratory (Phase 04.1) — только владелец: просмотр и запуск исследований.
    "lab.read": frozenset({OWNER}),
    "lab.manage": frozenset({OWNER}),
    # Виртуальная корпорация (Phase 07) — Owner Command Center: только владелец.
    "corp.read": frozenset({OWNER}),
    "corp.manage": frozenset({OWNER}),
    # Наблюдение за системой — владелец и админ.
    "audit.read": frozenset({OWNER, ADMIN}),
    "safety.read": frozenset({OWNER, ADMIN}),
    # Личные данные и бумажная торговля — любой авторизованный.
    "paper.trade": frozenset({OWNER, ADMIN, USER}),
    "own.read": frozenset({OWNER, ADMIN, USER}),
    # Публичная аналитика — все, включая гостя.
    "market.read": frozenset({OWNER, ADMIN, USER, GUEST}),
}


class PermissionDenied(Exception):
    """Действие запрещено для роли пользователя."""

    def __init__(self, permission: str, role: str):
        self.permission = permission
        self.role = role
        super().__init__(f"Недостаточно прав ({permission}) для роли {role}.")


def _ids(var: str) -> set[int]:
    out: set[int] = set()
    for part in os.environ.get(var, "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


def owner_ids() -> set[int]:
    return _ids("OWNER_TELEGRAM_IDS")


def owner_configured() -> bool:
    return bool(owner_ids())


def role_of(user_id: int | None) -> str:
    """Роль по проверенному (!) user_id. None — гость."""
    if user_id is None:
        return GUEST
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return GUEST
    if uid in owner_ids():
        return OWNER
    if uid in _ids("ADMIN_TELEGRAM_IDS"):
        return ADMIN
    return USER


def can(user_id: int | None, permission: str) -> bool:
    allowed = PERMISSIONS.get(permission)
    if allowed is None:  # неизвестное право — запрещено (fail-closed)
        return False
    return role_of(user_id) in allowed


def require(user_id: int | None, permission: str) -> str:
    """Вернуть роль или бросить PermissionDenied."""
    role = role_of(user_id)
    if not can(user_id, permission):
        raise PermissionDenied(permission, role)
    return role
