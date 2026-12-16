# Stage 1: Build Vue 3 Frontend
FROM m.daocloud.io/docker.io/library/node:22-slim AS frontend-builder
WORKDIR /build/frontend
COPY frontend/package.json ./
RUN npm install --no-audit --no-fund --registry=https://registry.npmmirror.com
COPY frontend/ ./
RUN npm run build

# Stage 2: Install built-in NetEase Cloud Music API (@neteasecloudmusicapienhanced/api)
FROM m.daocloud.io/docker.io/library/node:22-slim AS ncm-builder
WORKDIR /build/ncm-api
COPY ncm-api/package.json ncm-api/server.js ./
RUN npm install --omit=dev --no-audit --no-fund --registry=https://registry.npmmirror.com

# Stage 3: Install built-in KuGou Music API (MakcRe/KuGouMusicApi)
FROM m.daocloud.io/docker.io/library/node:22-slim AS kg-builder
WORKDIR /build/kg-api
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates tar \
    && rm -rf /var/lib/apt/lists/* \
    && curl -sSL https://github.com/MakcRe/KuGouMusicApi/archive/refs/heads/master.tar.gz \
       | tar -xz --strip-components=1 -C /build/kg-api \
    && npm install --omit=dev --no-audit --no-fund --registry=https://registry.npmmirror.com

# Stage 4: Final All-in-One Runtime (Python 3.12 + Node 22 binary + Vue static + FastAPI + NCM + KG)
FROM docker.1ms.run/library/python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    MUSIC_DIR=/music \
    DATA_DIR=/data \
    STATIC_DIR=/app/static \
    NCM_API_HOST=127.0.0.1 \
    NCM_API_PORT=3000 \
    KG_API_HOST=127.0.0.1 \
    KG_API_PORT=3001 \
    PORT=8080

WORKDIR /app

# Copy Node.js runtime binary from node:22-slim (keeps image lean)
COPY --from=ncm-builder /usr/local/bin/node /usr/local/bin/node

# Install Python backend dependencies
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r /app/backend/requirements.txt

# Copy backend code, built Vue SPA, built-in NetEase API, built-in KuGou API, and entrypoint
COPY backend/app /app/backend/app
COPY --from=frontend-builder /build/frontend/dist /app/static
COPY --from=ncm-builder /build/ncm-api /app/ncm-api
COPY --from=kg-builder /build/kg-api /app/kg-api
COPY docker/entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

VOLUME ["/music", "/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/auth/status')" || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
