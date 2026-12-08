# Phase 11 — выкат единой платформы (Terminal + /3d/) на staging и production

Ветка `integration/3d-headquarters` = патч 3D-команды (`5d9f536`, сборка `cp3d-304db9964efd`) + ветка `multi-broker`
+ исправления основной команды.

Документ НЕ утверждает, что что-либо развёрнуто. Фактический production SHA проверяется только на сервере:
`git -C /opt/cryptopilot rev-parse HEAD` и поле версии `/healthz` (`<sha12>-<дата>`); в отчётах указывать именно его.
Состояние на 2026-12-08 19:30Z (SSH, только чтение): production = 7b48e92 (Phase 03); 71a5eee утверждён к развёртыванию
после окончания наблюдения 2026-12-08 23:33:57Z, после него — собственное 24-часовое наблюдение.

## Условия (все обязательны)
1. 71a5eee развёрнут, его 24-часовое наблюдение (`monitor24.sh`) завершено без отклонений.
2. Зелёный CI (Linux) на ТОЧНОМ SHA ветки интеграции.
3. Зелёный staging этого же SHA (раздел 2), проверка в настоящем браузере.
4. Брокерские модули: только чтение сводок. На сервере нет терминала MT5, ключей Alpaca, флагов исполнения;
   `BROKER_MODE` не `live`; внешние демо-ордера не отправляются.

## 1. Сборка 3D на сервере (только домашний каталог, production не затрагивается)
```bash
cd ~/cp-upload && sha256sum -c cp3d-304db9964efd.zip.sha256
umask 022; R=~/cp-staging/3d/releases; mkdir -p $R
python3 -I -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" cp3d-304db9964efd.zip $R
(cd $R/cp3d-304db9964efd && sha256sum -c ~/cp-upload/SHA256SUMS_304db9964efd.txt | grep -vc ': OK$')   # 0
cd ~/cp-staging/3d && ln -sfn releases/cp3d-304db9964efd current.new && mv -Tf current.new current
```

## 2. Staging точного SHA (тот же сервер, изолированно, порт только на 127.0.0.1)
```bash
cp <код SHA>/scripts/staging.sh ~/cp-staging/staging.sh      # версия с STAGING_3D / STAGING_BROWSER_PORT / login
export STAGING_3D=$HOME/cp-staging/3d STAGING_BROWSER_PORT=18090
bash ~/cp-staging/staging.sh up <ПОЛНЫЙ_SHA>
bash ~/cp-staging/staging.sh check
bash ~/cp-staging/staging.sh restart
bash ~/cp-staging/staging.sh soak 30
```
Браузер с компьютера разработки: `ssh -L 18090:127.0.0.1:18090 deploy@сервер`, затем http://127.0.0.1:18090/.
Вход: `bash ~/cp-staging/staging.sh login <TG_ID владельца>` → initData, подписанный случайным тестовым токеном staging
(к настоящему боту не подходит), отправить в `POST /api/auth/webapp`.

Проверки:
* гость: `/3d/` → 302 на `/`, `/api/3d/finance` → 401; не владелец → 403 на `/3d/`, `/api/3d/finance`, `/api/corp/approvals`;
* владелец: `/3d/` 200 + собственный CSP, `/3d/build.json` → `build_id` 304db9964efda3818d5241cfe4a534aa;
* главная → «3D Headquarters» → CONNECTED без повторного входа → «← Платформа»;
* контролируемый живой workflow без внешних источников (не зависит от лимитов BLS):
  `POST /api/corp/research {"kind":"director_review","require_approval":true}` → Pause → Resume → Approve →
  `succeeded`; второй такой же → Reject → `cancelled`;
* команды: retry упавшей задачи, повтор того же ключа → `replayed:true`, тот же ключ для другой команды/цели → 409
  `idempotency_conflict`, недопустимый переход → 409 `conflict`; без `X-CP-Request` → 403;
* перезапуск контейнера: SSE возобновляется с прежнего seq, журнал цел; телефон: по умолчанию Professional Terminal;
* `/api/3d/finance`: `contract` v1.4/v1.5 поля, 4 контура (`mt5_demo`, `alpaca_paper` — «не подключён» на сервере),
  `external_orders: 0`, без котировок;
* soak: production `/healthz` 200 всё время, свободной RAM хоста ≥ 700 МБ.
Затем `bash ~/cp-staging/staging.sh down` (каталог `~/cp-staging/3d` остаётся для production).

## 3. Production (только после условий 1–3)
```bash
python3 ~/cp-tools/backup.py create ...                  # резервный набор всех баз (как в PHASE08_STAGING_PLAN)
P=/opt/cryptopilot
mkdir -p $P/3d/releases && cp -a ~/cp-staging/3d/releases/cp3d-304db9964efd $P/3d/releases/
(cd $P/3d && ln -sfn releases/cp3d-304db9964efd current.new && mv -Tf current.new current)
git push origin <ПОЛНЫЙ_SHA>:main                          # с компьютера разработки
bash ~/cp-tools/deploy.sh deploy --commit <ПОЛНЫЙ_SHA>
```
`3d/` не отслеживается git (`.gitignore`), deploy.sh его не трогает; compose монтирует `./3d:/app/3d:ro` и задаёт
`CP_3D_DIR=/app/3d`. Проверки после deploy: `verify_deploy`, 7 заданий, `/3d/` гость 302, владелец 200 (браузер,
https://pilot.soario.ai/3d/), `build.json`, журнал аудита `corp.*`, память; затем `monitor24.sh start`.

## 4. Откат (проверен)
* Код: `deploy.sh rollback` → 71a5eee. Совместимость базы проверена 2026-12-08: код 71a5eee на копии базы
  интегрированной версии (колонка `workflows.paused`, таблица `command_log`) — healthy, workflow читается, ошибок нет.
* 3D-файлы: `ln -sfn releases/<предыдущая> current.new && mv -Tf current.new current` — без перезапуска;
  переключение атомарно (rename), уже открытые вкладки догружают свои хэшированные `assets/*` из последних 3 релизов
  (`static3d._previous_release_asset`), поэтому предыдущий релиз в `releases/` не удалять сразу.
* Выключить 3D полностью: убрать ссылку `current` и каталог сборки → `/3d/` 404; backend не затрагивается.
