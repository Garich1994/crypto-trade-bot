"""Часовой пояс торгового сервера MT5 → UTC с историческими переходами на летнее время.

MetaQuotes-Demo (измерено 2026-12-08 по истории, см. docs/MT5_RESEARCH.md §Время):
- перерыв US500 (CME, 17:00 по Нью-Йорку) в серверном времени: 00:00 зимой и летом, 23:00 в недели между переходом
  США и Европы (март 2025, октябрь 2025, март 2026) → сервер живёт по времени UTC+2 / UTC+3 с ЕВРОПЕЙСКИМИ датами
  перехода (последнее воскресенье марта и октября, 01:00 UTC);
- живой тик 2026-12-08: сдвиг +2 ч — совпадает с моделью;
- аномалия: история акций Nasdaq до 2025-10-27 в «переходные» недели марта открывается в 16:30 сервера вместо
  15:30 — эти бары смещены на час (как если бы сервер тогда переходил по датам США). Такие бары помечаются
  `tz_uncertain` и не используются в исследованиях внутридневных правил.

Модель без внешних баз часовых поясов (на Windows `zoneinfo` требует отдельного пакета).
"""
from __future__ import annotations

import calendar
from datetime import datetime, timezone

HOUR = 3600
#: серверы с проверенной моделью: имя → (зимний сдвиг, летний сдвиг, правило перехода)
MODELS = {"MetaQuotes-Demo": (2 * HOUR, 3 * HOUR, "eu")}
#: до этой даты (UTC) история акций Nasdaq на MetaQuotes-Demo в переходные недели смещена (см. выше)
NASDAQ_TZ_ANOMALY_BEFORE = calendar.timegm((2025, 10, 27, 0, 0, 0))


def _last_sunday(year: int, month: int) -> int:
    last = calendar.monthrange(year, month)[1]
    wd = calendar.weekday(year, month, last)          # пн=0 … вс=6
    return last - (wd + 1) % 7


def eu_summer(utc_s: float) -> bool:
    """Летнее время ЕС: с последнего воскресенья марта 01:00 UTC до последнего воскресенья октября 01:00 UTC."""
    y = datetime.fromtimestamp(utc_s, tz=timezone.utc).year
    a = calendar.timegm((y, 3, _last_sunday(y, 3), 1, 0, 0))
    b = calendar.timegm((y, 10, _last_sunday(y, 10), 1, 0, 0))
    return a <= utc_s < b


def us_summer(utc_s: float) -> bool:
    """Летнее время США: со второго воскресенья марта 07:00 UTC до первого воскресенья ноября 06:00 UTC."""
    y = datetime.fromtimestamp(utc_s, tz=timezone.utc).year
    first_sun_mar = 1 + (6 - calendar.weekday(y, 3, 1)) % 7
    first_sun_nov = 1 + (6 - calendar.weekday(y, 11, 1)) % 7
    a = calendar.timegm((y, 3, first_sun_mar + 7, 7, 0, 0))
    b = calendar.timegm((y, 11, first_sun_nov, 6, 0, 0))
    return a <= utc_s < b


class ServerTZ:
    def __init__(self, server: str):
        if server not in MODELS:
            raise KeyError(f"модель времени для сервера {server!r} не проверена — время не преобразуется")
        self.server = server
        self.winter, self.summer, self.rule = MODELS[server]

    def offset_at_utc(self, utc_s: float) -> int:
        return self.summer if eu_summer(utc_s) else self.winter

    def to_utc(self, server_s: float) -> int:
        """Серверное время (секунды «как будто UTC», как его отдаёт MT5) → настоящий UTC."""
        u = server_s - self.summer
        if self.offset_at_utc(u) == self.summer:
            return int(u)
        return int(server_s - self.winter)

    def to_server(self, utc_s: float) -> int:
        return int(utc_s + self.offset_at_utc(utc_s))

    def gap_week(self, utc_s: float) -> bool:
        """Недели, когда переход США и ЕС не совпадает (сдвиг сервера относительно Нью-Йорка другой)."""
        return eu_summer(utc_s) != us_summer(utc_s)

    def to_dict(self) -> dict:
        return {"server": self.server, "winter_h": self.winter / HOUR, "summer_h": self.summer / HOUR,
                "rule": "даты перехода ЕС (последнее воскресенье марта и октября, 01:00 UTC)"}
