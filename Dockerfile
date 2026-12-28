FROM python:3.12-slim

LABEL org.opencontainers.image.title="Richeh MP3 Organizer" \
      org.opencontainers.image.description="Smart Docker MP3 organizer with multi-folder watcher, smart-ar Arabic/English tagging, high-res covers, Gemini AI, Telegram + yt-dlp, duplicate isolation, and Plex auto-refresh" \
      org.opencontainers.image.source="https://github.com/crcking/richeh-mp3-organizer" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_DIR=/config \
    DATA_DIR=/data \
    WATCH_ROOT=/watch \
    WEB_PORT=8787 \
    PUID=999 \
    PGID=1000 \
    TZ=Asia/Nicosia

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      curl \
      gosu \
    && rm -rf /var/lib/apt/lists/*

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY scripts/ /app/scripts/
COPY app/ /app/app/
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh /app/scripts/mp3_organizer.py

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${WEB_PORT}/api/health" || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python3", "-m", "app.main"]
