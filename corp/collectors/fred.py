"""FRED (Federal Reserve Bank of St. Louis): только ЛОКАЛЬНЫЙ импорт файла, скачанного владельцем вручную.

Почему без сетевого сборщика (политика `fred`, статус unavailable):
- с production-VPS запросы к fred.stlouisfed.org 2026-12-08 завершались тайм-аутом (ограничение для IP
  дата-центров). Обход (прокси, VPN, зеркала, другие хосты) запрещён правилами проекта;
- условия FRED (https://fred.stlouisfed.org/legal/) запрещают скрейпинг и автоматическое извлечение данных,
  коммерческое использование — только с письменного согласия; ряды с пометкой copyright принадлежат третьим лицам;
- API FRED требует ключ, регистрация не выполнялась.

Поэтому здесь нет ни одного сетевого вызова: функция читает CSV, который владелец сам скачал кнопкой Download на
странице ряда (формат `observation_date,DGS10` или `DATE,DGS10`, пропуски — «.»), и пишет ряд `FRED_<ID>` в
ОТДЕЛЬНОЕ локальное хранилище исследований. На сервере не используется. known_by_ms = время импорта: такие
значения не считаются известными раньше импорта (as-of честен, бэктест «из прошлого» их не увидит).
Ряды FRED в каталог инструментов не входят: record() вызывается напрямую с source="fred_local".
"""
from __future__ import annotations

import csv
import io
import math
import os
import time

ATTRIBUTION = "Source: FRED, Federal Reserve Bank of St. Louis (manual download by owner)"


class FredImportError(Exception):
    pass


def parse_csv(text: str, series_id: str) -> list[tuple[str, float]]:
    rd = csv.reader(io.StringIO(text.lstrip("﻿")))
    head = next(rd, None)
    if not head or len(head) < 2 or head[0].strip().lower() not in ("observation_date", "date") \
            or head[1].strip().upper() != series_id.upper():
        raise FredImportError(f"ожидался заголовок observation_date,{series_id}")
    out = []
    for r in rd:
        if len(r) < 2 or not r[0].strip() or r[1].strip() in (".", ""):
            continue
        v = float(r[1])
        if math.isfinite(v):
            out.append((r[0].strip(), v))
    return out


def import_local_csv(path: str, store, series_id: str, *, known_by_ms: int | None = None) -> dict:
    """Импорт вручную скачанного CSV FRED в локальное хранилище. Только для локальной машины владельца."""
    with open(path, encoding="utf-8") as f:
        pts = parse_csv(f.read(), series_id)
    kb = int(known_by_ms if known_by_ms is not None else time.time() * 1000)
    sid = f"FRED_{series_id.upper()}"
    fid = store.begin_fetch("fred_local", "file://" + os.path.basename(path), kb)
    new = rev = 0
    for day, v in pts:
        res = store.record(series=sid, period=day, value=v, source="fred_local", fetch_id=fid, known_by_ms=kb,
                           attribution=ATTRIBUTION, footnotes=[], publication_basis="unknown")
        new += res == "new"
        rev += res == "revision"
    store.end_fetch(fid, status="ok", values_seen=len(pts), new_vintages=new, revisions=rev)
    return {"source": "fred_local", "series": sid, "values_seen": len(pts), "new_vintages": new, "revisions": rev,
            "first_period": pts[0][0] if pts else None, "latest_period": pts[-1][0] if pts else None,
            "known_by_ms": kb, "attribution": ATTRIBUTION, "server_use": False}
