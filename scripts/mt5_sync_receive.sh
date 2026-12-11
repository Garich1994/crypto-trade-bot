#!/bin/bash
# Приёмник сводки торгового отдела MT5 на сервере. Это ПРИНУДИТЕЛЬНАЯ команда отдельного ключа выгрузки:
#   restrict,command="/home/deploy/cp-tools/mt5_sync_receive.sh" ssh-ed25519 AAAA… cp-mt5-sync
# Ключ ничего другого не умеет: ни оболочки, ни переадресации портов, ни scp. Единственная операция — put-summary:
# JSON со stdin (≤ 2 МБ) проверяется (контракт cp-mt5-research/1, нет цен, SL/TP и номера счёта) и атомарно
# кладётся в целевой файл. Цель — первая строка ~/cp-tools/mt5_sync_target; по умолчанию — приёмная папка вне
# production (~/cp-private/mt5-inbox), после выпуска платформы — data/mt5/research_summary.json проекта.
set -euo pipefail
umask 022
LOG="$HOME/cp-tools/mt5_sync.log"
log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; tail -n 500 "$LOG" > "$LOG.tmp" 2>/dev/null && mv -f "$LOG.tmp" "$LOG"; }
case "${SSH_ORIGINAL_COMMAND:-}" in
  put-summary) ;;
  *) log "отказ: команда «${SSH_ORIGINAL_COMMAND:0:40}»"; echo "denied"; exit 2 ;;
esac
TARGET="$(head -1 "$HOME/cp-tools/mt5_sync_target" 2>/dev/null || true)"
TARGET="${TARGET:-$HOME/cp-private/mt5-inbox/research_summary.json}"
DIR="$(dirname "$TARGET")"
mkdir -p "$DIR"
TMP="$(mktemp "$DIR/.summary.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
head -c 2000001 > "$TMP"
SIZE=$(stat -c %s "$TMP")
if [ "$SIZE" -gt 2000000 ] || [ "$SIZE" -lt 2 ]; then log "отказ: размер $SIZE"; echo "bad size"; exit 3; fi
if ! WHY=$(python3 - "$TMP" <<'PY' 2>&1
import json, sys
FORBIDDEN = {"login", "password", "bid", "ask", "price", "entry_px", "exit_px", "stop", "target", "open", "high",
             "low", "close", "buy_and_hold_by_symbol", "sl", "tp", "allowed_login"}
d = json.load(open(sys.argv[1], encoding="utf-8"))
if not isinstance(d, dict) or d.get("contract") != "cp-mt5-research/1":
    sys.exit("контракт не cp-mt5-research/1")
def walk(x, path="$"):
    if isinstance(x, dict):
        for k, v in x.items():
            if k in FORBIDDEN:
                sys.exit(f"запрещённое поле {path}.{k}")
            walk(v, f"{path}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            walk(v, f"{path}[{i}]")
walk(d)
PY
); then log "отказ: $WHY"; echo "invalid: $WHY"; exit 4; fi
chmod 644 "$TMP"
mv -f "$TMP" "$TARGET"
trap - EXIT
log "принято $SIZE байт → $TARGET"
echo ok
