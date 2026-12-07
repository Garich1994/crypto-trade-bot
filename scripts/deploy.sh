#!/usr/bin/env bash
# Безопасный деплой CryptoPilot на VPS. Запускать НА СЕРВЕРЕ, из папки проекта.
#
#   bash scripts/deploy.sh check      # ничего не меняет: проверяет, готов ли сервер к обновлению
#   bash scripts/deploy.sh            # обновить до origin/main (= deploy)
#   bash scripts/deploy.sh status     # что сейчас запущено, режим, последняя проверенная версия
#   bash scripts/deploy.sh envfile    # какой файл настроек реально использует docker compose
#   bash scripts/deploy.sh backup     # внеочередная копия базы (с проверкой)
#   bash scripts/deploy.sh rollback [коммит]   # вернуться на последнюю ПРОВЕРЕННУЮ версию
#   bash scripts/deploy.sh restore ФАЙЛ --yes  # восстановить базу из копии
#   bash scripts/deploy.sh maintenance         # включить страницу «технические работы»
#   bash scripts/deploy.sh rollback-legacy --i-accept-known-vulnerabilities
#
# Порядок деплоя (каждый шаг печатает результат; при ошибке следующие не выполняются):
#   1. предполётная проверка: docker, файл настроек, обязательные настройки владельца и лимиты,
#      live выключен, свободное место, чистая рабочая папка, целостность базы;
#   2. копия базы (predeploy) + проверка целостности копии — без неё деплой не начинается;
#   3. git pull --ff-only;
#   4. СБОРКА образа ДО остановки работающей версии: если сборка не удалась, файлы
#      возвращаются, прежняя версия продолжает работать без изменений;
#   5. запуск, ожидание healthcheck;
#   6. проверка работающего приложения (scripts/verify_deploy.py внутри контейнера) и снаружи
#      через Caddy: версия, рыночные данные, сканер, вход по подписи, чужие данные закрыты,
#      запрещённые операции заблокированы, Telegram-бот, live выключен, копия БД;
#   7. проверка перезапуска: данные на месте, состояние восстановлено;
#   8. только после этого коммит записывается как «последняя проверенная версия».
#
# Если шаги 5–7 не пройдены:
#   • есть проверенная прежняя версия → автоматический возврат на неё и повторная проверка;
#   • проверенной версии нет (на сервере старая уязвимая версия) → ОНА НЕ ПОДНИМАЕТСЯ:
#     включается режим обслуживания (страница «технические работы», бот остановлен).
#     Вернуть старую версию можно только осознанно: rollback-legacy (с охраной маршрутов).
#
# Скрипт НЕ меняет .env, ключи, токены, пароли и режим брокера, не включает testnet/live
# и не удаляет данные пользователей.
set -uo pipefail

TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -n "${CP_PROJECT_DIR:-}" ]; then
  ROOT="$CP_PROJECT_DIR"
elif [ -f "$TOOLS_DIR/../docker-compose.yml" ]; then
  ROOT="$(cd "$TOOLS_DIR/.." && pwd)"
else
  ROOT="$(git -C "$PWD" rev-parse --show-toplevel 2>/dev/null || true)"
fi
[ -n "$ROOT" ] && [ -f "$ROOT/docker-compose.yml" ] || {
  echo "[x] Не найдена папка проекта (нет docker-compose.yml). Перейдите в неё командой cd и повторите."; exit 2; }
cd "$ROOT" || exit 2

PY="${CP_PYTHON:-python3}"
CURL="${CP_CURL:-curl}"
BK=data/backups
DB=data/journal.db
TS=$(date -u +%Y%m%d-%H%M%S)
HEALTH_WAIT="${CP_HEALTH_WAIT:-150}"
mkdir -p "$BK" 2>/dev/null || true

say()  { echo "$*"; }
ok()   { echo "  [ok] $*"; }
warn() { echo "  [!]  $*"; }
bad()  { echo "  [x]  $*"; }
step() { echo; echo "— $*"; }
die()  { echo "[x] $*"; exit "${2:-1}"; }

# ---------------------------------------------------------------- вспомогательное

