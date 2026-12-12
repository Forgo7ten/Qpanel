#!/usr/bin/env sh
set -eu

cd /app/backend

if [ "${QPANEL_SKIP_MIGRATE:-0}" != "1" ]; then
  alembic upgrade head
fi

exec uvicorn qpanel.main:create_app \
  --factory \
  --host "${QPANEL_HTTP_HOST:-0.0.0.0}" \
  --port "${QPANEL_HTTP_PORT:-8080}"
