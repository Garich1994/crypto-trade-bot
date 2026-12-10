"""Доступ Shadow Trading к терминалу MT5: только чтение и с паузами (терминал общий с работающим отделом).

Обёртка пропускает лишь методы чтения клиента (свечи, тики, котировка, состояние); любой другой атрибут —
ошибка. Между обращениями к терминалу — пауза `pause_s`."""
from __future__ import annotations

import time

READ_ONLY = frozenset({"connect", "status", "candles", "rates", "ticks", "quote", "shutdown"})


class ReadOnlyViolation(AttributeError):
    pass


class ReadOnlyFeed:
    def __init__(self, client, *, pause_s: float = 0.25, sleep=time.sleep, clock=time.monotonic):
        object.__setattr__(self, "_c", client)
        object.__setattr__(self, "_pause", pause_s)
        object.__setattr__(self, "_sleep", sleep)
        object.__setattr__(self, "_clock", clock)
        object.__setattr__(self, "_last", None)
        object.__setattr__(self, "calls", 0)

    def __getattr__(self, name):
        if name not in READ_ONLY:
            raise ReadOnlyViolation(f"shadow: метод {name!r} клиента MT5 недоступен (только чтение)")
        fn = getattr(self._c, name)

        def polite(*a, **kw):
            last = self._last
            if last is not None:
                wait = self._pause - (self._clock() - last)
                if wait > 0:
                    self._sleep(wait)
            try:
                return fn(*a, **kw)
            finally:
                object.__setattr__(self, "_last", self._clock())
                object.__setattr__(self, "calls", self.calls + 1)
        return polite

    def __setattr__(self, name, value):
        raise ReadOnlyViolation("shadow: обёртка неизменяема")