pick_tool() {  # pick_tool имя_в_tools имя_в_репозитории
  if [ -f "$TOOLS_DIR/$1" ]; then echo "$TOOLS_DIR/$1"; elif [ -f "$ROOT/$2" ]; then echo "$ROOT/$2"; fi
}
BACKUP_PY="$(pick_tool backup.py core/backup.py)"
VERIFY_PY="$(pick_tool verify_deploy.py scripts/verify_deploy.py)"
CADDY_MAINT="$(pick_tool Caddyfile.maintenance scripts/Caddyfile.maintenance)"
CADDY_GUARD="$(pick_tool Caddyfile.guard scripts/Caddyfile.guard)"

dc() { docker compose "$@"; }

is_secure_commit() {  # в коммите есть серверная авторизация (Phase 02)
  git cat-file -e "$1:core/auth.py" 2>/dev/null
}

env_files() {  # файлы настроек, которые docker compose РЕАЛЬНО подключает (не предположение)
  dc config 2>/dev/null | awk '
    /^[[:space:]]+env_file:/ {f=1; next}
    f && /^[[:space:]]+-[[:space:]]/ {l=$0; sub(/^[[:space:]]+-[[:space:]]+(path:[[:space:]]+)?/,"",l); print l; next}
    f && /^[[:space:]]+path:/ {print $2; next}
    f && /^[[:space:]]+(required|format):/ {next}
    f {f=0}' | sort -u
}

env_has() {  # env_has ИМЯ — задано ли непустое значение хотя бы в одном файле (значение не печатается)
  local k="$1" f
  for f in $ENV_FILES; do
    grep -Eqs "^[[:space:]]*(export[[:space:]]+)?${k}=[\"']?[^\"'[:space:]]" "$f" && return 0
  done
  return 1
}

env_value() {  # значение НЕсекретной настройки (BROKER_MODE, DOMAIN)
  local k="$1" f v
  for f in $ENV_FILES; do
    v=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${k}=" "$f" 2>/dev/null | tail -1 | sed -E "s/^[^=]*=//; s/^[\"']//; s/[\"']\$//; s/[[:space:]]+\$//")
    [ -n "$v" ] && { echo "$v"; return; }
  done
}

container_id() { dc ps -q bot 2>/dev/null | head -1; }

wait_healthy() {  # wait_healthy секунды — ждёт по часам (SECONDS), а не по счётчику
  local limit="${1:-$HEALTH_WAIT}" start=$SECONDS cid st
  while :; do
    cid=$(container_id)
    if [ -n "$cid" ]; then
      st=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}nohealth{{end}}' "$cid" 2>/dev/null || echo unknown)
      case "$st" in
        healthy) return 0 ;;
        nohealth)  # образ без healthcheck: проверяем /healthz напрямую
          dc exec -T bot python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=3).status==200 else 1)" >/dev/null 2>&1 && return 0 ;;
      esac
    fi
    [ $((SECONDS - start)) -ge "$limit" ] && return 1
    sleep "${CP_POLL:-3}"
  done
}

run_verify() {  # run_verify [--quick|...]; печатает отчёт, код возврата = результат
  [ -n "$VERIFY_PY" ] || { bad "нет verify_deploy.py"; return 1; }
  dc exec -T bot python - --expected-version "$SHORT" "$@" < "$VERIFY_PY"
}

