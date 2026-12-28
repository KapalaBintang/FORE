# Multi-stage self-host image: builds the React/Vite frontend and serves it via FastAPI
# with SELF_HOST=true. Never bake secrets or .env files into image layers.

FROM node:22-alpine AS web-builder
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    SELF_HOST=true \
    API_WEB_DIST_DIR=/app/web/dist \
    API_GALLERY_DIR=/app/data/gallery

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /uvx /bin/

COPY pyproject.toml uv.lock README.md ./
COPY app/ ./app/
COPY evals/ ./evals/
COPY db/migrations/ ./db/migrations/
COPY data/gallery/ ./data/gallery/
COPY skills/ ./skills/
COPY --from=web-builder /src/web/dist ./web/dist

RUN uv sync --locked --no-dev --no-editable --extra all \
    && useradd --create-home --shell /bin/sh appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

# Bind 0.0.0.0 inside the container namespace; docker-compose.self-host.yml publishes 127.0.0.1:8000:8000.
CMD ["/app/.venv/bin/repo-analyst", "serve", "--host", "0.0.0.0", "--port", "8000", "--self-host", "--allow-non-loopback"]
