# syntax=docker/dockerfile:1
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends aria2 ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY config.py main.py logging_setup.py ./
COPY engine ./engine
COPY bot ./bot
COPY db ./db
COPY web ./web
COPY scheduler ./scheduler
COPY db/schema.sql ./db/schema.sql

RUN pip install --no-cache-dir . yt-dlp \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /data/downloads /data/db \
    && chown -R appuser:appuser /app /data

USER appuser

ENV DOWNLOAD_DIR=/data/downloads \
    DATABASE_PATH=/data/db/downloader.db \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8081

EXPOSE 8081
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/healthz', timeout=3)"

CMD ["python", "main.py"]
