from __future__ import annotations

import json
import os
import time
from pathlib import Path


class KillSwitch:
    """Аварийная остановка исполнения. Состояние хранится в файле и переживает перезапуск. Включается одной командой
    (или автоматически риск-движком); выключение — только явным действием владельца. Пока включён, новые заявки
    отклоняются; уже отправленные можно только отменять."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def state(self) -> dict:
        if not self.path.exists():
            return {"engaged": False}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"engaged": True, "reason": "файл состояния повреждён — считается включённым"}

    @property
    def engaged(self) -> bool:
        return bool(self.state().get("engaged"))

    def engage(self, reason: str, *, by: str = "system") -> dict:
        st = {"engaged": True, "reason": reason, "by": by, "ts": time.time()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        return st

    def release(self, *, by: str) -> dict:
        if by != "owner":
            raise PermissionError("снять аварийную остановку может только владелец")
        st = {"engaged": False, "released_by": by, "ts": time.time()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        return st
