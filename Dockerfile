FROM python:3.11-slim

# Не писать .pyc, не буферизовать логи. MALLOC_ARENA_MAX: по умолчанию glibc заводит до 8 областей памяти на ядро, и
# после обходов монет в фоновых потоках освобождённая память остаётся за процессом.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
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
CMD ["python", "-m", "bot.main"]
