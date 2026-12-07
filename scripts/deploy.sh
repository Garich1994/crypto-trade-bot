#!/usr/bin/env bash
# Безопасный деплой CryptoPilot на VPS (запускать НА СЕРВЕРЕ из папки проекта).
#
#   bash scripts/deploy.sh            # обновиться до origin/main
#   bash scripts/deploy.sh rollback   # вернуться на коммит, бывший до последнего деплоя
#   bash scripts/deploy.sh rollback <commit>   # вернуться на конкретный коммит
#
# Что делает деплой:
#   1. Онлайн-бэкап SQLite (data/journal.db → data/backups/journal-<UTC>.db) через
#      sqlite3 .backup API — консистентная копия даже при работающем боте.
#   2. Запоминает текущий коммит (data/backups/prev-commit) — точка отката.
#   3. git pull --ff-only (никаких merge/force), docker compose up -d --build.
#   4. Ждёт /healthz изнутри контейнера до 90 с. Нет ответа → автоматический откат.
#
# .env, ключи и данные НЕ трогаются. Live-режим скрипт не включает и не меняет.
set -euo pipefail
cd "$(dirname "$0")/.."

TS=$(date -u +%Y%m%d-%H%M%S)
BK=data/backups
mkdir -p "$BK"

health() {
  for _ in $(seq 1 30); do
    if docker compose exec -T bot python -c \
      "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=3).status==200 else 1)" \
      >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  return 1
}

backup_db() {
  if [ -f data/journal.db ]; then
    python3 - "$BK/journal-$TS.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect("data/journal.db")
dst = sqlite3.connect(sys.argv[1])
src.backup(dst)
dst.close(); src.close()
PY
    echo "[ok] бэкап БД: $BK/journal-$TS.db"
  else
    echo "[i] data/journal.db нет — бэкап не нужен"
  fi
}

switch_to() {  # $1 = commit
  git checkout --detach "$1" 2>/dev/null || git checkout "$1"
  APP_VERSION="$(git rev-parse --short HEAD)-$TS" docker compose up -d --build
}

if [ "${1:-}" = "rollback" ]; then
  TARGET="${2:-$(cat "$BK/prev-commit" 2>/dev/null || true)}"
  [ -n "$TARGET" ] || { echo "[x] нет точки отката ($BK/prev-commit)"; exit 1; }
  backup_db
  echo "[..] откат на $TARGET"
  switch_to "$TARGET"
  health && echo "[ok] откат выполнен, /healthz отвечает" || { echo "[x] после отката /healthz не отвечает — смотрите: docker compose logs --tail 100 bot"; exit 1; }
  exit 0
fi

check_env() {  # только предупреждения: значения НЕ печатаются и не меняются
  [ -f .env ] || { echo "[!] .env не найден"; return 0; }
  for k in OWNER_TELEGRAM_IDS SAFETY_MAX_DAILY_LOSS_USDT SAFETY_MAX_POSITION_USDT \
           SAFETY_MAX_OPEN_POSITIONS SAFETY_MAX_DATA_AGE_SEC; do
    if ! grep -Eq "^${k}=[^[:space:]]+" .env; then
      case "$k" in
        OWNER_TELEGRAM_IDS) echo "[!] $k не задан — /broker, /killswitch, биржевые ордера будут недоступны никому";;
        SAFETY_MAX_DAILY_LOSS_USDT)
          grep -Eq "^BROKER_MAX_DAILY_LOSS_USDT=[1-9]" .env \
            || echo "[!] $k не задан — открытие позиций (включая paper) будет заблокировано";;
        *) echo "[!] $k не задан — открытие позиций (включая paper) будет заблокировано";;
      esac
    fi
  done
  if grep -Eq "^BROKER_MODE=live" .env; then
    echo "[!] В .env стоит BROKER_MODE=live — скрипт это НЕ меняет; проверьте, что это намеренно"
  fi
}

check_env

PREV=$(git rev-parse HEAD)
echo "$PREV" > "$BK/prev-commit"
echo "[i] текущий коммит: $PREV (точка отката)"
backup_db

git fetch origin main
git checkout main
git pull --ff-only origin main
NEW=$(git rev-parse HEAD)
echo "[..] сборка и запуск $NEW"
APP_VERSION="$(git rev-parse --short HEAD)-$TS" docker compose up -d --build

if health; then
  echo "[ok] деплой $NEW готов, /healthz отвечает"
  docker compose exec -T bot python -c \
    "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/api/config',timeout=5).read().decode())" || true
else
  echo "[x] /healthz не ответил за 90 с — автоматический откат на $PREV"
  docker compose logs --tail 60 bot || true
  switch_to "$PREV"
  health && echo "[ok] откат на $PREV выполнен" || echo "[x] откат тоже не поднялся — нужна ручная проверка"
  exit 1
fi