public_checks() {  # проверка снаружи, через Caddy (--resolve: на этот же сервер, без DNS)
  local domain code hdrs rc=0
  domain=$(env_value DOMAIN)
  if [ -z "$domain" ]; then warn "DOMAIN не найден в настройках — внешняя проверка пропущена"; return 0; fi
  command -v "$CURL" >/dev/null 2>&1 || { warn "curl не установлен — внешняя проверка пропущена"; return 0; }
  local R=(--resolve "$domain:443:127.0.0.1" --max-time 20 -sS)
  code=$("$CURL" "${R[@]}" -o /dev/null -w '%{http_code}' "https://$domain/healthz" 2>/dev/null) || true; code="${code: -3}"; [ -n "$code" ] || code=000
  [ "$code" = "200" ] && ok "снаружи: https://$domain/healthz → 200" || { bad "снаружи: /healthz → $code"; rc=1; }
  code=$("$CURL" "${R[@]}" -o /dev/null -w '%{http_code}' "https://$domain/api/paper/1" 2>/dev/null) || true; code="${code: -3}"; [ -n "$code" ] || code=000
  [ "$code" = "401" ] && ok "снаружи: личные данные без входа закрыты (401)" || { bad "снаружи: /api/paper/1 без входа → $code (ожидалось 401)"; rc=1; }
  code=$("$CURL" "${R[@]}" -o /dev/null -w '%{http_code}' -X POST -H 'X-CP-Request: 1' -H 'Content-Type: application/json' -d '{}' "https://$domain/api/me/paper/open" 2>/dev/null) || true; code="${code: -3}"; [ -n "$code" ] || code=000
  [ "$code" = "401" ] && ok "снаружи: открытие позиции без входа закрыто (401)" || { bad "снаружи: POST /api/me/paper/open → $code (ожидалось 401)"; rc=1; }
  hdrs=$("$CURL" "${R[@]}" -D - -o /dev/null "https://$domain/" 2>/dev/null | tr -d '\r')
  echo "$hdrs" | grep -qi '^content-security-policy' && ok "снаружи: Content-Security-Policy отдаётся" || { bad "снаружи: нет заголовка Content-Security-Policy"; rc=1; }
  return $rc
}

write_override() {  # write_override режим файл_caddy → путь override-файла compose
  local f="$BK/compose.$1.yml"
  cat > "$f" <<EOF
# Создано scripts/deploy.sh ($1). Подменяет только конфиг Caddy; основной compose не меняется.
services:
  caddy:
    volumes:
      - $2:/etc/caddy/Caddyfile:ro
EOF
  echo "$f"
}

enter_maintenance() {
  step "Режим обслуживания: сайт и API закрыты, бот остановлен"
  [ -n "$CADDY_MAINT" ] || { bad "нет Caddyfile.maintenance"; return 1; }
  local ov; ov=$(write_override maintenance "$CADDY_MAINT")
  dc stop bot >/dev/null 2>&1 || true
  if dc -f docker-compose.yml -f "$ov" up -d --no-deps caddy >/dev/null 2>&1; then
    echo maintenance > "$BK/mode"
    ok "публично отдаётся только страница «Технические работы» (503); данные и .env не тронуты"
  else
    bad "не удалось запустить Caddy в режиме обслуживания. Остановите сайт вручную: docker compose stop bot caddy"
    dc stop caddy >/dev/null 2>&1 || true
    echo stopped > "$BK/mode"
    return 1
  fi
}

restore_prev() {  # вернуть файлы проекта ровно на коммит, который был до деплоя
  if [ "$ORIG_REF" != "$PREV" ] && git show-ref --verify --quiet "refs/heads/$ORIG_REF"; then
    git checkout -q -B "$ORIG_REF" "$PREV" >/dev/null 2>&1
  else
    git checkout -q --detach "$PREV" >/dev/null 2>&1
  fi
}

build_images() {  # build_images [доп. аргументы compose] — код возврата = код docker compose build
  local log rc; log=$(mktemp)
  dc "$@" build > "$log" 2>&1; rc=$?
  tail -5 "$log" | sed 's/^/     /'
  rm -f "$log"
  return $rc
}

switch_to() {  # switch_to коммит — checkout, сборка, запуск (без остановки при неудаче сборки)
  git checkout --detach "$1" >/dev/null 2>&1 || return 1
  SHORT=$(git rev-parse --short HEAD)
  export APP_VERSION="$SHORT-$TS"
  build_images || return 2
  dc up -d >/dev/null 2>&1 || return 3
  return 0
}

