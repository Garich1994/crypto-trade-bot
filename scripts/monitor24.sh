#!/usr/bin/env bash
# 24-часовое наблюдение за production после деплоя (Phase 07.2). Бесплатно: cron пользователя deploy,
# файлы в ~/cp-monitor. Ничего не меняет в приложении: только читает (HTTP, docker inspect/stats/logs, размеры).
#
#   bash monitor24.sh start [ЧАСОВ]   # окно наблюдения (по умолчанию 24 ч), задание cron каждые 5 минут, первый замер
#   bash monitor24.sh sample          # один замер (вызывает cron); после окончания окна — итог и снятие задания
#   bash monitor24.sh summary         # сводка по замерам (можно в любой момент; до конца окна — «идёт»)
#   bash monitor24.sh stop            # снять задание cron досрочно (замеры остаются)
#
# Что пишется: samples.csv (замер каждые 5 минут), alerts.log (отклонения), window (точные начало/конец),
# baseline (версия, перезапуски, размеры на старте), summary.txt (итог после окончания окна).
set -uo pipefail

MD="${CP_MONITOR_DIR:-$HOME/cp-monitor}"
PROD="${CP_PROJECT_DIR:-$(head -1 "$HOME/cp-tools/project-dir" 2>/dev/null || echo /opt/cryptopilot)}"
BOT=cryptopilot-bot-1
CADDY=cryptopilot-caddy-1
CSV="$MD/samples.csv"
ALERTS="$MD/alerts.log"
MARK="# cp-monitor24"
mkdir -p "$MD"

domain() { grep -E '^DOMAIN=' "$PROD/.env" 2>/dev/null | tail -1 | sed -E "s/^DOMAIN=//; s/[\"' ]//g"; }
now()    { date -u +%FT%TZ; }
alert()  { echo "$(now) $*" >> "$ALERTS"; }

cron_install() {
  local line="*/5 * * * * bash $MD/monitor24.sh sample >/dev/null 2>&1 $MARK"
  ( crontab -l 2>/dev/null | grep -v "$MARK"; echo "$line" ) | crontab -
}
cron_remove() { crontab -l 2>/dev/null | grep -v "$MARK" | crontab - ; }

db_bytes() {  # все SQLite-базы проекта, кроме копий
  find "$PROD/data" -name '*.db' -not -path '*/backups/*' -printf '%s\n' 2>/dev/null | awk '{s+=$1} END {print s+0}'
}

cmd_start() {
  local hours="${1:-24}" s e
  [ -f "$MD/window" ] && ! [ -f "$MD/finished" ] && { echo "[x] наблюдение уже идёт: $(cat "$MD/window")"; exit 1; }
  rm -f "$MD/finished" "$MD/summary.txt" "$MD/last_ts"
  cp "$0" "$MD/monitor24.sh" 2>/dev/null || true
  s=$(date -u +%s); e=$(( s + hours * 3600 ))
  echo "$s $e $(date -u -d "@$s" +%FT%TZ) $(date -u -d "@$e" +%FT%TZ)" > "$MD/window"
  {
    echo "start=$(date -u -d "@$s" +%FT%TZ)"
    echo "end=$(date -u -d "@$e" +%FT%TZ)"
    echo "commit=$(git -C "$PROD" rev-parse HEAD)"
    echo "last_good=$(cat "$PROD/data/backups/last-good-commit" 2>/dev/null)"
    echo "image=$(docker inspect -f '{{.Image}}' "$BOT" | cut -c1-19)"
    echo "restarts=$(docker inspect -f '{{.RestartCount}}' "$BOT")"
    echo "started_at=$(docker inspect -f '{{.State.StartedAt}}' "$BOT")"
    echo "db_bytes=$(db_bytes)"
    echo "data_kb=$(du -sk "$PROD/data" | cut -f1)"
  } > "$MD/baseline"
  [ -f "$CSV" ] && mv "$CSV" "$CSV.prev-$(date -u +%Y%m%d%H%M%S)"
  echo "ts,healthz,healthz_s,config,config_s,version,display,reference,scan,bot_state,bot_health,restarts,oom,caddy_health,bot_cpu,bot_mem,caddy_mem,host_mem_avail_mb,load1,disk_free_mb,db_bytes,data_kb,req,http5xx,http4xx,http429,errors,warnings,source_err,policy_violation" > "$CSV"
  cron_install
  cmd_sample
  echo "[ok] наблюдение: $(cut -d' ' -f3 "$MD/window") → $(cut -d' ' -f4 "$MD/window") (UTC), замер каждые 5 минут"
}

