#!/usr/bin/env bash
set -euo pipefail

export PYTHONUNBUFFERED=1
echo "[*] Initializing Smart Courier on Render Linux runtime..."

# Apply non-destructive Alembic migrations against persistent PostgreSQL
echo "[*] Applying database migrations to latest head..."
python -u -m flask --app wsgi.py db upgrade

# Run single-process catalog, admin-profile, and optional demo/sample-pack initialization
echo "[*] Running single-process production & seed initialization..."
python -u -m flask --app wsgi.py deploy-init

# Launch Gunicorn WSGI production server promptly so Render detects open port
echo "[*] Starting Gunicorn WSGI server on port ${PORT:-10000}..."
exec gunicorn \
    --bind "0.0.0.0:${PORT:-10000}" \
    --workers "${WEB_CONCURRENCY:-1}" \
    --threads 4 \
    --timeout 120 \
    --access-logfile - \
    --error-logfile - \
    wsgi:app