after_failed() {  # after_failed ПРИЧИНА — вернуть проверенную версию либо режим обслуживания
  local reason="$1" good
  echo
  bad "ДЕПЛОЙ НЕ ПРОШЁЛ: $reason"
  good=$(cat "$BK/last-good-commit" 2>/dev/null || true)
  if [ -n "$good" ] && [ "$good" != "${NEW:-}" ] && git cat-file -e "$good^{commit}" 2>/dev/null && is_secure_commit "$good"; then
    step "Возврат на последнюю проверенную версию ${good:0:9}"
    if switch_to "$good" && wait_healthy "$HEALTH_WAIT" && run_verify --quick >/dev/null 2>&1; then
      echo normal > "$BK/mode"
      ok "проверенная версия ${good:0:9} снова работает и прошла проверки"
      say; say "Итог: обновление НЕ применено, сайт работает на прежней проверенной версии."
      return 1
    fi
    bad "проверенная версия не поднялась или не прошла проверку"
  else
    warn "проверенной безопасной версии для возврата нет"
    [ -n "${PREV:-}" ] && ! is_secure_commit "$PREV" && warn "прежняя версия ${PREV:0:9} содержит известные критические уязвимости и автоматически не поднимается"
  fi
  enter_maintenance || true
  say; say "Что делать дальше:"
  say "  1) Пришлите разработчику (Claude Code) вывод этой команды и: docker compose logs --tail 100 bot"
  say "  2) После исправления снова: bash scripts/deploy.sh"
  say "  3) Крайняя мера (осознанно, с охраной маршрутов): bash scripts/deploy.sh rollback-legacy --i-accept-known-vulnerabilities"
  return 1
}

# ---------------------------------------------------------------- предполётная проверка

preflight() {  # preflight [no-fetch] → 0 если всё готово; печатает блокеры
  local blockers=0 allow="${ALLOW_UNCONFIGURED:-0}" f m free
  step "Проверка готовности сервера"
  command -v git >/dev/null 2>&1 || { bad "git не установлен"; return 1; }
  command -v docker >/dev/null 2>&1 || { bad "docker не установлен"; return 1; }
  if docker info >/dev/null 2>&1; then ok "docker работает"; else bad "docker недоступен (нужен sudo или группа docker)"; return 1; fi
  dc version >/dev/null 2>&1 && ok "docker compose доступен" || { bad "docker compose недоступен"; return 1; }
  command -v "$PY" >/dev/null 2>&1 && ok "python для копий базы: $PY" || { bad "не найден $PY (нужен для проверки копий)"; blockers=$((blockers+1)); }
  [ -n "$BACKUP_PY" ] && ok "инструмент копий: найден" || { bad "нет backup.py"; blockers=$((blockers+1)); }
  [ -n "$VERIFY_PY" ] && ok "проверка деплоя: найдена" || { bad "нет verify_deploy.py"; blockers=$((blockers+1)); }

  ENV_FILES=$(env_files)
  if [ -z "$ENV_FILES" ]; then
    bad "docker compose не подключает ни одного env-файла (или compose-конфиг невалиден): запустите 'bash scripts/deploy.sh envfile'"
    return 1
  fi
  for f in $ENV_FILES; do
    if [ -f "$f" ]; then ok "файл настроек (реально используется compose): $f"; else bad "файл настроек $f не существует"; blockers=$((blockers+1)); fi
  done

  say "  Обязательные настройки (проверяются только имена, значения не показываются):"
  for k in BOT_TOKEN DOMAIN; do
    env_has "$k" && ok "$k задан" || { bad "$k не задан"; blockers=$((blockers+1)); }
  done
  local miss=0
  env_has OWNER_TELEGRAM_IDS && ok "OWNER_TELEGRAM_IDS задан" || { miss=$((miss+1)); bad "OWNER_TELEGRAM_IDS не задан"; }
  if env_has SAFETY_MAX_DAILY_LOSS_USDT || grep -Eqs '^BROKER_MAX_DAILY_LOSS_USDT=[\"'"'"']?[1-9]' $ENV_FILES; then ok "дневной лимит убытка задан"; else miss=$((miss+1)); bad "SAFETY_MAX_DAILY_LOSS_USDT не задан"; fi
  for k in SAFETY_MAX_POSITION_USDT SAFETY_MAX_OPEN_POSITIONS SAFETY_MAX_DATA_AGE_SEC; do
    env_has "$k" && ok "$k задан" || { miss=$((miss+1)); bad "$k не задан"; }
  done
  if [ "$miss" -gt 0 ]; then
    if [ "$allow" = "1" ]; then
      warn "настройки владельца не заданы, но указан --allow-unconfigured: платформа запустится, Paper Trading и действия владельца будут заблокированы"
    else
      bad "без настроек владельца деплой не выполняется (см. DEPLOY.md, «Настройки владельца»). Если нужно запустить платформу с заблокированными сделками: --allow-unconfigured"
      blockers=$((blockers+1))
    fi
  fi

  m=$(env_value BROKER_MODE | tr 'A-Z' 'a-z')
  case "$m" in
    live)    bad "в настройках BROKER_MODE=live — деплой остановлен (live включается только осознанно и отдельным решением)"; blockers=$((blockers+1)) ;;
    testnet) warn "BROKER_MODE=testnet — скрипт этого не менял" ;;
    *)       ok "live выключен (BROKER_MODE=${m:-paper})" ;;
  esac

  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then bad "в папке проекта есть локальные изменения отслеживаемых файлов — деплой остановлен"; blockers=$((blockers+1)); else ok "рабочая папка чистая"; fi
  free=$(df -Pk "$ROOT" 2>/dev/null | awk 'NR==2{print int($4/1024)}')
  if [ -n "$free" ]; then
    if [ "$free" -lt 1024 ]; then bad "свободно ${free} МБ — мало (нужно ≥ 1024 МБ для сборки)"; blockers=$((blockers+1)); else ok "свободно ${free} МБ"; fi
  fi
  if [ -f "$DB" ]; then
    if "$PY" "$BACKUP_PY" check-db --db "$DB" >/dev/null 2>&1; then ok "целостность базы ($DB) проверена"; else bad "база $DB повреждена (integrity)"; blockers=$((blockers+1)); fi
  else
    warn "файла базы $DB нет (чистая установка)"
  fi
  [ "$blockers" -eq 0 ]
}

