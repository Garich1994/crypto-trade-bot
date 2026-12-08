#!/usr/bin/env bash
# Наблюдение за production v2 (Phase 07.3) — для будущих этапов. Работающий monitor24.sh (Phase 03) не заменяет:
# свой каталог ~/cp-monitor-v2 и своя метка cron. Бесплатно; ничего не меняет в приложении — только читает
# (HTTP, git rev-parse, docker inspect/stats/logs, /proc хоста, размеры файлов).
#
#   bash monitor.sh start [ЧАСОВ] [--expect ПОЛНЫЙ_SHA]  # окно (24 ч), ожидаемая версия, cron каждые 5 минут
#   bash monitor.sh sample                              # один замер (вызывает cron); после окна — итог и снятие
#   bash monitor.sh summary                             # сводка в любой момент: «идёт» / «полное» / «неполное»
#   bash monitor.sh stop                                # снять cron досрочно (окно станет «неполным»)
#
# Отличия от v1: пропуски замеров (интервал между замерами, покрытие окна); версия production сверяется с
# ожидаемой (сайт, git HEAD, образ, контейнер); полнота журналов (курсор по меткам времени, ротация,
# пересоздание контейнера); упоминание запрещённого источника отделено от попытки обращения и от реального
# TCP-соединения контейнера; итог «полное окно» только при выполнении всех условий (monitor_analyze.py).
set -uo pipefail

MD="${CP_MONITOR_DIR:-$HOME/cp-monitor-v2}"
PROD="${CP_PROJECT_DIR:-$(head -1 "$HOME/cp-tools/project-dir" 2>/dev/null || echo /opt/cryptopilot)}"
PY="${CP_PYTHON:-python3}"
INTERVAL="${CP_MON_INTERVAL:-300}"
PROC="${CP_MON_PROC:-/proc}"
MEMINFO="${CP_MON_MEMINFO:-/proc/meminfo}"
BOT="${CP_MON_BOT:-cryptopilot-bot-1}"
CADDY="${CP_MON_CADDY:-cryptopilot-caddy-1}"
CSV="$MD/samples.csv"
ALERTS="$MD/alerts.log"
MARK="# cp-monitor-v2"
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$MD"

domain() { grep -E '^DOMAIN=' "$PROD/.env" 2>/dev/null | tail -1 | sed -E "s/^DOMAIN=//; s/[\"' ]//g"; }
now()    { date -u +%FT%TZ; }
alert()  { echo "$(now) $*" >> "$ALERTS"; }
base()   { grep "^$1=" "$MD/baseline" 2>/dev/null | head -1 | cut -d= -f2-; }
pyrun()  { "$PY" "$@" | tr -d "\015"; }   # убрать CR, если python пишет окончания строк Windows
analyzer() { if [ -f "$MD/monitor_analyze.py" ]; then echo "$MD/monitor_analyze.py"; else echo "$HERE/monitor_analyze.py"; fi; }

cron_install() {
  local min=$(( INTERVAL / 60 )); [ "$min" -ge 1 ] || min=1
  local line="*/$min * * * * bash $MD/monitor.sh sample >/dev/null 2>&1 $MARK"
  ( crontab -l 2>/dev/null | grep -v "$MARK"; echo "$line" ) | crontab -
}
cron_remove() { crontab -l 2>/dev/null | grep -v "$MARK" | crontab - ; }

db_bytes() {  # все SQLite-базы проекта, кроме копий
  find "$PROD/data" -name '*.db' -not -path '*/backups/*' -printf '%s\n' 2>/dev/null | awk '{s+=$1} END {print s+0}'
}

