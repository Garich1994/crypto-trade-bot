#!/usr/bin/env bash
# Первичное получение инструментов деплоя на сервере, где старая версия (до Phase 02)
# ещё не содержит scripts/deploy.sh.
#
# Что делает: git fetch и копирует 5 файлов из origin/main в отдельную папку
# ~/cp-tools (вне проекта). НЕ делает checkout/pull, НЕ трогает работающие контейнеры,
# .env и данные. Ничего не запускает и не пересобирает.
#
# Запуск (из папки проекта на сервере):
#   git fetch origin main
#   git show origin/main:scripts/bootstrap.sh > /tmp/cp-bootstrap.sh
#   bash /tmp/cp-bootstrap.sh
set -euo pipefail

REF="${CP_REF:-origin/main}"
TOOLS="${CP_TOOLS_DIR:-$HOME/cp-tools}"
PROJECT="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "[x] Запустите из папки проекта (cd ...)"; exit 2; }
cd "$PROJECT"

git fetch origin main >/dev/null 2>&1 || { echo "[x] git fetch не удался (нет связи с GitHub?)"; exit 1; }
COMMIT="$(git rev-parse --short "$REF")"
mkdir -p "$TOOLS"

fetch_file() {  # fetch_file путь_в_репозитории имя_в_tools
  git show "$REF:$1" > "$TOOLS/$2.tmp" || { echo "[x] в $REF нет файла $1 (опубликован ли Phase 02.1?)"; rm -f "$TOOLS/$2.tmp"; exit 1; }
  mv -f "$TOOLS/$2.tmp" "$TOOLS/$2"
}
fetch_file scripts/deploy.sh deploy.sh
fetch_file scripts/verify_deploy.py verify_deploy.py
fetch_file scripts/Caddyfile.maintenance Caddyfile.maintenance
fetch_file scripts/Caddyfile.guard Caddyfile.guard
fetch_file core/backup.py backup.py
chmod +x "$TOOLS/deploy.sh"
echo "$REF @ $COMMIT" > "$TOOLS/SOURCE"

echo "[ok] Инструменты из $REF ($COMMIT) сохранены в $TOOLS:"
( cd "$TOOLS" && sha256sum deploy.sh verify_deploy.py Caddyfile.maintenance Caddyfile.guard backup.py | sed 's/^/     /' )
echo
echo "Работающая версия НЕ изменена. Следующий шаг — проверка готовности (ничего не меняет):"
echo "     cd '$PROJECT' && bash '$TOOLS/deploy.sh' check"
echo "Если все пункты зелёные — обновление:"
echo "     cd '$PROJECT' && bash '$TOOLS/deploy.sh'"
