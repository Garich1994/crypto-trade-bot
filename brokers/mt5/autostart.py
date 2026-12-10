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
#: отдельное задание выгрузки сводки на сервер: без терминала MT5 и без заявок, раз в N минут
SYNC_TASK = "CryptoPilot MT5 Sync"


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


def sync_script(python_exe: str | Path, repo: str | Path, every_min: int = 15) -> str:
    """Задание выгрузки: каждые `every_min` минут, не дольше 5 минут, второй экземпляр не запускается.
    Команда только читает локальные файлы отдела и передаёт сводку (`python -m brokers.mt5.sync export --push`)."""
    exe = Path(python_exe)
    pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
    every = max(5, int(every_min))
    return "\n".join([
        f"$a = New-ScheduledTaskAction -Execute {_ps_quote(pyw)} -Argument '-m brokers.mt5.sync export --push' "
        f"-WorkingDirectory {_ps_quote(repo)}",
        f"$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes {every})",
        "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -StartWhenAvailable "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew",
        f"Register-ScheduledTask -TaskName {_ps_quote(SYNC_TASK)} -Action $a -Trigger $t -Settings $s "
        "-Description 'CryptoPilot AI: выгрузка сводки MT5 на сервер (без цен, номера счёта и заявок)' -Force | Out-Null",
    ])


def install_sync(python_exe, repo, *, every_min: int = 15, run=subprocess.run) -> dict:
    r = _ps(sync_script(python_exe, repo, every_min), run)
    return {"ok": r.returncode == 0, "task": SYNC_TASK, "stderr": (r.stderr or "")[-500:]}


def remove(*, task: str = TASK, run=subprocess.run) -> dict:
    r = _ps(f"Unregister-ScheduledTask -TaskName {_ps_quote(task)} -Confirm:$false", run)
    return {"ok": r.returncode == 0, "task": task, "stderr": (r.stderr or "")[-500:]}


def restart_script(task: str = TASK) -> str:
    """Перезапуск цикла отдела (новая версия кода): процессы mt5_demo_cycle.py завершаются, задание запускается
    заново. Позиции остаются под SL/TP брокера; первый шаг нового процесса — сверка с брокером.

    Отбор только процессов python/pythonw и не самого PowerShell: командная строка этого скрипта сама содержит
    шаблон 'mt5_demo_cycle.py' — без фильтра по имени PowerShell завершал себя до Start-ScheduledTask
    (сбой 2026-12-09: отдел остановлен, но не запущен). В конце — проверка, что задание снова выполняется."""
    q = _ps_quote(task)
    return "\n".join([
        f"Stop-ScheduledTask -TaskName {q} -ErrorAction SilentlyContinue",
        "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
        "$_.Name -in @('python.exe','pythonw.exe') -and $_.CommandLine -like '*mt5_demo_cycle.py*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }",
        "Start-Sleep -Seconds 3",
        f"Start-ScheduledTask -TaskName {q}",
        "Start-Sleep -Seconds 5",
        f"$st = (Get-ScheduledTask -TaskName {q}).State",
        "if ($st -ne 'Running') { [Console]::Error.WriteLine(\"задание не выполняется: $st\"); exit 1 }",
    ])


def restart(*, task: str = TASK, run=subprocess.run) -> dict:
    r = _ps(restart_script(task), run)
    return {"ok": r.returncode == 0, "task": task, "stderr": (r.stderr or "")[-500:]}


def status(*, task: str = TASK, run=subprocess.run) -> dict:
    r = _ps(f"$x = Get-ScheduledTask -TaskName {_ps_quote(task)} -ErrorAction SilentlyContinue; "
            "if ($x) { $i = $x | Get-ScheduledTaskInfo; \"$($x.State)|$($i.LastRunTime)|$($i.LastTaskResult)\" }",
            run)
    out = (r.stdout or "").strip()
    if not out:
        return {"installed": False}
    state, last, res = (out.split("|") + ["", "", ""])[:3]
    return {"installed": True, "state": state, "last_run": last, "last_result": res}