cmd_sample() {
  [ -f "$MD/window" ] || exit 0
  local s e t d h hs c cs ver disp ref sc st health rc oom ch cpu mem cmem logs since base_rc
  read -r s e _ _ < "$MD/window"; t=$(date -u +%s)
  if [ "$t" -ge "$e" ]; then
    if ! [ -f "$MD/finished" ]; then
      now > "$MD/finished"; cmd_summary > "$MD/summary.txt" 2>&1; cron_remove
    fi
    exit 0
  fi
  d=$(domain)
  read -r h hs < <(curl -s -o /dev/null -m 15 -w '%{http_code} %{time_total}' "https://$d/healthz" 2>/dev/null || echo "000 0")
  local cfgf; cfgf=$(mktemp)
  read -r c cs < <(curl -s -o "$cfgf" -m 15 -w '%{http_code} %{time_total}' "https://$d/api/config" 2>/dev/null || echo "000 0")
  read -r ver disp ref < <(python3 - "$cfgf" <<'PY' 2>/dev/null || echo "? ? ?"
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8")); m = d.get("market_data") or {}
    print(str(d.get("version") or "?").replace(" ", "_")[:40],str(m.get("display")).lower(), str(m.get("reference")).lower())
except Exception:
    print("? ? ?")
PY
)
  rm -f "$cfgf"
  sc=$(curl -s -o /dev/null -m 20 -w '%{http_code}' "https://$d/api/scan" 2>/dev/null || echo 000)
  read -r st health rc oom < <(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.OOMKilled}}' "$BOT" 2>/dev/null || echo "missing none -1 ?")
  ch=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CADDY" 2>/dev/null || echo missing)
  read -r cpu mem < <(docker stats --no-stream --format '{{.CPUPerc}} {{.MemUsage}}' "$BOT" 2>/dev/null | awk '{gsub("%","",$1); print $1, $2}' || echo "? ?")
  cmem=$(docker stats --no-stream --format '{{.MemUsage}}' "$CADDY" 2>/dev/null | awk '{print $1}')
  since=$(cat "$MD/last_ts" 2>/dev/null || echo 5m); now > "$MD/last_ts"
  logs=$(docker logs --since "$since" "$BOT" 2>&1)
  local req x5 x4 x429 er wn se pv
  req=$(grep -c 'aiohttp.access' <<<"$logs")
  x5=$(grep 'aiohttp.access' <<<"$logs" | grep -cE '" 5[0-9]{2} ')
  x4=$(grep 'aiohttp.access' <<<"$logs" | grep -cE '" 4[0-9]{2} ')
  x429=$(grep 'aiohttp.access' <<<"$logs" | grep -cE '" 429 ')
  er=$(grep -cE ' (ERROR|CRITICAL) |Traceback' <<<"$logs")
  wn=$(grep -cE ' WARNING ' <<<"$logs")
  se=$(grep -E ' (WARNING|ERROR) ' <<<"$logs" | grep -ciE 'market_data|transport|data_agent|binance|источник')
  # Нарушение Source Policy: в логах упоминается хост, который политика не разрешает (запросов туда быть не должно).
  pv=$(grep -ciE 'api\.binance\.com|fapi\.binance\.com|api\.bybit\.com|okx\.com|api\.kraken\.com|exchange\.coinbase\.com' <<<"$logs")
  echo "$(now),$h,$hs,$c,$cs,$ver,$disp,$ref,$sc,$st,$health,$rc,$oom,$ch,$cpu,$mem,$cmem,$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo),$(cut -d' ' -f1 /proc/loadavg),$(df -Pm / | awk 'NR==2 {print $4}'),$(db_bytes),$(du -sk "$PROD/data" | cut -f1),$req,$x5,$x4,$x429,$er,$wn,$se,$pv" >> "$CSV"
  base_rc=$(grep '^restarts=' "$MD/baseline" | cut -d= -f2)
  [ "$h" = 200 ] || alert "healthz=$h"
  [ "$c" = 200 ] || alert "api/config=$c"
  [ "$sc" = 451 ] || alert "api/scan=$sc (ожидалось 451 policy_disabled)"
  [ "$disp" = false ] && [ "$ref" = false ] || alert "Source Policy на сайте: display=$disp reference=$ref"
  [ "$health" = healthy ] || alert "контейнер бота: $st/$health"
  [ "$ch" = healthy ] || alert "caddy: $ch"
  [ "$rc" = "$base_rc" ] || alert "перезапусков бота: $rc (на старте $base_rc)"
  [ "$oom" = false ] || alert "OOMKilled=$oom"
  [ "$x5" = 0 ] || alert "HTTP 5xx: $x5"
  [ "$er" = 0 ] || alert "ошибок в логах: $er"
  [ "$pv" = 0 ] || alert "упоминаний запрещённых хостов: $pv"
  local ma df; ma=$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo); df=$(df -Pm / | awk 'NR==2 {print $4}')
  [ "$ma" -ge 500 ] || alert "свободной RAM ${ma} МБ"
  [ "$df" -ge 2048 ] || alert "свободного диска ${df} МБ"
}

