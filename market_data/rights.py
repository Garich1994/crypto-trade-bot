"""Матрица прав личной AI-корпорации владельца (режимы использования данных) — машинно-проверяемая.

Каждый режим: статус ON / OFF, основание (пункт условий источника) и что нужно для включения.
Неоднозначный режим остаётся выключенным (принцип «Private First»): включить его можно только правкой
этого файла после письменного ответа правообладателя — переменные окружения могут режим только ВЫКЛЮЧИТЬ
(`PRIVATE_MODES_DENY=mode1,mode2`), но не включить.

Источники условий (прочитаны 2026-12-08, с сервера в Германии страницы доступны, HTTP 200 —
это НЕ подтверждение лицензии, а только факт доступности):
- Gemini Market Data Agreement — Permitted Use: «personal and/or internal use», «analysis of prices and markets»;
  лицензия «receive, download, store, and copy»; запрещено: финансовые продукты, бенчмарки/индексы,
  распространение любой третьей стороне.
- Gemini API Agreement (12.10.2025) — публичные данные без ключа, до 120 запросов/мин; royalty-free.
- Gemini ActiveTrader Fee Schedule (1.09.2026) — плата взимается только за сделки; платы за рыночные данные
  нет (отдельного Market Data Fee Schedule на сайте нет: адрес перенаправляет на /legal).
- Chainlink ToS v6.0 — использование третьими лицами запрещено → только личный режим.
- PublicNode — автоматизированное использование разрешено, показ производных данных разрешён,
  перепродажа доступа/сырых данных запрещена.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

ON, OFF = "ON", "OFF"


@dataclass(frozen=True)
class Mode:
    key: str
    title: str
    status: str
    basis: str
    needed: str = ""


MODES: dict[str, Mode] = {m.key: m for m in (
    Mode("private_research", "Private Research (личные исследования владельца)", ON,
         "Gemini MDA: personal/internal use, analysis of prices and markets; store and copy"),
    Mode("private_market_intelligence", "Private Market Intelligence (личная аналитика рынка)", ON,
         "Gemini MDA: analysis of prices and markets; результаты не распространяются"),
    Mode("private_paper_trading", "Private Paper Trading (виртуальная торговля владельца)", ON,
         "Gemini MDA: personal/internal use; эталон — событие WebSocket; реальных сделок нет"),
    Mode("owner_display", "Показ данных только владельцу (Owner Intelligence Center)", ON,
         "Gemini MDA: personal use — показ самому лицензиату не является распространением третьим лицам"),
    Mode("local_agents", "Обработка локальными агентами (детерминированный код на сервере/ПК владельца)", ON,
         "Gemini MDA: internal use; данные не покидают инфраструктуру владельца"),
    Mode("third_party_ai", "Передача данных сторонним AI-провайдерам (LLM API)", OFF,
         "Gemini MDA запрещает распространение любой третьей стороне; передача провайдеру — неоднозначна",
         "письменное разрешение Gemini (bizdev@gemini.com) — черновик запроса в docs/PRIVATE_CORPORATION.md"),
    Mode("future_proprietary_trading", "Будущая собственная торговля на реальные средства", OFF,
         "Live Trading запрещён владельцем; использование данных для реальной торговли в MDA прямо не описано",
         "решение владельца + подтверждение Gemini + отдельная фаза с ключами (сейчас запрещено)"),
    Mode("commercial_display", "Показ данных другим пользователям / подписчикам", OFF,
         "Gemini MDA: распространение третьим лицам запрещено; коммерческое — через bizdev@gemini.com",
         "коммерческая лицензия (этап Commercialization Later)"),
    Mode("benchmark_or_index", "Бенчмарки, индексы, финансовые продукты", OFF,
         "Gemini MDA: прямо запрещено", "не планируется"),
)}


def denied_by_env() -> set[str]:
    return {x.strip() for x in os.environ.get("PRIVATE_MODES_DENY", "").split(",") if x.strip()}


def allowed(mode: str) -> bool:
    m = MODES.get(mode)
    return bool(m and m.status == ON and mode not in denied_by_env())


class ModeDenied(PermissionError):
    pass


def require(mode: str) -> None:
    if not allowed(mode):
        m = MODES.get(mode)
        raise ModeDenied(f"режим {mode} выключен" + (f": {m.basis}" if m else " (неизвестный режим)"))


#: Источники, данные которых нельзя передавать сторонним AI-провайдерам без разрешения.
LICENSED_SOURCES = frozenset({"gemini", "chainlink"})


def guard_third_party_ai(payload_sources: set[str] | list[str]) -> None:
    """Вызывать перед любой отправкой данных во внешний AI. Лицензированные данные — только при режиме ON."""
    lic = LICENSED_SOURCES & set(payload_sources)
    if lic and not allowed("third_party_ai"):
        raise ModeDenied(f"данные {', '.join(sorted(lic))} не передаются сторонним AI-провайдерам без разрешения")


def matrix() -> list[dict]:
    return [{"mode": m.key, "title": m.title, "status": OFF if m.key in denied_by_env() else m.status,
             "basis": m.basis, "needed": m.needed} for m in MODES.values()]
