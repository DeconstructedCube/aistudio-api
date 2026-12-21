# Stage 0: Build Web Admin SPA with Bun
FROM oven/bun:1-slim AS web-builder

WORKDIR /build/web
COPY web/package.json web/bun.lock ./
RUN bun install --frozen-lockfile
COPY web/ ./
RUN bun run build

# Stage 1: Build native Go WAA signer daemon
FROM golang:1.27-bookworm AS signer-builder

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    xz-utils \
    build-essential \
    file \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://ziglang.org/download/0.17.1/zig-$(uname -m)-linux-0.17.1.tar.xz | tar -xJ -C /opt \
    && mv /opt/zig-* /opt/zig \
    && ln -s /opt/zig/zig /usr/local/bin/zig

COPY waa-signer/ waa-signer/
WORKDIR /build/waa-signer
RUN chmod +x build.sh && ./build.sh

# Stage 2: Runtime Python environment
# Use Debian 12 (bookworm) explicitly so package names stay stable.
FROM python:3.11-slim-bookworm

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AISTUDIO_DATA_DIR=/app/data \
    AISTUDIO_CONFIG_FILE=/app/data/config.yaml

# Install minimal system dependencies for HTTPS and healthchecks
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

# Copy package metadata and source for single-source dependency installation
COPY pyproject.toml main.py ./
COPY src/ src/
COPY --from=web-builder /build/src/aistudio_api/static/ /app/src/aistudio_api/static/

# Install Python runtime dependencies from pyproject.toml (single source of truth)
RUN pip install --no-cache-dir .

# Copy precompiled native WAA signer service from builder stage
COPY --from=signer-builder /build/waa-signer/bin/waa-signer /app/waa-signer/bin/waa-signer
RUN chmod +x /app/waa-signer/bin/waa-signer

COPY defaults/config.yaml /app/defaults/config.yaml
COPY defaults/config.yaml /app/config.yaml
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
# Create necessary directories
RUN mkdir -p /app/data /tmp

# Set permissions
RUN chmod +x /app/main.py /app/docker-entrypoint.sh

# Expose API server port
EXPOSE 8080

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

# Container entrypoint and default command
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python3", "main.py", "server", "--port", "8080"]
