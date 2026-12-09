FROM python:3.11-slim

# Не писать .pyc, не буферизовать логи.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MINIAPP_HOST=0.0.0.0 \
    MINIAPP_PORT=8080

WORKDIR /app

# Сначала зависимости — для кэша слоёв.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Затем код проекта.
COPY . .

# Папка для SQLite (монтируется volume'ом в compose).
RUN mkdir -p /app/data

EXPOSE 8080

# Живость: процесс отвечает, база читается, приём сообщений Telegram не завис (/healthz).
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3   CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=4).status==200 else 1)"

# BOT_TOKEN и DOMAIN приходят из окружения (.env). Секретов в образе нет.
# Единая точка запуска: TELEGRAM_ENABLED=1 (по умолчанию) — как прежде, с ботом; TELEGRAM_ENABLED=0 — без бота
# и без BOT_TOKEN (веб-платформа, фоновые задачи, планировщик, уведомления во «входящие»).
CMD ["python", "-m", "core.runtime"]