# ---------------------------------------------------------------- команды

cmd_envfile() {
  step "Какой файл настроек использует docker compose"
  ENV_FILES=$(env_files)
  if [ -z "$ENV_FILES" ]; then bad "compose не подключает env-файлы или конфиг невалиден (docker compose config)"; return 1; fi
  for f in $ENV_FILES; do
    if [ -f "$f" ]; then
      ok "$f — существует, права $(stat -c '%a' "$f" 2>/dev/null || echo '?'), заданных настроек: $(grep -Ecs '^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=.+' "$f")"
      say "     Заданные имена (значения не показываются):"
      grep -Eos '^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*=.+' "$f" | sed -E 's/^[[:space:]]*(export[[:space:]]+)?//; s/=.*//' | sed 's/^/       /'
    else
      bad "$f — НЕ существует"
    fi
  done
  say "  Ещё в папке проекта лежат файлы *.env: $(ls -1 ./*.env .env 2>/dev/null | tr '\n' ' ')"
  say "  Важно: используется только то, что перечислено выше как «реально используется compose»."
}

cmd_status() {
  step "Состояние"
  say "  Папка проекта: $ROOT"
  say "  Коммит: $(git rev-parse --short HEAD 2>/dev/null) ($(is_secure_commit HEAD && echo 'версия с серверной авторизацией' || echo 'СТАРАЯ версия без серверной авторизации'))"
  say "  Режим: $(cat "$BK/mode" 2>/dev/null || echo 'не записан (нормальный)')"
  say "  Последняя проверенная версия: $(cut -c1-9 "$BK/last-good-commit" 2>/dev/null || echo 'нет')"
  dc ps 2>/dev/null | sed 's/^/  /'
  [ -n "$BACKUP_PY" ] && "$PY" "$BACKUP_PY" list --dir "$BK" 2>/dev/null | head -5 | sed 's/^/  копия: /'
}

