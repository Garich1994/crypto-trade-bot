"""Автозапуск торгового отдела на Windows-ПК владельца (Планировщик заданий): после входа в систему и при сбое.

Задание создаёт ТОЛЬКО владелец (`scripts/mt5_trading.py install-autostart` или в конце activate-experimental).
Запускается при входе пользователя в Windows (терминалу MT5 и пакету MetaTrader5 нужен сеанс пользователя),
перезапускается при сбое каждую минуту, без ограничения времени работы, второй экземпляр не запускается.
После перезагрузки ПК цикл возобновится, как только владелец войдёт в Windows; позиции защищены SL/TP у брокера,
журнал сверяется с брокером на первом шаге.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

TASK = "CryptoPilot MT5 Desk"


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def install_script(python_exe: str | Path, repo: str | Path, log: str | Path, loop_s: int = 60) -> str:
    """PowerShell-скрипт регистрации задания (виден владельцу до выполнения)."""
    exe = Path(python_exe)
    pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
    args = f'scripts\\mt5_demo_cycle.py --loop {int(loop_s)} --log "{log}"'
    return "\n".join([
        f"$a = New-ScheduledTaskAction -Execute {_ps_quote(pyw)} -Argument {_ps_quote(args)} "
        f"-WorkingDirectory {_ps_quote(repo)}",
        "$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
        "$s = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew",
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK)} -Action $a -Trigger $t -Settings $s "
        "-Description 'CryptoPilot AI: торговый отдел MT5 (демо-счёт владельца)' -Force | Out-Null",
        f"Start-ScheduledTask -TaskName {_ps_quote(TASK)}",
    ])


def _ps(script: str, run=subprocess.run) -> subprocess.CompletedProcess:
    return run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
               timeout=120)


def install(python_exe, repo, log, *, run=subprocess.run) -> dict:
    r = _ps(install_script(python_exe, repo, log), run)
    return {"ok": r.returncode == 0, "task": TASK, "stderr": (r.stderr or "")[-500:]}


def remove(*, run=subprocess.run) -> dict:
    r = _ps(f"Unregister-ScheduledTask -TaskName {_ps_quote(TASK)} -Confirm:$false", run)
    return {"ok": r.returncode == 0, "task": TASK, "stderr": (r.stderr or "")[-500:]}


def status(*, run=subprocess.run) -> dict:
    r = _ps(f"$x = Get-ScheduledTask -TaskName {_ps_quote(TASK)} -ErrorAction SilentlyContinue; "
            "if ($x) { $i = $x | Get-ScheduledTaskInfo; \"$($x.State)|$($i.LastRunTime)|$($i.LastTaskResult)\" }",
            run)
    out = (r.stdout or "").strip()
    if not out:
        return {"installed": False}
    state, last, res = (out.split("|") + ["", "", ""])[:3]
    return {"installed": True, "state": state, "last_run": last, "last_result": res}
