"""Путь к единой SQLite-базе проекта.

По умолчанию — data/journal.db (volume в Docker). Переменная окружения
CRYPTOPILOT_DB_PATH переопределяет путь (изолированные тесты/CI): так тесты
никогда не пишут в боевую базу.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def default_db_path() -> Path:
    env = os.environ.get("CRYPTOPILOT_DB_PATH", "").strip()
    return Path(env) if env else _PROJECT_ROOT / "data" / "journal.db"


class ClosingConnection(sqlite3.Connection):
    """`with connect() as con:` — коммит/откат И закрытие соединения (без утечек файлов)."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def connect(path) -> sqlite3.Connection:
    """Соединение с таймаутом блокировки 10 с, закрывается после `with`."""
    return sqlite3.connect(path, timeout=10, factory=ClosingConnection)


class _DbPath:
    """Общий путь для модулей core (auth, audit, safety); тесты меняют через set_path."""

    def __init__(self) -> None:
        self.path: Path = default_db_path()

    def set_path(self, path) -> None:
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = connect(self.path)
        con.row_factory = sqlite3.Row
        return con


CORE_DB = _DbPath()