cmd_start() {
  local hours=24 expect="" s e
  while [ $# -gt 0 ]; do
    case "$1" in --expect) expect="${2:-}"; shift 2 ;; *) hours="$1"; shift ;; esac
  done
  [ -f "$MD/window" ] && ! [ -f "$MD/finished" ] && { echo "[x] наблюдение уже идёт: $(cat "$MD/window")"; exit 1; }
  [ -n "$expect" ] || expect=$(git -C "$PROD" rev-parse HEAD 2>/dev/null)
  [ "${#expect}" = 40 ] || { echo "[x] нужна ожидаемая версия: --expect ПОЛНЫЙ_SHA (40 символов)"; exit 1; }
  rm -f "$MD/finished" "$MD/stopped" "$MD/summary.txt" "$MD/log_cursor" "$MD/last_epoch"
  [ "$0" -ef "$MD/monitor.sh" ] || cp "$0" "$MD/monitor.sh" 2>/dev/null || true
  [ "$HERE/monitor_analyze.py" -ef "$MD/monitor_analyze.py" ] || cp "$HERE/monitor_analyze.py" "$MD/" 2>/dev/null || true
  s=$(date -u +%s); e=$(( s + hours * 3600 ))
  echo "$s $e $(date -u -d "@$s" +%FT%TZ) $(date -u -d "@$e" +%FT%TZ)" > "$MD/window"
  {
    echo "start=$(date -u -d "@$s" +%FT%TZ)"
    echo "end=$(date -u -d "@$e" +%FT%TZ)"
    echo "interval=$INTERVAL"
    echo "expect_commit=$expect"
    echo "commit=$(git -C "$PROD" rev-parse HEAD 2>/dev/null)"
    echo "image=$(docker inspect -f '{{.Image}}' "$BOT" 2>/dev/null)"
    echo "container=$(docker inspect -f '{{.Id}}' "$BOT" 2>/dev/null)"
    echo "restarts=$(docker inspect -f '{{.RestartCount}}' "$BOT" 2>/dev/null)"
    echo "log_driver=$(docker inspect -f '{{.HostConfig.LogConfig.Type}} {{json .HostConfig.LogConfig.Config}}' "$BOT" 2>/dev/null)"
    echo "db_bytes=$(db_bytes)"
  } > "$MD/baseline"
  [ "$(base commit)" = "$expect" ] || alert "на старте git HEAD $(base commit | cut -c1-9) ≠ ожидаемой ${expect:0:9}"
  [ -f "$CSV" ] && mv "$CSV" "$CSV.prev-$(date -u +%Y%m%d%H%M%S)"
  echo "ts,epoch,gap_s,healthz,healthz_s,config,version,version_ok,git_head_ok,image_ok,container_ok,display,reference,scan,bot_state,bot_health,restarts,oom,caddy_health,bot_cpu,bot_mem,host_mem_avail_mb,load1,disk_free_mb,db_bytes,req,http5xx,http4xx,http429,errors,warnings,log_lines,log_complete,policy_mention,policy_attempt,conns,conn_forbidden,conn_ambiguous" > "$CSV"
  cron_install
  cmd_sample
  echo "[ok] наблюдение v2: $(cut -d' ' -f3 "$MD/window") → $(cut -d' ' -f4 "$MD/window") (UTC), каждые $(( INTERVAL / 60 )) мин, ожидается ${expect:0:9}"
}

