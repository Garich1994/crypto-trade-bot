"""Ресурсы и безопасность запуска тяжёлых прогонов.

- Тяжёлые исследования выполняются на компьютере разработки. На сервере (production) движок по умолчанию НЕ
  запускается: `assert_allowed_here()` отказывает, если обнаружен контейнер/каталог production, пока явно не задано
  BACKTEST_ALLOW_SERVER=1 (и тогда действуют те же лимиты). В Phase 05 серверных точек входа нет вовсе.
- Лимиты: число инструментов, число баров, оценка памяти до запуска; одна тяжёлая задача за раз (файловая
  блокировка с проверкой «мёртвого» владельца); очередь ограниченной длины.
- Отмена: `Engine.cancel()`; восстановление — контрольная точка (`Engine.resume`).
"""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class ResourceError(Exception):
    pass


@dataclass(frozen=True)
class Limits:
    max_symbols: int = 40
    max_bars_total: int = 3_000_000
    max_memory_mb: int = 1500
    max_queue: int = 4

    @classmethod
    def from_env(cls) -> "Limits":
        def g(name, default):
            try:
                return int(os.environ.get(name, default))
            except ValueError:
                return default
        return cls(g("BACKTEST_MAX_SYMBOLS", 40), g("BACKTEST_MAX_BARS", 3_000_000),
                   g("BACKTEST_MAX_MEMORY_MB", 1500), g("BACKTEST_MAX_QUEUE", 4))


def estimate_memory_mb(n_bars_total: int, n_strategies: int) -> float:
    """Грубая верхняя оценка: 7 рядов float64 на бар + 2 события по 4 поля + признаки стратегий (~25 рядов)."""
    per_bar = 7 * 8 + 2 * 4 * 28 + n_strategies * 25 * 8
    return n_bars_total * per_bar / 1e6 + 80


def check(series, n_strategies: int, limits: Limits | None = None) -> dict:
    lim = limits or Limits.from_env()
    n_sym = len(series)
    bars = sum(len(s) for s in series)
    mem = estimate_memory_mb(bars, n_strategies)
    if n_sym > lim.max_symbols:
        raise ResourceError(f"инструментов {n_sym} > {lim.max_symbols}")
    if bars > lim.max_bars_total:
        raise ResourceError(f"баров {bars} > {lim.max_bars_total}")
    if mem > lim.max_memory_mb:
        raise ResourceError(f"оценка памяти {mem:.0f} МБ > {lim.max_memory_mb} МБ")
    return {"symbols": n_sym, "bars": bars, "memory_estimate_mb": round(mem, 1)}


def on_server() -> bool:
    return Path("/.dockerenv").exists() or Path("/opt/cryptopilot").exists()


def assert_allowed_here() -> None:
    if on_server() and os.environ.get("BACKTEST_ALLOW_SERVER") != "1":
        raise ResourceError("тяжёлые бэктесты на сервере не запускаются (выполняйте на компьютере разработки)")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            # Завершённый процесс остаётся открываемым, пока кто-то держит его дескриптор (например, Popen
            # родителя), поэтому «открылся» ≠ «жив»: жив только при коде выхода STILL_ACTIVE (259).
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True                                     # не смогли узнать — считаем живым (безопасно)
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@contextmanager
def single_run(lock_path: str | Path):
    """Одна тяжёлая задача за раз. Блокировка «мёртвого» процесса снимается автоматически."""
    p = Path(lock_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                pid = int(p.read_text().split()[0])
            except (ValueError, IndexError, OSError):
                pid = -1
            if _pid_alive(pid):
                raise ResourceError(f"уже выполняется другой тяжёлый прогон (pid {pid})") from None
            p.unlink(missing_ok=True)
    else:
        raise ResourceError("не удалось получить блокировку прогона")
    try:
        os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
        os.close(fd)
        yield
    finally:
        p.unlink(missing_ok=True)


class BoundedQueue:
    """Очередь заявок на прогоны ограниченной длины (сверх лимита — отказ, а не рост памяти)."""

    def __init__(self, maxlen: int):
        self.maxlen, self.items = maxlen, []

    def put(self, item) -> None:
        if len(self.items) >= self.maxlen:
            raise ResourceError(f"очередь прогонов заполнена ({self.maxlen})")
        self.items.append(item)

    def get(self):
        return self.items.pop(0) if self.items else None
