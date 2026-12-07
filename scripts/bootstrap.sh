#!/usr/bin/env bash
# Первичное получение инструментов деплоя на сервере, где старая версия (до Phase 02)
# ещё не содержит scripts/deploy.sh.
#
# Что делает:
#   1. САМ находит папку проекта (по запущенным контейнерам docker compose и типичным путям) —
#      переходить в неё вручную не нужно;
#   2. git fetch и копирует 5 файлов из указанного коммита в отдельную папку ~/cp-tools (вне проекта);
#   3. запоминает путь к проекту (~/cp-tools/project-dir);
#   4. запускает `deploy.sh check` — ТОЛЬКО ЧТЕНИЕ: ничего не меняет.
# НЕ делает checkout/pull, НЕ трогает работающие контейнеры, .env и данные, ничего не пересобирает.
#
# Запуск одной строкой (КОММИТ — проверенный коммит, его называет разработчик):
#   curl -fsSL https://raw.githubusercontent.com/Garich1994/crypto-trade-bot/КОММИТ/scripts/bootstrap.sh | CP_REF=КОММИТ bash
set -euo pipefail

REF="${CP_REF:-origin/main}"
TOOLS="${CP_TOOLS_DIR:-$HOME/cp-tools}"
REPO_NAME="crypto-trade-bot"

is_project() {  # папка проекта: git-репозиторий с docker-compose.yml (сервисы bot и caddy) или с нужным origin
  [ -f "$1/docker-compose.yml" ] && git -C "$1" rev-parse --git-dir >/dev/null 2>&1 &&
    { git -C "$1" remote get-url origin 2>/dev/null | grep -qi "$REPO_NAME" || grep -q 'caddy' "$1/docker-compose.yml"; }
}

find_project() {
  local d c list=""
  if [ -n "${CP_PROJECT_DIR:-}" ]; then
    is_project "$CP_PROJECT_DIR" || { echo "[x] $CP_PROJECT_DIR — не папка проекта ($REPO_NAME)" >&2; return 1; }
    echo "$CP_PROJECT_DIR"; return 0
  fi
  d="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  # Если пользователь уже стоит в git-папке с docker-compose.yml — это и есть проект (явный выбор важнее поиска).
  if [ -n "$d" ] && [ -f "$d/docker-compose.yml" ]; then echo "$d"; return 0; fi
  {
    if command -v docker >/dev/null 2>&1; then
      docker ps --format '{{.Label "com.docker.compose.project.working_dir"}}' 2>/dev/null || true
    fi
    for c in "$HOME/$REPO_NAME" "/root/$REPO_NAME" "/opt/$REPO_NAME" "/srv/$REPO_NAME" /home/*/"$REPO_NAME"; do echo "$c"; done
  } | awk 'NF && !seen[$0]++' | while IFS= read -r c; do
    is_project "$c" && echo "$c"
  done > "${TMPDIR:-/tmp}/cp-candidates.$$" || true
  list="$(cat "${TMPDIR:-/tmp}/cp-candidates.$$" 2>/dev/null || true)"; rm -f "${TMPDIR:-/tmp}/cp-candidates.$$"
  local n; n=$(printf '%s\n' "$list" | awk 'NF' | wc -l)
  if [ "$n" -eq 1 ]; then printf '%s\n' "$list" | awk 'NF'; return 0; fi
  if [ "$n" -eq 0 ]; then
    echo "[x] Не удалось найти папку проекта автоматически." >&2
  else
    echo "[x] Найдено несколько папок проекта — выберите нужную:" >&2
    printf '%s\n' "$list" | sed 's/^/     /' >&2
  fi
  echo "    Повторите, указав папку:  CP_PROJECT_DIR=/путь/к/проекту bash ..." >&2
  return 1
}

PROJECT="$(find_project)" || exit 2
cd "$PROJECT"
echo "[ok] Папка проекта: $PROJECT"

git fetch origin main >/dev/null 2>&1 || { echo "[x] git fetch не удался (нет связи с GitHub?)"; exit 1; }
COMMIT="$(git rev-parse --short "$REF" 2>/dev/null)" || { echo "[x] коммит/ссылка $REF не найдены после git fetch"; exit 1; }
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
echo "$PROJECT" > "$TOOLS/project-dir"
echo "$REF @ $COMMIT" > "$TOOLS/SOURCE"

echo "[ok] Инструменты из $REF ($COMMIT) сохранены в $TOOLS:"
( cd "$TOOLS" && sha256sum deploy.sh verify_deploy.py Caddyfile.maintenance Caddyfile.guard backup.py | sed 's/^/     /' )
echo
echo "Работающая версия НЕ изменена. Запускаю проверку готовности (только чтение, ничего не меняет)…"
if [ "${CP_NO_CHECK:-0}" = "1" ]; then exit 0; fi
bash "$TOOLS/deploy.sh" check || true
echo
echo "Если выше написано «ГОТОВО» — обновление запускается так (проект находится автоматически):"
echo "     bash '$TOOLS/deploy.sh' --commit $(git rev-parse "$REF")"
