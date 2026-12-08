#!/usr/bin/env bash
# Изолированный staging на ТОМ ЖЕ сервере (Phase 07.2). Запускать НА СЕРВЕРЕ пользователем deploy.
#
#   bash staging.sh up ПОЛНЫЙ_SHA   # порог ресурсов → код коммита → образ → копия базы → запуск без портов
#   bash staging.sh check           # verify_deploy --quick + staging_check внутри контейнера + изоляция снаружи
#   bash staging.sh restart         # снимок → перезапуск → сравнение (восстановление после рестарта)
#   bash staging.sh soak МИНУТ      # замеры ресурсов staging и production каждые 30 с
#   bash staging.sh status          # что запущено
#   bash staging.sh down            # удалить контейнер, том, образ, копию базы (результаты остаются)
#   bash staging.sh login TG_ID     # подписанный тестовым токеном staging initData для входа (только этот staging)
#
# Необязательно (Phase 11, проверка единой платформы в настоящем браузере):
#   STAGING_3D=/путь/к/3d           каталог сборки 3D (releases/<build> + current) монтируется только для чтения, CP_3D_DIR=/app/3d
#   STAGING_BROWSER_PORT=18090      порт публикуется ТОЛЬКО на 127.0.0.1 сервера; снаружи доступ лишь через ssh -L
#
# Изоляция от production:
#   • отдельный compose-проект cpstaging, отдельный том cpstaging_data, отдельная сеть, НЕТ опубликованных портов,
#     mini-app слушает только 127.0.0.1 внутри своего контейнера;
#   • копия базы (backup API SQLite, проверенная), production-база только читается;
#   • без Telegram polling и рассылок (scripts/staging_app.py), токен бота — случайный тестовый (к боту не подходит);
#   • из настроек production копируются только несекретные ключи по белому списку (лимиты, режим paper, политика);
#     ключей бирж, паролей и токенов в staging нет;
#   • лимиты: 0.5 CPU, 512 МБ RAM без swap, 256 процессов, логи ≤ 20 МБ; без автоперезапуска;
#   • перед запуском — порог свободных ресурсов; если его нет, staging не запускается.
set -uo pipefail

PROD="${CP_PROJECT_DIR:-$(head -1 "$HOME/cp-tools/project-dir" 2>/dev/null || echo /opt/cryptopilot)}"
SD="${CP_STAGING_DIR:-$HOME/cp-staging}"
P=cpstaging
RES="$SD/results"
MIN_MEM_MB=1024; MIN_DISK_MB=3072; MAX_LOAD="1.50"
# Пакет дневных свечей для торговой команды (scripts/export_research_daily.py): production-копия или загруженный файл
RESEARCH_SEED="${CP_RESEARCH_DB:-$PROD/data/research_daily.db}"
[ -f "$RESEARCH_SEED" ] || RESEARCH_SEED="$HOME/cp-upload/research_daily.db"
mkdir -p "$RES"
BROWSER_PORT="${STAGING_BROWSER_PORT:-}"
STAGING_3D_DIR="${STAGING_3D:-}"
if [ -n "$BROWSER_PORT" ] && ! { [[ "$BROWSER_PORT" =~ ^[0-9]{4,5}$ ]] && [ "$BROWSER_PORT" -ge 1024 ] && [ "$BROWSER_PORT" -le 65535 ]; }; then
  echo "[x] STAGING_BROWSER_PORT: нужен номер порта 1024–65535"; exit 1
fi

say() { echo "$*"; }
ok()  { echo "  [ok] $*"; }
bad() { echo "  [x]  $*"; }
die() { echo "[x] $*"; exit "${2:-1}"; }
dc()  {
  local extra=()
  [ -f "$SD/compose.browser.yml" ] && extra=(-f "$SD/compose.browser.yml")
  docker compose -p "$P" -f "$SD/compose.yml" "${extra[@]}" "$@"
}

