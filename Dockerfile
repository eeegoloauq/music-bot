FROM python:3.12-slim
WORKDIR /app
RUN apt-get update \
 && apt-get install -y --no-install-recommends flac \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
# Install dependencies from the frozen lockfile.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
ARG MUSICBOT_EXTRAS=""
RUN if [ "$MUSICBOT_EXTRAS" = "soulseek" ]; then \
      uv sync --frozen --no-dev --extra soulseek; \
    else uv sync --frozen --no-dev; fi
ENV PATH="/app/.venv/bin:$PATH"
COPY src/ .
# Do not run as root: /app stays root-owned and read-only to the bot, which
# writes to /data and the configured library. Compose sets the UID and GID.
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin app \
 && install -d -o 1000 -g 1000 /data
USER 1000:1000
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('https://api.telegram.org', timeout=5)" || exit 1
CMD ["python", "bot.py"]
