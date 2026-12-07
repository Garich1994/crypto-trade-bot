# Деплой crypto-trade-bot на VPS (Docker + HTTPS)

Пошагово для человека. В итоге бот работает 24/7, а дашборд открывается по HTTPS
(и может подключаться как Telegram Mini App). Секреты — только в `.env` на сервере,
в git они не попадают.

## Что получится
- Контейнер `bot` — Telegram-бот (long polling) + веб-дашборд на порту 8080 (внутренний).
- Контейнер `caddy` — обратный прокси с авто-HTTPS (Let's Encrypt) на ваш домен.

---

## Шаг 1. Арендовать VPS
- Подойдёт недорогой сервер, например **Hetzner CX22** (~€4.15/мес) или аналог
  (Timeweb, Aeza, DigitalOcean и т.п.).
- ОС: **Ubuntu 24.04**.
- После создания у вас есть **IP-адрес** сервера и доступ по SSH.

Установите Docker (на свежей Ubuntu):
```
curl -fsSL https://get.docker.com | sh
```

## Шаг 2. Направить домен на сервер
- В DNS вашего домена создайте **A-запись** для поддомена на IP сервера.
  Пример: `pilot.soario.ai` → `203.0.113.10`.
- Подождите, пока запись распространится (обычно минуты, иногда до часа).

## Шаг 3. Запустить на сервере
```
git clone <URL-репозитория> crypto-trade-bot
cd crypto-trade-bot
cp .env.example .env
nano .env            # впишите BOT_TOKEN и DOMAIN (тот самый поддомен)
docker compose up -d --build
```
Caddy сам получит HTTPS-сертификат для вашего `DOMAIN` при первом запросе.

## Шаг 4. Проверить
- Живость: откройте `https://DOMAIN/healthz` — должно вернуться `{"ok": true}`.
- Дашборд: откройте `https://DOMAIN/` в браузере.
- Из Telegram: команда `/dashboard` пришлёт кнопку с вашим адресом.

## Шаг 5. Логи и обслуживание
```
docker compose logs -f           # смотреть логи в реальном времени
docker compose logs -f bot       # только бот
docker compose restart bot       # перезапустить бота
docker compose pull && docker compose up -d --build   # обновить после git pull
```

## Шаг 6. Обновление и откат (рекомендуемый способ)
На сервере, из папки проекта:
```
bash scripts/deploy.sh                  # бэкап БД → git pull --ff-only → сборка → /healthz → авто-откат при сбое
bash scripts/deploy.sh rollback         # вернуть коммит, бывший до последнего деплоя
bash scripts/deploy.sh rollback <hash>  # вернуть конкретный коммит
```
- Бэкапы SQLite кладутся в `data/backups/journal-<UTC>.db` (онлайн-копия через sqlite backup API).
- Точка отката хранится в `data/backups/prev-commit`.
- `.env`, ключи и режим брокера скрипт не трогает. Проверка версии: `https://DOMAIN/api/config` → поле `version`.

## Шаг 7. Выкатка Phase 02 (безопасность и Safety Engine) — точная процедура

Сейчас на проде `84d2766`. Phase 02 меняет поведение (вход по подписи Telegram, роли, лимиты),
поэтому порядок важен. Все команды — на сервере, из папки проекта.

**7.1. До деплоя — дописать в `.env` (значения выбирает владелец; секреты не трогаем):**
```
OWNER_TELEGRAM_IDS=<ваш Telegram id>          # свой id можно узнать у @userinfobot
SAFETY_MAX_DAILY_LOSS_USDT=<дневной лимит убытка, USDT>
SAFETY_MAX_POSITION_USDT=<макс. размер позиции, USDT>
SAFETY_MAX_OPEN_POSITIONS=<макс. число открытых позиций>
SAFETY_MAX_DATA_AGE_SEC=<макс. возраст котировки, сек; напр. 60–120>
BOT_USERNAME=<имя бота без @>                   # для входа на сайте через Login Widget
```
Пока лимиты не заданы, Paper Trading **заблокирован** (это намеренно: без лимитов операции не выполняются).
`BOT_TOKEN`, ключи Binance и `BROKER_MODE` не менять.

**7.2. Деплой:** `bash scripts/deploy.sh` — бэкап БД, точка отката, сборка, `/healthz`, авто-откат при сбое.
Скрипт заранее предупредит, каких переменных из 7.1 не хватает (значения не печатает).

**7.3. Проверка после деплоя (5 минут):**
1. `https://DOMAIN/api/config` → `version` начинается с нового git-хеша.
2. `https://DOMAIN/api/paper/1` без входа → **401** (раньше отдавал данные).
3. Сайт: сканер, график, сетап ①–⑧, Машина времени работают без входа.
4. Mini App из Telegram: портфель открывается (вход автоматический по подписи Telegram).
5. Бот: `/limits` показывает ваши лимиты; `/paperbuy BTCUSDT 0.001 <стоп> <тейк>` открывает позицию.
6. С другого аккаунта Telegram: `/killswitch` и `/broker testnet` → «только владельцу».
7. `docker compose logs --tail 100 bot | grep -i error` — без новых ошибок.

**7.4. Откат:**
- Автоматический — если `/healthz` не ответил за 90 с.
- Ручной: `bash scripts/deploy.sh rollback` (вернёт `84d2766`) или `bash scripts/deploy.sh rollback 84d2766`.
- База совместима в обе стороны: Phase 02 только **добавляет** таблицы (`auth_sessions`, `audit_log`,
  `safety_rejections`, `safety_ops`) и столбцы `paper_positions.fee_rate/fee_usdt` со значением 0 по умолчанию;
  старая версия их игнорирует. Восстанавливать бэкап БД при откате **не нужно** (иначе потеряются сделки,
  сделанные после деплоя). Бэкап `data/backups/journal-<UTC>.db` — только на случай повреждения базы:
  `docker compose stop bot && cp data/backups/journal-<UTC>.db data/journal.db && docker compose start bot`.
- Новые переменные `.env` после отката можно не удалять — старая версия их не читает.

---

## Важное
- **Секреты только в `.env` на сервере.** В репозитории лежит лишь `.env.example`.
- База данных (`data/journal.db`) хранится в томе `./data` на сервере и переживает
  пересборку контейнера.
- Порты наружу открывает только Caddy (80/443). Бот/дашборд доступен снаружи
  исключительно через HTTPS.
- ⚠️ Это аналитический инструмент, не финансовый совет.
