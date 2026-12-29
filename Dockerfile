# Multi-stage image: builds the React/Vite frontend and runs FastAPI via uv.
# Default extras install the web server, BYOK agent, MCP, and Postgres driver WITHOUT
# torch or sentence-transformers (cutting image size dramatically while preserving all
# web/API behavior). Pass --build-arg INSTALL_EXTRAS="--extra all" only if you need
# local sentence-transformers embeddings inside the container.
# Never bake secrets or .env files into image layers.

FROM node:22-alpine AS web-builder
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
WORKDIR /app

ARG INSTALL_EXTRAS="--extra server --extra db --extra agent"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    SELF_HOST=true \
    API_WEB_DIST_DIR=/app/web/dist \
    API_GALLERY_DIR=/app/data/gallery \
    REPO_ANALYST_CACHE_DIR=/tmp/repo-analyst-cache

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /uvx /bin/

COPY pyproject.toml uv.lock README.md ./
COPY app/ ./app/
COPY db/migrations/ ./db/migrations/
COPY data/gallery/ ./data/gallery/
COPY skills/ ./skills/
COPY --from=web-builder /src/web/dist ./web/dist

RUN uv sync --locked --no-dev --no-editable ${INSTALL_EXTRAS} \
    && useradd --create-home --shell /bin/sh appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

# Default CMD serves local self-host compose (127.0.0.1:8000:8000).
# docker-compose.prod.yml overrides this to --no-self-host with SELF_HOST=false.
CMD ["/app/.venv/bin/repo-analyst", "serve", "--host", "0.0.0.0", "--port", "8000", "--self-host", "--allow-non-loopback"]