mem_avail_mb() { awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo; }
disk_free_mb() { df -Pm / | awk 'NR==2 {print $4}'; }
load1()        { cut -d' ' -f1 /proc/loadavg; }
prod_health()  { docker inspect -f '{{.State.Health.Status}}' cryptopilot-bot-1 2>/dev/null || echo none; }

gate() {  # порог ресурсов: staging не должен мешать production
  local m d l h
  m=$(mem_avail_mb); d=$(disk_free_mb); l=$(load1); h=$(prod_health)
  say "  ресурсы: свободно RAM ${m} МБ, диск ${d} МБ, нагрузка ${l}; production: ${h}"
  [ "$m" -ge "$MIN_MEM_MB" ] || die "мало свободной памяти (< ${MIN_MEM_MB} МБ) — staging не запускается"
  [ "$d" -ge "$MIN_DISK_MB" ] || die "мало места на диске (< ${MIN_DISK_MB} МБ) — staging не запускается"
  awk -v l="$l" -v m="$MAX_LOAD" 'BEGIN {exit !(l < m)}' || die "высокая нагрузка (≥ ${MAX_LOAD}) — staging не запускается"
  [ "$h" = "healthy" ] || die "production не в состоянии healthy — staging не запускается"
}

wait_healthy() {
  local s
  for _ in $(seq 1 60); do
    s=$(docker inspect -f '{{.State.Health.Status}}' "$P-app-1" 2>/dev/null || echo none)
    [ "$s" = "healthy" ] && return 0
    [ "$s" = "unhealthy" ] && return 1
    sleep 3
  done
  return 1
}

write_env() {  # только несекретные ключи production + тестовые значения staging; значения не печатаются
  local f="$SD/staging.env" tok
  umask 077
  grep -E '^(OWNER_TELEGRAM_IDS|ADMIN_TELEGRAM_IDS|SAFETY_[A-Z_]+|PAPER_[A-Z_]+|BROKER_MODE|CSP_MODE|DATA_POLICY_DENY|MDE_SOURCES|MDE_HISTORY_MAX_MB|MDE_POLICY_DENY)=' \
    "$PROD/.env" | grep -Ev '^[A-Z_]*(KEY|SECRET|TOKEN|PASS)[A-Z_]*=' > "$f"
  tok="$(shuf -i 100000000-999999999 -n1):$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 35)"
  {
    echo "BOT_TOKEN=$tok"
    echo "DOMAIN=staging.invalid"
    echo "CP_STAGING=1"
    echo "BACKUP_ENABLED=0"
    echo "APP_VERSION=${SHA:0:12}-staging"
    if [ -n "$BROWSER_PORT" ]; then
      echo "MINIAPP_HOST=0.0.0.0"     # внутри контейнера; на хосте порт привязан только к 127.0.0.1 (compose.browser.yml)
    else
      echo "MINIAPP_HOST=127.0.0.1"
    fi
    echo "MINIAPP_PORT=8080"
    [ -n "$STAGING_3D_DIR" ] && echo "CP_3D_DIR=/app/3d"
    echo "RATE_LIMIT_SCALE=10"
    # Целевая конфигурация корпорации (Phase 08): панель владельца и автопилот в виртуальном режиме.
    # STAGING_CORP=0 — проверить версию без корпорации (как до Phase 08).
    if [ "${STAGING_CORP:-1}" = "1" ]; then
      echo "CORP_API_ENABLED=1"
      echo "CORP_OWNER_AUTOPILOT=1"
      [ -f "$RESEARCH_SEED" ] && echo "RESEARCH_DAILY_DB_PATH=/app/data/research_daily.db"
    fi
  } >> "$f"
  grep -q '^BROKER_MODE=live' "$f" && die "в настройках production BROKER_MODE=live — staging не запускается"
  ok "staging.env: $(wc -l < "$f") ключей (несекретные из production по белому списку + тестовые)"
}

