# Automailic container image.
#
# Multi-stage: (1) build the Vite frontend into the package's static UI dir, then
# (2) install the Python package (which bundles that built UI) into a slim runtime that runs
# as an unprivileged user with all state on the /data volume.
#
# Build:  docker build -t automailic .
# Run:    docker compose up -d          (see compose.yaml and docs/container-deployment.md)
#
# The container configures itself from AUTOMAILIC_* environment variables (no interactive
# setup step) and always requires sign-in, because it listens on 0.0.0.0. Two TLS shapes:
#   * in-app TLS (default): serves HTTPS itself — a self-signed certificate unless you mount
#     one and set AUTOMAILIC_SSL_CERTFILE / AUTOMAILIC_SSL_KEYFILE;
#   * AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1: a proxy / cloud ingress (Azure Container Apps,
#     App Service, nginx, Caddy) terminates TLS and forwards plain HTTP to this port.

# ---- Stage 1: build the frontend ----------------------------------------------------
FROM node:22-slim AS frontend
WORKDIR /app/frontend

# Install deps first (cache-friendly), then build. The Vite config emits to
# ../src/automailic/web/static/ui, so we need the src tree present at build time.
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
COPY src/ /app/src/
RUN npm run build

# ---- Stage 2: python runtime --------------------------------------------------------
FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AUTOMAILIC_HOME=/data \
    AUTOMAILIC_HOST=0.0.0.0 \
    AUTOMAILIC_PORT=3000 \
    # Never run OS trust-store commands (the local-CA "trust this computer" flow) in a container.
    AUTOMAILIC_TLS_OS_COMMANDS=off

WORKDIR /app

# Project metadata + source, including the freshly built UI bundle from stage 1.
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=frontend /app/src/automailic/web/static/ui ./src/automailic/web/static/ui

# Install the package and its dependencies (code stays root-owned and read-only to the
# service user, so a compromised process cannot rewrite its own code).
RUN pip install ".[postgres]" \
 && groupadd --system --gid 10001 automailic \
 && useradd --system --uid 10001 --gid automailic --home-dir /data --shell /usr/sbin/nologin automailic \
 && mkdir -p /data \
 && chown automailic:automailic /data \
 && chmod 700 /data

COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/automailic-entrypoint

USER automailic:automailic
VOLUME ["/data"]
EXPOSE 3000

# Liveness: /health over whichever scheme this container serves (self-signed in-app TLS is
# fine to skip verification for — the probe talks to its own loopback).
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python", "-c", "import os,ssl,urllib.request as u; proxy=os.environ.get('AUTOMAILIC_TLS_TERMINATED_BY_PROXY','').lower() in ('1','true','yes','on'); s='http' if proxy else 'https'; u.urlopen(f\"{s}://127.0.0.1:{os.environ.get('AUTOMAILIC_PORT','3000')}/health\", timeout=4, context=None if proxy else ssl._create_unverified_context())"]

ENTRYPOINT ["/usr/local/bin/automailic-entrypoint"]
CMD ["automailic", "serve", "--no-browser", "--init-if-missing"]
