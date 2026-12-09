"""Один исполнитель планировщика корпорации на одну папку данных.

Планировщик (CORP_SCHEDULER_ENABLED=1) и автопилот владельца (CORP_OWNER_AUTOPILOT=1) запускаются в процессе
веб-сервера. Если по ошибке на тех же данных окажутся два процесса (старый контейнер во время деплоя, ручной
запуск `python -m core.runtime` рядом с работающим), второй НЕ запускает расписание: блокировка файла
`<CORP_DATA_DIR>/scheduler.lock` принадлежит первому и снимается ОС при завершении процесса (в том числе при сбое).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


class Lease:
    def __init__(self, fh, path: Path):
        self.fh, self.path = fh, path

    def release(self) -> None:
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.fh.close()


def acquire(data_dir: str | os.PathLike | None) -> Lease | None:
    """Взять блокировку без ожидания. None — расписание уже выполняет другой процесс."""
    if not data_dir:                       # базы в памяти (тесты) — делить нечего
        return _NullLease()
    path = Path(data_dir) / "scheduler.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        logger.warning("планировщик корпорации уже выполняется другим процессом (%s) — здесь не запускается", path)
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return Lease(fh, path)


class _NullLease(Lease):
    def __init__(self):
        super().__init__(None, Path())

    def release(self) -> None:
        pass