cmd_backup() {
  [ -f "$DB" ] || die "нет файла $DB"
  "$PY" "$BACKUP_PY" create --db "$DB" --dir "$BK" --kind predeploy || die "копия не создана или не прошла проверку"
}

validate_caddy_files() {  # синтаксис аварийных конфигов Caddy (не блокирует, но предупреждает заранее)
  local f
  for f in "$CADDY_MAINT" "$CADDY_GUARD"; do
    [ -n "$f" ] || continue
    if docker run --rm -e DOMAIN=check.example.test -v "$f:/etc/caddy/Caddyfile:ro" caddy:2 caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1; then
      ok "конфиг Caddy $(basename "$f"): синтаксис верный"
    else
      warn "конфиг Caddy $(basename "$f") не прошёл проверку синтаксиса (или образ caddy:2 недоступен) — режим обслуживания может не включиться; сообщите разработчику"
    fi
  done
}

cmd_check() {
  ALLOW_UNCONFIGURED="${ALLOW_UNCONFIGURED:-0}"
  git fetch origin main >/dev/null 2>&1 && ok_fetch=1 || ok_fetch=0
  say "Папка проекта: $ROOT"
  say "Сейчас: $(git rev-parse --short HEAD) ($(is_secure_commit HEAD && echo 'с серверной авторизацией' || echo 'СТАРАЯ версия: известные уязвимости'))"
  [ "$ok_fetch" = 1 ] && say "На GitHub (origin/main): $(git rev-parse --short origin/main)" || warn "не удалось связаться с GitHub (git fetch)"
  if preflight; then
    validate_caddy_files
    echo; ok "ГОТОВО. Запустите: bash scripts/deploy.sh   (ничего пока не изменено)"; return 0
  fi
  echo; bad "НЕ ГОТОВО — исправьте пункты [x] выше. Ничего не изменено."; return 1
}

cmd_deploy() {
  ORIG_REF=$(git symbolic-ref -q --short HEAD || git rev-parse HEAD)
  PREV=$(git rev-parse HEAD)
  step "Шаг 1/8. Предполётная проверка"
  git fetch origin main >/dev/null 2>&1 || die "git fetch не удался (нет связи с GitHub?)"
  preflight || die "Деплой остановлен: исправьте пункты [x]. Ничего не изменено."

  step "Шаг 2/8. Копия базы и проверка копии"
  if [ -f "$DB" ]; then
    "$PY" "$BACKUP_PY" create --db "$DB" --dir "$BK" --kind predeploy || die "Копия базы не создана/не прошла проверку — деплой остановлен. Ничего не изменено."
  else
    warn "базы ещё нет — копия не нужна"
  fi
  echo "$PREV" > "$BK/prev-commit"

  step "Шаг 3/8. Получение новой версии (git pull --ff-only)"
  git checkout main >/dev/null 2>&1 || die "не удалось переключиться на main (локальные изменения?)"
  git pull --ff-only origin main >/dev/null 2>&1 || { restore_prev; die "git pull --ff-only не удался (история разошлась). Ничего не изменено."; }
  NEW=$(git rev-parse HEAD)
  is_secure_commit "$NEW" && ok "новая версия ${NEW:0:9}" || warn "новая версия ${NEW:0:9} не содержит серверной авторизации"
  if [ "$NEW" = "$PREV" ] && [ "$(cat "$BK/mode" 2>/dev/null || echo normal)" = normal ]; then
    warn "код не изменился (уже ${NEW:0:9}); выполняется пересборка и проверка"
  fi

  step "Шаг 4/8. Сборка (работающая версия пока не остановлена)"
  SHORT=$(git rev-parse --short HEAD)
  export APP_VERSION="$SHORT-$TS"
  if ! build_images; then
    restore_prev
    bad "СБОРКА НЕ УДАЛАСЬ. Файлы проекта возвращены на ${PREV:0:9}; прежняя версия продолжает работать без изменений."
    exit 2
  fi
  ok "образ собран"

  step "Шаг 5/8. Запуск и healthcheck"
  if ! dc up -d >/dev/null 2>&1; then after_failed "docker compose up не удался"; exit 1; fi
  if wait_healthy "$HEALTH_WAIT"; then ok "контейнер bot здоров (healthcheck)"; else after_failed "контейнер не стал healthy за ${HEALTH_WAIT} с"; exit 1; fi
  dc logs --since 90s bot 2>/dev/null | grep -qi "TelegramConflictError" && { after_failed "Telegram сообщает конфликт: тем же токеном бот запущен ещё где-то (например, на другом компьютере)"; exit 1; }

  step "Шаг 6/8. Проверка работающего приложения"
  VOUT=$(mktemp); vflags=()
  [ "${ALLOW_UNCONFIGURED:-0}" = "1" ] && vflags+=(--allow-unconfigured)
  run_verify ${vflags[@]+"${vflags[@]}"} | tee "$VOUT"; vrc=${PIPESTATUS[0]}
  rm -f "$VOUT"
  [ "$vrc" = "0" ] || { after_failed "проверка приложения не пройдена (см. строки [FAIL] выше)"; exit 1; }
  say "  Проверка снаружи (через Caddy и HTTPS):"
  public_checks || { after_failed "внешняя проверка не пройдена"; exit 1; }

  if [ "${NO_RESTART_CHECK:-0}" != "1" ]; then
    step "Шаг 7/8. Проверка перезапуска (бот будет перезапущен на ~30 секунд)"
    SNAP=$(run_verify --snapshot | tail -1)
    dc restart bot >/dev/null 2>&1 || { after_failed "docker compose restart не удался"; exit 1; }
    wait_healthy "$HEALTH_WAIT" || { after_failed "после перезапуска контейнер не стал healthy"; exit 1; }
    run_verify --compare "$SNAP" || { after_failed "после перезапуска данные/состояние не восстановились"; exit 1; }
  else
    warn "Шаг 7/8 пропущен (--no-restart-check)"
  fi

  step "Шаг 8/8. Фиксация"
  echo "$NEW" > "$BK/last-good-commit"
  date -u +%FT%TZ > "$BK/last-good-at"
  echo normal > "$BK/mode"
  ok "версия ${NEW:0:9} записана как последняя проверенная"
  say; say "ГОТОВО: ${NEW:0:9} работает и прошла все проверки. Откат при необходимости: bash scripts/deploy.sh rollback"
}

