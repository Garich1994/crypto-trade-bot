---
title: Включение Risk Engine v2 в торговом отделе MT5 Demo — команды владельца
updated: 2026-12-09
tags: [mt5, risk, владелец, включение, откат]
---

# Включение Risk Engine v2 (MT5 Demo) — выполняет только владелец

Конфигурация: [[OWNER_CONFIRM_MT5_RISK_V2]]. Claude конфигурацию не включает и заявок не отправляет.
Команды выполняются в PowerShell на ПК, где работает торговый отдел. Ни одна команда не отправляет заявок:
включение меняет только настройку отдела, пробный расчёт — без заявок.

Код v2 запускается из **отдельной папки** `C:\Users\apkar\cp-desk` (папка `cp-platform`, из которой сейчас работает
отдел и готовится выпуск платформы, не меняется). `<SHA>` — версия из отчёта (ветка `trading/p1b-desk-v2`).
Лучше не выполнять в окне выпуска платформы (≈ 01:50–02:30 UTC).

## 1. Папка с новой версией (один раз)
```powershell
git -C C:\Users\apkar\crypto-trade-bot worktree add --detach C:\Users\apkar\cp-desk <SHA>
```
Проверка: `git -C C:\Users\apkar\cp-desk log -1 --oneline` показывает `<SHA>`.

## 2. Перевести автозапуск на новую папку и перезапустить цикл
```powershell
cd C:\Users\apkar\cp-desk
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py install-autostart
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py restart-desk
```
`restart-desk` спросит ДА. Позиции остаются под SL/TP брокера; первый шаг нового процесса — сверка с брокером.
Через 2 минуты: `...python.exe scripts\mt5_trading.py status` — строка «исполнитель: v1» (новая версия кода, прежние
лимиты) и свежий «Последний шаг отдела».

## 3. Включить Risk Engine v2
```powershell
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py activate-risk-v2
```
Команда: (1) проверяет, что цикл работает на новой версии; (2) показывает конфигурацию; (3) пробный расчёт по
допущенным гипотезам на текущих котировках — объём, риск, R:R, пропуски (XAU/XAG — минимальный лот рискованнее
$25); (4) спрашивает ДА. Действует со следующего шага (≤ 1 мин). Через 2 минуты `status`: «исполнитель: v2» и
«бюджет риска v2» (открытые позиции отдела учтены по данным брокера).

## Откат
**Быстрый (лимиты v1, код тот же):**
```powershell
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py deactivate-risk-v2
```
**Полный (прежняя версия кода из `cp-platform`):** сначала быстрый откат, затем
```powershell
cd C:\Users\apkar\cp-platform
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py install-autostart
cd C:\Users\apkar\cp-desk
C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py restart-desk
```
**Сбой `restart-desk` в версии 41118b4 (2026-12-09).** Команда останавливала отдел, но не запускала его: окно
PowerShell попадало под собственный фильтр процессов и завершало само себя до `Start-ScheduledTask`. Исправлено
в следующей версии ветки (фильтр только по процессам python, проверка «задание выполняется»). Пока отдел работает
на 41118b4, перезапускать вручную:
```powershell
Stop-ScheduledTask -TaskName 'CryptoPilot MT5 Desk'
Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('python.exe','pythonw.exe') -and $_.CommandLine -like '*mt5_demo_cycle.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-ScheduledTask -TaskName 'CryptoPilot MT5 Desk'
```

Учтите при откате: прежние лимиты — 3 позиции и $100 убытка в день. Если позиций больше трёх, новые заявки не
отправляются, пока лишние не закроются по своим SL/TP. Если убыток дня уже больше $100, прежние лимиты включат
аварийную остановку (новых заявок нет, позиции остаются под SL/TP; снять — `release-stop`).
Остановить всё немедленно (в любой версии): `deactivate` (наблюдение) или `stop` (закрыть все позиции отдела).

## Что проверено до передачи владельцу
Тесты отдела v1 и v2 на подменном терминале (без сети): размер в пределах потолка режима; отказ по R:R < 2 без
изменения цели; минимальный лот рискованнее потолка — пропуск; резерв до отправки; потеря ответа и неизвестный
статус — резерв держится до сверки; частичное исполнение; отклонение — резерв снят; перенос позиций v1; изменение
стопа у брокера; закрытие и убыток по времени исполнения; перезапуск; несовпадение настройки и исполнителя —
заявки не отправляются; временный отказ (лимит заявок в минуту) откладывает вход в пределах окна.
**Не проверено:** работа на живом демо-счёте — это первые шаги после шага 3 (наблюдайте `status`).