cmd_sample() {
  [ -f "$MD/window" ] || exit 0
  local s e t prev gap d h hs c cs ver disp ref sc st health rc oom ch cpu mem head img cid
  read -r s e _ _ < "$MD/window"; t=$(date -u +%s)
  if [ "$t" -ge "$e" ]; then
    if ! [ -f "$MD/finished" ]; then
      now > "$MD/finished"; cmd_summary > "$MD/summary.txt" 2>&1; cron_remove
    fi
    exit 0
  fi
  # 1. Пропуск замеров: интервал с прошлого замера (cron не сработал, сервер был недоступен и т.п.)
  prev=$(cat "$MD/last_epoch" 2>/dev/null || echo "$s"); gap=$(( t - prev )); echo "$t" > "$MD/last_epoch"
  [ "$gap" -le $(( INTERVAL * 3 / 2 )) ] || alert "пропуск замеров: $(( gap / 60 )) мин без замера"
  d=$(domain)
  read -r h hs < <(curl -s -o /dev/null -m 15 -w '%{http_code} %{time_total}' "https://$d/healthz" 2>/dev/null || echo "000 0")
  local cfgf; cfgf=$(mktemp)
  read -r c cs < <(curl -s -o "$cfgf" -m 15 -w '%{http_code} %{time_total}' "https://$d/api/config" 2>/dev/null || echo "000 0")
  read -r ver disp ref < <(pyrun - "$cfgf" <<'PY' 2>/dev/null || echo "? ? ?"
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8")); m = d.get("market_data") or {}
    print(str(d.get("version") or "?").replace(" ", "_")[:60], str(m.get("display")).lower(), str(m.get("reference")).lower())
except Exception:
    print("? ? ?")
PY
)
  rm -f "$cfgf"
  sc=$(curl -s -o /dev/null -m 20 -w '%{http_code}' "https://$d/api/scan" 2>/dev/null || echo 000)
  read -r st health rc oom < <(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.OOMKilled}}' "$BOT" 2>/dev/null || echo "missing none -1 ?")
  ch=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CADDY" 2>/dev/null || echo missing)
  read -r cpu mem < <(docker stats --no-stream --format '{{.CPUPerc}} {{.MemUsage}}' "$BOT" 2>/dev/null | awk '{gsub("%","",$1); print $1, $2}' || echo "? ?")
  # 2. Версия: сайт, git HEAD, образ и контейнер должны совпадать с ожидаемыми
  local exp vok hok iok cok; exp=$(base expect_commit)
  head=$(git -C "$PROD" rev-parse HEAD 2>/dev/null); img=$(docker inspect -f '{{.Image}}' "$BOT" 2>/dev/null)
  cid=$(docker inspect -f '{{.Id}}' "$BOT" 2>/dev/null)
  case "$ver" in "${exp:0:7}"*) vok=1 ;; *) vok=0 ;; esac
  [ "$head" = "$exp" ] && hok=1 || hok=0
  [ "$img" = "$(base image)" ] && iok=1 || iok=0
  [ "$cid" = "$(base container)" ] && cok=1 || cok=0
  # 3. Журналы: курсор по меткам времени, без двойного счёта; проверка, что ничего не пропало
  local lf cur first lc lines men att complete=1; lf=$(mktemp)
  cur=$(cat "$MD/log_cursor" 2>/dev/null)
  if [ -n "$cur" ]; then docker logs --timestamps --since "$cur" "$BOT" > "$lf" 2>&1 || complete=0
  else docker logs --timestamps --since "$(date -u -d "@$s" +%FT%TZ)" "$BOT" > "$lf" 2>&1 || complete=0; fi
  first=$(docker logs --timestamps "$BOT" 2>/dev/null | head -1 | cut -d' ' -f1)
  if [ -n "$cur" ] && [ -n "$first" ] && [[ "$first" > "$cur" ]]; then complete=0; alert "журнал неполный: самые ранние строки ($first) позже прошлого курсора ($cur) — ротация"; fi
  [ "$cok" = 1 ] || { complete=0; alert "контейнер бота пересоздан: строки журнала старого контейнера не учтены"; }
  read -r lines men att < <(pyrun "$(analyzer)" logs --logs "$lf" --cursor "$MD/log_cursor" 2>>"$MD/policy_examples.log" || echo "? ? ?")
  local req x5 x4 x429 er wn
  req=$(grep -c 'aiohttp.access' "$lf"); x5=$(grep 'aiohttp.access' "$lf" | grep -cE '" 5[0-9]{2} ')
  x4=$(grep 'aiohttp.access' "$lf" | grep -cE '" 4[0-9]{2} '); x429=$(grep 'aiohttp.access' "$lf" | grep -cE '" 429 ')
  er=$(grep -cE ' (ERROR|CRITICAL) |Traceback' "$lf"); wn=$(grep -cE ' WARNING ' "$lf")
  rm -f "$lf"
  # 4. Реальные соединения контейнера (сетевое пространство процесса бота) с IP запрещённых хостов
  local pid conns cf ca; pid=$(docker inspect -f '{{.State.Pid}}' "$BOT" 2>/dev/null)
  read -r conns cf ca < <(pyrun "$(analyzer)" conns --tcp "$PROC/$pid/net/tcp" --tcp "$PROC/$pid/net/tcp6" 2>>"$MD/policy_examples.log" || echo "? ? ?")
  local ma df; ma=$(awk '/^MemAvailable:/ {print int($2/1024)}' "$MEMINFO"); df=$(df -Pm / | awk 'NR==2 {print $4}')
  echo "$(now),$t,$gap,$h,$hs,$c,$ver,$vok,$hok,$iok,$cok,$disp,$ref,$sc,$st,$health,$rc,$oom,$ch,$cpu,$mem,$ma,$(cut -d' ' -f1 /proc/loadavg),$df,$(db_bytes),$req,$x5,$x4,$x429,$er,$wn,$lines,$complete,$men,$att,$conns,$cf,$ca" >> "$CSV"
  [ "$h" = 200 ] || alert "healthz=$h"
  [ "$c" = 200 ] || alert "api/config=$c"
  [ "$vok$hok$iok" = 111 ] || alert "версия не совпадает с ожидаемой ${exp:0:9}: сайт=$ver git=${head:0:9} образ_совпадает=$iok"
  [ "$sc" = 451 ] || alert "api/scan=$sc (ожидалось 451 policy_disabled)"
  [ "$disp" = false ] && [ "$ref" = false ] || alert "Source Policy на сайте: display=$disp reference=$ref"
  [ "$health" = healthy ] || alert "контейнер бота: $st/$health"
  [ "$ch" = healthy ] || alert "caddy: $ch"
  [ "$rc" = "$(base restarts)" ] || alert "перезапусков бота: $rc (на старте $(base restarts))"
  [ "$oom" = false ] || alert "OOMKilled=$oom"
  [ "$x5" = 0 ] || alert "HTTP 5xx: $x5"
  [ "$er" = 0 ] || alert "ошибок в логах: $er"
  [ "$att" = 0 ] || alert "ПОПЫТКИ обращения к запрещённым хостам в журнале: $att (см. policy_examples.log)"
  case "$cf" in 0) ;; [0-9]*) alert "СОЕДИНЕНИЯ контейнера с IP запрещённых хостов: $cf" ;; *) alert "таблица соединений контейнера не прочитана — соединения не проверены" ;; esac
  [ "$ma" -ge 500 ] 2>/dev/null || alert "свободной RAM ${ma} МБ"
  [ "$df" -ge 2048 ] 2>/dev/null || alert "свободного диска ${df} МБ"
}

