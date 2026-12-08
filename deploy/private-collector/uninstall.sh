#!/usr/bin/env bash
# Остановка сборщика 24/7: убрать строки crontab (# cp-private-collector) и образы. ДАННЫЕ НЕ УДАЛЯЮТСЯ
# (~/cp-private/data остаётся: это журнал проспективной проверки владельца).
set -euo pipefail
TMP=$(mktemp)
crontab -l 2>/dev/null | grep -v '# cp-private-collector' > "$TMP" || true
crontab "$TMP"; rm -f "$TMP"
docker images --format '{{.Repository}}:{{.Tag}}' | grep '^cryptopilot-private-collector:' | xargs -r docker rmi >/dev/null || true
echo "Сборщик остановлен; данные сохранены в $HOME/cp-private/data"
