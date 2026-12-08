#!/usr/bin/env bash
# Установка сборщика 24/7 личного режима (Gemini) на VPS — ПОДГОТОВЛЕНО, НЕ ЗАПУСКАЛОСЬ.
#
#   bash install.sh --commit FULLSHA --owner OWNER_ID --i-have-owner-approval
#
# Что делает (только в домашней папке пользователя deploy; /opt/cryptopilot и работающие контейнеры не трогает):
#   1. отказывается работать до 2026-12-08T23:33:57Z (окно наблюдения production) и без флага согласия владельца;
#   2. проверяет свободное место (≥ 3 ГБ) и что коммит существует в origin;
#   3. берёт ОТДЕЛЬНУЮ копию кода нужного коммита в ~/cp-private/src (git worktree не нужен — git archive);
#   4. собирает ОТДЕЛЬНЫЙ образ cryptopilot-private-collector:<sha12> (не тот, на котором работает бот);
#   5. ставит две строки в crontab пользователя deploy (помечены # cp-private-collector):
#        каждые 5 минут — один проход сборщика (flock + замок в самом сборщике = один экземпляр);
#        каждые 5 минут — сторож (оповещение владельцу при остановке сбора, если включено в ~/cp-private/env);
#      cron сам продолжает работу после перезагрузки сервера (отдельный @reboot не нужен);
#   6. хранилище владельца — ~/cp-private/data (отдельно от баз приложения), резервные копии — там же /backups.
# Удаление: bash uninstall.sh (crontab-строки и образ; данные не удаляются).
set -euo pipefail

COMMIT="" OWNER="" APPROVED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --commit) COMMIT="$2"; shift 2 ;;
    --owner) OWNER="$2"; shift 2 ;;
    --i-have-owner-approval) APPROVED=1; shift ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
done

NOT_BEFORE="2026-12-08T23:33:57Z"
if [ "$(date -u +%s)" -lt "$(date -u -d "$NOT_BEFORE" +%s)" ]; then
  echo "Отказ: до $NOT_BEFORE идёт наблюдение production — новые сборщики не устанавливаются." >&2; exit 3
fi
if [ "$APPROVED" != 1 ]; then echo "Отказ: нужен флаг --i-have-owner-approval (отдельное разрешение владельца)." >&2; exit 3; fi
case "$COMMIT" in (*[!0-9a-f]*|"") echo "Нужен полный SHA коммита (--commit)" >&2; exit 2 ;; esac
[ ${#COMMIT} -eq 40 ] || { echo "Нужен полный 40-символьный SHA" >&2; exit 2; }
case "$OWNER" in (*[!0-9]*|"") echo "Нужен числовой --owner" >&2; exit 2 ;; esac

BASE="$HOME/cp-private"
FREE_MB=$(df -Pm "$HOME" | awk 'NR==2{print $4}')
[ "$FREE_MB" -ge 3072 ] || { echo "Мало места: ${FREE_MB} МБ < 3072 МБ" >&2; exit 4; }

mkdir -p "$BASE/src" "$BASE/data" "$BASE/logs"
chmod 700 "$BASE"
REPO=/opt/cryptopilot
git -C "$REPO" fetch --quiet origin
git -C "$REPO" cat-file -e "$COMMIT^{commit}"
rm -rf "$BASE/src.new"; mkdir -p "$BASE/src.new"
git -C "$REPO" archive "$COMMIT" | tar -x -C "$BASE/src.new"
rm -rf "$BASE/src"; mv "$BASE/src.new" "$BASE/src"
IMG="cryptopilot-private-collector:${COMMIT:0:12}"
docker build --quiet -t "$IMG" "$BASE/src" >/dev/null

if [ ! -f "$BASE/env" ]; then
  umask 077
  cat > "$BASE/env" <<ENV
OWNER_TELEGRAM_IDS=$OWNER
PRIVATE_FORWARD_DB_PATH=/private/data/forward_journal.db
PRIVATE_COLLECTOR_MAX_MB=512
PRIVATE_COLLECTOR_MIN_FREE_MB=1024
PRIVATE_COLLECTOR_STALE_MIN=20
# Оповещения владельцу о простое: 1 — включить (нужен TELEGRAM_BOT_TOKEN ниже, тот же бот проекта)
PRIVATE_COLLECTOR_ALERTS=0
TELEGRAM_BOT_TOKEN=
ENV
fi

RUN="docker run --rm --network host --user $(id -u):$(id -g) --memory 256m --cpus 0.5 --env-file $BASE/env -v $BASE:/private $IMG python scripts/private_collector.py --owner $OWNER"
TMP=$(mktemp)
crontab -l 2>/dev/null | grep -v '# cp-private-collector' > "$TMP" || true
echo "*/5 * * * * flock -n $BASE/cron.lock $RUN --once >> $BASE/logs/collector.log 2>&1 # cp-private-collector" >> "$TMP"
echo "2-59/5 * * * * $RUN --check >> $BASE/logs/watchdog.log 2>&1 # cp-private-collector" >> "$TMP"
echo "17 3 * * * find $BASE/logs -name '*.log' -size +20M -exec truncate -s 5M {} \\; # cp-private-collector" >> "$TMP"
crontab "$TMP"; rm -f "$TMP"
echo "Установлено: образ $IMG, данные $BASE/data, расписание — crontab (# cp-private-collector)."
echo "Проверка: docker run --rm --env-file $BASE/env -v $BASE:/private $IMG python scripts/private_collector.py --owner $OWNER --status"