cmd_rollback() {
  local target="${1:-$(cat "$BK/last-good-commit" 2>/dev/null || true)}"
  [ -n "$target" ] || die "нет проверенной версии для отката ($BK/last-good-commit пуст). Для аварийного возврата старой версии: rollback-legacy."
  git cat-file -e "$target^{commit}" 2>/dev/null || die "коммит $target не найден"
  if ! is_secure_commit "$target"; then
    die "Коммит ${target:0:9} — старая версия с известными критическими уязвимостями. Обычный rollback на неё запрещён. Осознанный вариант: rollback-legacy."
  fi
  preflight_min
  [ -f "$DB" ] && { "$PY" "$BACKUP_PY" create --db "$DB" --dir "$BK" --kind predeploy || die "копия базы не создана — откат остановлен"; }
  step "Откат на ${target:0:9}"
  NEW="$target"; PREV=$(git rev-parse HEAD)
  switch_to "$target"; rc=$?
  [ "$rc" = 0 ] || { bad "переключение/сборка не удались (код $rc)"; git checkout --detach "$PREV" >/dev/null 2>&1; exit 1; }
  wait_healthy "$HEALTH_WAIT" || { after_failed "после отката контейнер не стал healthy"; exit 1; }
  run_verify --quick || { after_failed "после отката проверка не пройдена"; exit 1; }
  echo "$target" > "$BK/last-good-commit"; echo normal > "$BK/mode"
  ok "откат выполнен и проверен"
}

preflight_min() {
  command -v docker >/dev/null 2>&1 || die "docker не установлен"
  docker info >/dev/null 2>&1 || die "docker недоступен (нужен sudo или группа docker)"
  ENV_FILES=$(env_files)
}