cmd_summary() {
  [ -f "$MD/window" ] || { echo "наблюдение не запускалось"; exit 1; }
  local s e
  read -r s e _ _ < "$MD/window"
  echo "Окно наблюдения (UTC): $(date -u -d "@$s" +%FT%TZ) → $(date -u -d "@$e" +%FT%TZ)"
  if [ -f "$MD/finished" ]; then echo "Статус: ЗАВЕРШЕНО $(cat "$MD/finished")"
  else echo "Статус: ИДЁТ (прошло $(( ($(date -u +%s) - s) / 60 )) мин из $(( (e - s) / 60 ))) — итог не окончательный"; fi
  echo "Базовая линия: $(tr '\n' ' ' < "$MD/baseline")"
  python3 - "$CSV" "$s" "$e" <<'PY'
import csv, statistics as st, sys
rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8")))
s, e = int(sys.argv[2]), int(sys.argv[3])
if not rows:
    print("замеров нет"); sys.exit()
def mib(v):
    v = (v or "").strip()
    for u, k in (("GiB", 1024), ("MiB", 1), ("KiB", 1 / 1024), ("kB", 1 / 1024), ("MB", 1), ("GB", 1024), ("B", 1 / 1048576)):
        if v.endswith(u):
            try: return float(v[: -len(u)]) * k
            except ValueError: return None
    return None
def f(v):
    try: return float(v)
    except (TypeError, ValueError): return None
n = len(rows)
expected = (min(e, max(int(__import__("time").time()), s)) - s) // 300 + 1
up = sum(r["healthz"] == "200" for r in rows)
lat = sorted(x for x in (f(r["healthz_s"]) for r in rows if r["healthz"] == "200") if x is not None)
q = lambda p: lat[min(len(lat) - 1, int(p * len(lat)))] if lat else None
cpu = [x for x in (f(r["bot_cpu"]) for r in rows) if x is not None]
mem = [x for x in (mib(r["bot_mem"]) for r in rows) if x is not None]
print(f"Замеров: {n} (ожидалось ~{expected}); доступность /healthz: {up}/{n} = {100 * up / n:.2f}%")
if lat:
    print(f"Задержка /healthz, с: медиана {q(0.5):.3f}, p95 {q(0.95):.3f}, макс {lat[-1]:.3f}")
print(f"/api/config 200: {sum(r['config'] == '200' for r in rows)}/{n}; /api/scan 451: {sum(r['scan'] == '451' for r in rows)}/{n}; "
      f"display/reference выключены: {sum(r['display'] == 'false' and r['reference'] == 'false' for r in rows)}/{n}")
print(f"Версии: {sorted({r['version'] for r in rows})}")
print(f"Бот healthy: {sum(r['bot_health'] == 'healthy' for r in rows)}/{n}; caddy healthy: {sum(r['caddy_health'] == 'healthy' for r in rows)}/{n}; "
      f"перезапуски: {rows[0]['restarts']} → {rows[-1]['restarts']}; OOM: {sorted({r['oom'] for r in rows})}")
if cpu:
    print(f"CPU бота: средн. {st.mean(cpu):.2f}%, макс {max(cpu):.2f}%")
if mem:
    print(f"RAM бота, МиБ: старт {mem[0]:.1f}, конец {mem[-1]:.1f}, макс {max(mem):.1f}, изменение {mem[-1] - mem[0]:+.1f}")
ma = [int(r["host_mem_avail_mb"]) for r in rows if r["host_mem_avail_mb"].isdigit()]
dk = [int(r["disk_free_mb"]) for r in rows if r["disk_free_mb"].isdigit()]
if ma: print(f"Свободная RAM хоста, МБ: мин {min(ma)}, конец {ma[-1]}")
if dk: print(f"Свободный диск, МБ: старт {dk[0]}, конец {dk[-1]}, мин {min(dk)}")
db = [int(r["db_bytes"]) for r in rows if r["db_bytes"].isdigit()]
dd = [int(r["data_kb"]) for r in rows if r["data_kb"].isdigit()]
if db: print(f"Базы данных, байт: {db[0]} → {db[-1]} ({db[-1] - db[0]:+d}); папка data, КБ: {dd[0]} → {dd[-1]}")
tot = lambda k: sum(int(r[k]) for r in rows if r[k].lstrip("-").isdigit())
print(f"HTTP-запросов: {tot('req')}; 5xx: {tot('http5xx')}; 4xx: {tot('http4xx')} (из них 429: {tot('http429')}); "
      f"ошибок в логах: {tot('errors')}; предупреждений: {tot('warnings')}; ошибок источников: {tot('source_err')}; "
      f"нарушений Source Policy (запрещённые хосты): {tot('policy_violation')}")
PY
  echo "Отклонений в alerts.log: $(cat "$ALERTS" 2>/dev/null | wc -l)"
  [ -s "$ALERTS" ] && tail -5 "$ALERTS"
  return 0
}

cmd_stop() { cron_remove; echo "[ok] задание cron снято; замеры в $MD"; }

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  sample)  cmd_sample ;;
  summary) cmd_summary ;;
  stop)    cmd_stop ;;
  *)       sed -n '2,12p' "$0"; exit 2 ;;
esac
