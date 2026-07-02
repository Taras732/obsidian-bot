# syntax=docker/dockerfile:1.6
FROM python:3.13-slim AS base

# git — для git_sync; ffmpeg — для yt-dlp; ca-certificates — для HTTPS до GitHub/Telegram/Anthropic
RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        ffmpeg \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Europe/Kyiv

WORKDIR /app

# Залежності окремим шаром для кешу
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Код бота (config.yaml, telegram_bot/)
COPY config.yaml ./
COPY telegram_bot ./telegram_bot

# Збігається з host taras на node-auto (USER_UID=1000) → права на vault і state OK
ARG USER_UID=1000
ARG USER_GID=1000
RUN groupadd --gid ${USER_GID} bot \
    && useradd --uid ${USER_UID} --gid ${USER_GID} --create-home --shell /bin/bash bot

# State поза /app — в volume, щоб контейнер можна перебудовувати без втрати черги
RUN mkdir -p /var/lib/obsidian-bot && chown -R bot:bot /var/lib/obsidian-bot /app
ENV FAILED_QUEUE_FILE=/var/lib/obsidian-bot/failed_queue.json

USER bot

CMD ["python", "-m", "telegram_bot.bot"]
