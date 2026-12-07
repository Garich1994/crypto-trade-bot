"""Регрессионные тесты безопасности CryptoPilot (stdlib unittest, без сети и секретов).

Запуск:  python -m unittest discover -s tests -v
"""
from tests import helpers  # noqa: F401 — изоляция БД/токена до импорта проекта