write_compose() {
  cat > "$SD/compose.yml" <<EOF
name: $P
services:
  app:
    image: cpstaging-app:$TAG
    command: ["python", "scripts/staging_app.py"]
    env_file: staging.env
    restart: "no"
    cpus: 0.5
    mem_limit: 512m
    memswap_limit: 512m
    pids_limit: 256
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    volumes:
      - data:/app/data
    networks: [stg]
    logging:
      driver: json-file
      options: {max-size: "10m", max-file: "2"}
volumes:
  data:
networks:
  stg:
    driver: bridge
EOF
  rm -f "$SD/compose.browser.yml"
  if [ -n "$BROWSER_PORT" ] || [ -n "$STAGING_3D_DIR" ]; then
    if [ -n "$STAGING_3D_DIR" ]; then
      [ -d "$STAGING_3D_DIR/current" ] || die "STAGING_3D: нет $STAGING_3D_DIR/current"
    fi
    {
      echo "services:"
      echo "  app:"
      [ -n "$BROWSER_PORT" ] && echo "    ports: [\"127.0.0.1:$BROWSER_PORT:8080\"]"
      [ -n "$STAGING_3D_DIR" ] && echo "    volumes: [\"$STAGING_3D_DIR:/app/3d:ro\"]"
    } > "$SD/compose.browser.yml"
    ok "дополнение compose: ${BROWSER_PORT:+порт 127.0.0.1:$BROWSER_PORT }${STAGING_3D_DIR:+3D из $STAGING_3D_DIR (только чтение)}"
  fi
}

