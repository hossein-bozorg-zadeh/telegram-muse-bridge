# Telegram Muse bridge — optional container for public-repo users.
# The token is NEVER baked in: pass TELEGRAM_BOT_TOKEN at runtime
# (see connector/tg.py) and mount your config/state as volumes.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . /app
RUN useradd -m bridge && mkdir -p /app/state && chown -R bridge /app
USER bridge
VOLUME ["/app/state"]
# local.json (IDs/policy only, no secrets) must be mounted/provided.
CMD ["python3", "listener.py", "--config", "/app/local.json"]
