# ── Stage 1: Build frontend ──────────────────────────────────────────
FROM node:22-alpine AS frontend-builder
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ .
RUN npm run build

# ── Stage 2: Build Python virtualenv ─────────────────────────────────
FROM python:3.11-slim-bookworm AS backend-builder
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/pyproject.toml ./
RUN pip install --no-cache-dir uv && \
    uv venv /opt/venv && \
    uv pip install --python /opt/venv/bin/python --no-cache-dir .

# ── Stage 3: All-in-one runtime ──────────────────────────────────────
FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        postgresql-15 \
        postgresql-client-15 \
        nginx \
        supervisor \
        libpq5 \
        libgl1 \
        libglib2.0-0 \
        libxcb1 \
        libsm6 \
        libxext6 \
        libxrender1 \
        libfontconfig1 \
        libice6 \
        gosu \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/nginx/sites-enabled/default

ENV PATH="/opt/venv/bin:$PATH"

# Copy Python virtualenv and backend source
WORKDIR /app
COPY --from=backend-builder /opt/venv /opt/venv
COPY backend/app ./app
COPY backend/alembic ./alembic
COPY backend/alembic.ini .
COPY backend/entrypoint.sh .

# Copy frontend build
COPY --from=frontend-builder /app/dist /usr/share/nginx/html

# Copy all-in-one configs
COPY docker/allinone/nginx.conf /etc/nginx/conf.d/babeldoc.conf
COPY docker/allinone/supervisord.conf /etc/supervisor/conf.d/babeldoc.conf
COPY docker/allinone/backend-start.sh /usr/local/bin/backend-start.sh
COPY docker/allinone/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh /usr/local/bin/backend-start.sh

VOLUME ["/data"]
EXPOSE 80

HEALTHCHECK --interval=15s --timeout=10s --start-period=30s --retries=5 \
    CMD python -c "import httpx; r = httpx.get('http://127.0.0.1/api/health'); r.raise_for_status()"

ENTRYPOINT ["/entrypoint.sh"]