cmd_summary() {
  [ -f "$MD/window" ] || { echo "наблюдение не запускалось"; exit 1; }
  local s e w
  read -r s e _ _ < "$MD/window"
  echo "Окно наблюдения (UTC): $(date -u -d "@$s" +%FT%TZ) → $(date -u -d "@$e" +%FT%TZ); ожидаемая версия $(base expect_commit | cut -c1-9)"
  w=$("$PY" "$(analyzer)" window --csv "$CSV" --window "$MD/window" --interval "$INTERVAL" --stopped "$MD/stopped")
  "$PY" - "$CSV" "$w" <<'PY'
import csv, json, statistics as st, sys
rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8"))); w = json.loads(sys.argv[2])
label = {"complete": "ПОЛНОЕ ОКНО — наблюдение завершено", "running": "ИДЁТ — итог не окончательный",
         "incomplete": "НЕПОЛНОЕ ОКНО — итог нельзя считать 24-часовой проверкой"}[w["status"]]
print(f"Статус: {label}")
for r in w["reasons"]:
    print(f"  причина: {r}")
print(f"Замеров: {w['samples']} из ожидаемых {w['expected']} (покрытие {w['coverage_pct']}%); "
      f"самый длинный пропуск {w['max_gap_min']} мин; пропусков > 1.5 интервала: {len(w['gaps'])}")
if not rows:
    sys.exit()
n = len(rows)
tot = lambda k: sum(int(r[k]) for r in rows if str(r.get(k, "")).lstrip("-").isdigit())
cnt = lambda k, v: sum(r.get(k) == v for r in rows)
lat = sorted(float(r["healthz_s"]) for r in rows if r["healthz"] == "200")
print(f"/healthz 200: {cnt('healthz', '200')}/{n}" + (f"; задержка медиана {lat[len(lat) // 2]:.3f} с, макс {lat[-1]:.3f} с" if lat else ""))
print(f"Версия совпадает (сайт/git/образ): {cnt('version_ok', '1')}/{cnt('git_head_ok', '1')}/{cnt('image_ok', '1')} из {n}; "
      f"версии на сайте: {sorted({r['version'] for r in rows})}")
print(f"Журналы полные: {cnt('log_complete', '1')}/{n}; строк журнала: {tot('log_lines')}; HTTP-запросов {tot('req')}, "
      f"5xx {tot('http5xx')}, 4xx {tot('http4xx')} (429: {tot('http429')}); ошибок {tot('errors')}, предупреждений {tot('warnings')}")
print(f"Запрещённые источники: упоминаний {tot('policy_mention')} (не нарушение), попыток обращения {tot('policy_attempt')}, "
      f"соединений контейнера {tot('conn_forbidden')} (неоднозначных IP общего CDN: {tot('conn_ambiguous')})")
print(f"Source Policy на сайте выключена: {sum(r['display'] == 'false' and r['reference'] == 'false' for r in rows)}/{n}; "
      f"/api/scan 451: {cnt('scan', '451')}/{n}")
print(f"Бот healthy: {cnt('bot_health', 'healthy')}/{n}; перезапуски {rows[0]['restarts']} → {rows[-1]['restarts']}; "
      f"OOM: {sorted({r['oom'] for r in rows})}")
cpu = [float(r["bot_cpu"]) for r in rows if r["bot_cpu"].replace(".", "", 1).isdigit()]
if cpu:
    print(f"CPU бота: средн. {st.mean(cpu):.2f}%, макс {max(cpu):.2f}%")
ma = [int(r["host_mem_avail_mb"]) for r in rows if r["host_mem_avail_mb"].isdigit()]
if ma:
    print(f"Свободная RAM хоста: мин {min(ma)} МБ")
PY
  echo "Отклонений в alerts.log: $(cat "$ALERTS" 2>/dev/null | wc -l)"
  [ -s "$ALERTS" ] && tail -5 "$ALERTS"
  return 0
}

cmd_stop() { cron_remove; now > "$MD/stopped"; echo "[ok] задание cron снято досрочно; окно будет помечено как неполное"; }

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  sample)  cmd_sample ;;
  summary) cmd_summary ;;
  stop)    cmd_stop ;;
  *)       sed -n '2,16p' "$0"; exit 2 ;;
esac
