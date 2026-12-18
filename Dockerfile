FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DENO_INSTALL=/usr/local \
    PORT=8000 \
    OUTPUT_DIR=/data/downloads \
    CACHE_DB_PATH=/data/cache.sqlite3

# Install FFmpeg and curl/unzip to install Deno (supports both amd64 and arm64)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    unzip \
    ca-certificates \
    && curl -fsSL https://deno.land/install.sh | sh \
    && apt-get purge -y --auto-remove curl unzip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml LICENSE README.md ./
COPY src ./src

# Install the app plus yt-dlp's PO-token extractor plugin for datacenter deployments
RUN pip install --no-cache-dir . bgutil-ytdlp-pot-provider

VOLUME ["/data"]
EXPOSE 8000

CMD ["sh", "-c", "spotify-to-mp3 serve --host 0.0.0.0 --port ${PORT:-8000} --no-browser"]