cmd_rollback_legacy() {
  [ "${1:-}" = "--i-accept-known-vulnerabilities" ] || die "Эта команда возвращает СТАРУЮ версию с известными критическими уязвимостями. Добавьте флаг --i-accept-known-vulnerabilities, если вы это осознаёте."
  local target; target=$(cat "$BK/prev-commit" 2>/dev/null || true)
  [ -n "$target" ] || die "нет сохранённого прежнего коммита ($BK/prev-commit)"
  preflight_min
  step "АВАРИЙНЫЙ возврат на старую версию ${target:0:9} в охраняемом режиме"
  warn "Старая версия не проверяет вход в Telegram. Публично закрываются: /api/paper*, /api/journal*, /api/alerts*, /api/me*, /api/auth*, /api/admin*, а также все POST/PUT/PATCH/DELETE."
  [ -n "$CADDY_GUARD" ] || die "нет Caddyfile.guard"
  local ov; ov=$(write_override guard "$CADDY_GUARD")
  git checkout --detach "$target" >/dev/null 2>&1 || die "checkout $target не удался"
  export APP_VERSION="$(git rev-parse --short HEAD)-legacy-$TS"
  dc -f docker-compose.yml -f "$ov" build 2>&1 | tail -3
  [ "${PIPESTATUS[0]}" = "0" ] || die "сборка старой версии не удалась; включаю режим обслуживания"
  dc -f docker-compose.yml -f "$ov" up -d >/dev/null 2>&1 || die "запуск не удался"
  echo guard > "$BK/mode"
  ok "старая версия работает ТОЛЬКО в охраняемом режиме. Как можно скорее выполните: bash scripts/deploy.sh"
}

cmd_restore() {
  local file="${1:-}" yes="${2:-}"
  [ -n "$file" ] && [ -f "$file" ] || die "Укажите файл копии: bash scripts/deploy.sh restore data/backups/daily-….db --yes"
  [ "$yes" = "--yes" ] || die "Восстановление заменит текущую базу. Добавьте --yes. (Текущая база будет сохранена в копию before-restore.)"
  preflight_min
  "$PY" "$BACKUP_PY" verify "$file" || die "копия не прошла проверку — восстановление не выполнено"
  [ -f "$DB" ] && { "$PY" "$BACKUP_PY" create --db "$DB" --dir "$BK" --kind predeploy || die "не удалось сохранить текущую базу — восстановление остановлено"; }
  dc stop bot >/dev/null 2>&1
  cp "$file" "$DB.restoring" && mv -f "$DB.restoring" "$DB" || die "не удалось заменить базу"
  rm -f "$DB-journal" "$DB-wal" "$DB-shm"
  dc up -d bot >/dev/null 2>&1
  wait_healthy "$HEALTH_WAIT" && ok "база восстановлена из $(basename "$file"), бот работает" || die "бот не поднялся после восстановления: docker compose logs --tail 100 bot"
}

# ---------------------------------------------------------------- точка входа

CMD="${1:-deploy}"
case "$CMD" in --help) ;; --*) CMD=deploy ;; *) [ $# -gt 0 ] && shift ;; esac
ALLOW_UNCONFIGURED=0; NO_RESTART_CHECK=0; REST=()
for a in "$@"; do
  case "$a" in
    --allow-unconfigured) ALLOW_UNCONFIGURED=1 ;;
    --no-restart-check)   NO_RESTART_CHECK=1 ;;
    *) REST+=("$a") ;;
  esac
done
SHORT=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)

case "$CMD" in
  check)      cmd_check ;;
  deploy)     cmd_deploy ;;
  status)     cmd_status ;;
  envfile)    cmd_envfile ;;
  backup)     cmd_backup ;;
  rollback)   cmd_rollback "${REST[@]:-}" ;;
  rollback-legacy) cmd_rollback_legacy "${REST[@]:-}" ;;
  restore)    cmd_restore "${REST[@]:-}" ;;
  maintenance) preflight_min; CADDY_MAINT="$CADDY_MAINT"; enter_maintenance ;;
  help|-h|--help) sed -n '2,36p' "$0" ;;
  *) die "Неизвестная команда: $CMD (bash scripts/deploy.sh help)" ;;
esac