cmd_up() {
  SHA="${1:-}"
  [[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "нужен полный SHA коммита (40 символов)"
  TAG="${SHA:0:12}"
  say "— Порог ресурсов"; gate
  say "— Код коммита ${TAG}"
  # все ветки origin (в т.ч. рабочая ветка PR): staging проверяет точный коммит до его попадания в main
  git -C "$PROD" fetch -q origin "+refs/heads/*:refs/remotes/origin/*" || die "git fetch не удался"
  git -C "$PROD" cat-file -e "$SHA^{commit}" 2>/dev/null || die "коммит $TAG не найден"
  rm -rf "$SD/src" && mkdir -p "$SD/src"
  git -C "$PROD" archive "$SHA" | tar -x -C "$SD/src" || die "не удалось распаковать код"
  ok "код распакован в $SD/src (рабочая папка production не тронута)"
  say "— Образ cpstaging-app:${TAG}"
  docker build -q -t "cpstaging-app:$TAG" "$SD/src" >/dev/null || die "сборка образа не удалась"
  ok "образ собран; production за время сборки: $(prod_health)"
  say "— Настройки и compose"; write_env; write_compose
  say "— Копия базы production (backup API SQLite, с проверкой)"
  rm -rf "$SD/seed" && mkdir -p "$SD/seed"
  python3 "$HOME/cp-tools/backup.py" create --db "$PROD/data/journal.db" --dir "$SD/seed" --kind predeploy \
    || die "копия базы не создана"
  local seed; seed=$(ls -t "$SD"/seed/*.db 2>/dev/null | head -1); [ -n "$seed" ] || die "нет файла копии"
  dc down -v >/dev/null 2>&1 || true
  docker volume create "${P}_data" >/dev/null
  docker run --rm --network none -v "${P}_data:/app/data" -v "$seed:/seed.db:ro" "cpstaging-app:$TAG" \
    sh -c 'cp /seed.db /app/data/journal.db && chmod 600 /app/data/journal.db' || die "копия не помещена в том staging"
  ok "копия базы помещена в том ${P}_data ($(stat -c %s "$seed") байт)"
  if [ "${STAGING_CORP:-1}" = "1" ] && [ -f "$RESEARCH_SEED" ]; then
    docker run --rm --network none -v "${P}_data:/app/data" -v "$RESEARCH_SEED:/research.db:ro" "cpstaging-app:$TAG" \
      sh -c 'cp /research.db /app/data/research_daily.db' || die "исследовательская история не помещена в том staging"
    ok "исследовательская история (дневные свечи) помещена в том ($(stat -c %s "$RESEARCH_SEED") байт)"
  fi
  say "— Запуск"
  dc up -d >/dev/null 2>&1 || die "docker compose up не удался"
  wait_healthy && ok "staging healthy" || { dc logs --tail 40 app; die "staging не стал healthy"; }
  echo "$SHA" > "$SD/SHA"
  cmd_isolation
}

cmd_isolation() {  # проверка снаружи контейнера: порты, сеть, лимиты, production не затронут
  local c="$P-app-1" ports ip
  say "— Изоляция"
  ports=$(docker port "$c" 2>/dev/null)
  if [ -z "$ports" ]; then ok "опубликованных портов нет"
  elif [ -n "$BROWSER_PORT" ] && ! echo "$ports" | grep -qv "127.0.0.1:$BROWSER_PORT\$"; then
    ok "порт для браузера только на loopback сервера: $(echo "$ports" | tr '\n' ' ')"
  else bad "опубликованы порты: $ports"; fi
  ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$c")
  if [ -n "$BROWSER_PORT" ]; then ok "режим браузера: mini-app слушает 0.0.0.0 внутри своей сети staging"
  elif curl -s -m 3 -o /dev/null "http://$ip:8080/healthz"; then bad "mini-app staging доступен с хоста по $ip:8080"
  else ok "mini-app staging недоступен извне контейнера (слушает 127.0.0.1)"; fi
  ok "сеть: $(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$c")"
  ok "лимиты: CPU $(docker inspect -f '{{.HostConfig.NanoCpus}}' "$c" | awk '{print $1/1e9}'), RAM $(( $(docker inspect -f '{{.HostConfig.Memory}}' "$c") / 1048576 )) МБ, процессов $(docker inspect -f '{{.HostConfig.PidsLimit}}' "$c"), restart=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$c")"
  ok "тома: $(docker inspect -f '{{range .Mounts}}{{.Name}}→{{.Destination}} {{end}}' "$c")"
  ok "прослушиваемые порты хоста: $(ss -ltnH | awk '{print $4}' | sed 's/.*://' | sort -un | tr '\n' ' ')"
  ok "production: $(prod_health), перезапусков $(docker inspect -f '{{.RestartCount}}' cryptopilot-bot-1)"
}

cmd_check() {
  local rc=0
  say "— verify_deploy --quick (внутри staging)"
  dc exec -T app python - --quick --expected-version "$(head -c 12 "$SD/SHA")-staging" < "$SD/src/scripts/verify_deploy.py" || rc=1
  say "— staging_check (внутри staging)"
  dc exec -T app python - < "$SD/src/scripts/staging_check.py" || rc=1
  cmd_isolation
  return $rc
}

cmd_restart() {
  local snap
  snap=$(dc exec -T app python - --snapshot < "$SD/src/scripts/verify_deploy.py" | tail -1)
  [ -n "$snap" ] || die "снимок не получен"
  ok "снимок до перезапуска получен"
  dc restart app >/dev/null 2>&1 || die "перезапуск не удался"
  wait_healthy && ok "после перезапуска healthy" || die "после перезапуска не healthy"
  dc exec -T app python - --compare "$snap" < "$SD/src/scripts/verify_deploy.py"
}

sample() {  # одна строка CSV
  local ts st pr sh code
  ts=$(date -u +%FT%TZ)
  st=$(docker stats --no-stream --format '{{.CPUPerc}},{{.MemUsage}}' "$P-app-1" 2>/dev/null | sed 's/%//; s/ \/ .*//')
  pr=$(docker stats --no-stream --format '{{.CPUPerc}},{{.MemUsage}}' cryptopilot-bot-1 2>/dev/null | sed 's/%//; s/ \/ .*//')
  sh=$(docker inspect -f '{{.State.Health.Status}}/{{.RestartCount}}/{{.State.OOMKilled}}' "$P-app-1" 2>/dev/null)
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}/%{time_total}' https://pilot.soario.ai/healthz 2>/dev/null || echo 000/0)
  echo "$ts,$st,$pr,$sh,$code,$(mem_avail_mb),$(load1),$(disk_free_mb)"
}

cmd_soak() {
  local min="${1:-10}" f n
  f="$RES/soak-$(date -u +%Y%m%d-%H%M%S).csv"
  echo "ts,stg_cpu,stg_mem,prod_cpu,prod_mem,stg_health/restarts/oom,prod_healthz/latency_s,host_mem_avail_mb,load1,disk_free_mb" > "$f"
  n=$(( min * 2 ))
  for i in $(seq 1 "$n"); do
    sample >> "$f"
    # Порог во время замера: если ресурсов стало мало — staging останавливается, production важнее.
    if [ "$(mem_avail_mb)" -lt 700 ]; then echo "[x] свободной памяти < 700 МБ — staging остановлен" | tee -a "$f"; dc stop app; break; fi
    [ "$i" -lt "$n" ] && sleep 30
  done
  say "  результаты: $f"
  awk -F, 'NR>1 && NF>=10 {n++; c+=$2; if($2>cm)cm=$2; m[n]=$3; if(index($7,"200/")!=1)bad++; split($7,a,"/"); if(a[2]>lm)lm=a[2]; if(n==1||$8<mm)mm=$8}
    END {printf "  замеров %d; staging CPU ср. %.2f%% макс %.2f%%; RAM staging %s → %s; prod /healthz не 200: %d; макс. задержка %.3f с; мин. свободной RAM хоста %d МБ\n", n, c/n, cm, m[1], m[n], bad+0, lm, mm}' "$f"
}

cmd_down() {
  dc down -v >/dev/null 2>&1 || true
  docker volume rm "${P}_data" >/dev/null 2>&1 || true
  docker images --format '{{.Repository}}:{{.Tag}}' | grep '^cpstaging-app:' | xargs -r docker rmi >/dev/null 2>&1 || true
  rm -rf "$SD/src" "$SD/seed" "$SD/staging.env" "$SD/compose.browser.yml"
  ok "staging удалён (контейнер, том, образ, копия базы, настройки); результаты замеров в $RES"
  ok "production: $(prod_health)"
}

cmd_login() {  # initData, подписанный СЛУЧАЙНЫМ тестовым токеном этого staging (к настоящему боту не подходит)
  local uid="${1:-}"
  [[ "$uid" =~ ^[0-9]{1,15}$ ]] || die "нужен числовой Telegram ID"
  dc exec -T -e CP_LOGIN_UID="$uid" app python - <<'PY'
import hashlib, hmac, json, os, time
from urllib.parse import urlencode
os.environ.get("CP_STAGING") == "1" or exit("не staging")
f = {"auth_date": str(int(time.time())), "query_id": "AAEstaging",
     "user": json.dumps({"id": int(os.environ["CP_LOGIN_UID"]), "first_name": "Staging"}, separators=(",", ":"))}
dcs = "\n".join(f"{k}={f[k]}" for k in sorted(f))
key = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
f["hash"] = hmac.new(key, dcs.encode(), hashlib.sha256).hexdigest()
print(urlencode(f))
PY
}

cmd_status() {
  dc ps 2>/dev/null || true
  docker stats --no-stream "$P-app-1" cryptopilot-bot-1 2>/dev/null || true
}

case "${1:-}" in
  up)       shift; cmd_up "$@" ;;
  check)    cmd_check ;;
  restart)  cmd_restart ;;
  soak)     shift; cmd_soak "$@" ;;
  down)     cmd_down ;;
  status)   cmd_status ;;
  login)    shift; cmd_login "$@" ;;
  *)        sed -n '2,10p' "$0"; exit 2 ;;
esac
