"""Служба регулярных заданий корпорации: планировщик → координатор → оркестратор.

- Задание планировщика = вид workflow (`macro_brief`, `calendar`). Запуск идёт под арендой (без параллельных
  дублей) и с ключом идемпотентности `sched:<задание>:<слот>`: повтор того же слота не создаёт второй workflow.
- Пропущенные во время простоя запуски не догоняются пачкой (см. corp/scheduler.py).
- Фоновый цикл в процессе сервера запускается ТОЛЬКО при CORP_SCHEDULER_ENABLED=1 (по умолчанию выключен,
  в production не включён без разрешения владельца). Задания лёгкие: несколько HTTP-запросов и SQLite.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from corp.scheduler import DEFAULT_JOBS, enabled_by_env

logger = logging.getLogger(__name__)


class CorpService:
    def __init__(self, runtime, jobs: dict | None = None):
        self.rt = runtime
        self.jobs = dict(jobs or DEFAULT_JOBS)
        for name, (interval, per_day) in self.jobs.items():
            self.rt.scheduler.define(name, interval_s=interval, max_runs_per_day=per_day, lease_s=900)

    def _slot(self, name: str) -> str:
        interval = self.jobs[name][0]
        return str(int(self.rt.clock() // interval))

    def _run(self, name: str) -> None:
        sub = self.rt.start(name, owner_user_id=None, idempotency_key=f"sched:{name}:{self._slot(name)}")
        self.rt.drain()
        wf = self.rt.orch.workflow(sub["workflow_id"])
        if wf["status"] != "succeeded":
            raise RuntimeError(f"workflow {sub['workflow_id']}: {wf['status']}")

    def tick(self) -> dict:
        """Выполнить назначенные задания один раз. Ошибка одного задания не мешает другим."""
        return self.rt.scheduler.run_due({name: (lambda n=name: self._run(n)) for name in self.jobs})

    async def loop(self, stop: asyncio.Event, *, period_s: float = 60.0) -> None:
        while not stop.is_set():
            try:
                res = await asyncio.to_thread(self.tick)
                if res:
                    logger.info("corp scheduler: %s", res)
            except Exception:  # noqa: BLE001 — цикл не должен падать
                logger.exception("corp scheduler tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=period_s)
            except asyncio.TimeoutError:
                pass

    def status(self) -> dict:
        return {"enabled": enabled_by_env(), "jobs": self.rt.scheduler.state(),
                "note": "фоновый запуск только при CORP_SCHEDULER_ENABLED=1; в production не включён без "
                        "разрешения владельца" if not enabled_by_env() else "фоновый запуск включён",
                "now": datetime.fromtimestamp(self.rt.clock(), tz=timezone.utc).isoformat()}
