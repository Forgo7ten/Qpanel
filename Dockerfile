# syntax=docker/dockerfile:1

# Stage 1: Compile pure static React + Vite SPA
FROM node:22-alpine AS frontend-builder
ARG NPM_REGISTRY_URL=""
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN if [ -n "$NPM_REGISTRY_URL" ]; then \
      npm ci --no-audit --no-fund --registry="$NPM_REGISTRY_URL"; \
    else \
      npm ci --no-audit --no-fund; \
    fi
COPY docs/guide /build/docs/guide
COPY frontend/ ./
RUN npm run build

# Stage 2: Unified QPanel Python 3.12 runtime (API + Embedded Scheduler + Static SPA)
FROM python:3.12-slim AS runtime
ARG PYPI_MIRROR_URL=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QPANEL_FRONTEND_DIST_DIR=/app/frontend/dist

RUN groupadd -r qpanel && useradd -r -g qpanel -d /app -s /sbin/nologin qpanel

WORKDIR /app/backend
COPY backend/pyproject.toml ./
RUN mkdir -p src/qpanel && printf '__version__ = "1.0.0"\n' > src/qpanel/__init__.py && \
    if [ -n "$PYPI_MIRROR_URL" ]; then \
      pip install --no-cache-dir -i "$PYPI_MIRROR_URL" ".[aux]"; \
    else \
      pip install --no-cache-dir ".[aux]"; \
    fi

COPY backend/src ./src
COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
RUN if [ -n "$PYPI_MIRROR_URL" ]; then \
      pip install --no-deps --no-cache-dir -i "$PYPI_MIRROR_URL" .; \
    else \
      pip install --no-deps --no-cache-dir .; \
    fi

COPY --from=frontend-builder /build/frontend/dist /app/frontend/dist
COPY scripts/entrypoint.sh /app/scripts/entrypoint.sh
RUN chmod +x /app/scripts/entrypoint.sh && chown -R qpanel:qpanel /app

USER qpanel
EXPOSE 8080

HEALTHCHECK --interval=20s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import os, urllib.request; port = os.environ.get('QPANEL_HTTP_PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
