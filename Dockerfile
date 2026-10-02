# Automailic container image.
#
# Multi-stage: (1) build the Vite frontend into the package's static UI dir, then
# (2) install the Python package (which now bundles that built UI) into a slim runtime.
#
# Build:   docker build -t automailic .
# Run:     docker run --rm -p 3000:3000 \
#              -v "$HOME/.automailic:/root/.automailic" \
#              automailic
#
# Note: `automailic serve` reads saved config from ~/.automailic (mounted above) and binds
# to the configured host/port (default 127.0.0.1:3000). To reach it from outside the
# container, set the config host to 0.0.0.0. With no saved config, run setup first, e.g.:
#   docker run --rm -it -v "$HOME/.automailic:/root/.automailic" automailic automailic quickstart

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
WORKDIR /app

# Project metadata + source, including the freshly built UI bundle from stage 1.
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=frontend /app/src/automailic/web/static/ui ./src/automailic/web/static/ui

# Install the package and its dependencies.
RUN pip install --no-cache-dir .

EXPOSE 3000
CMD ["automailic", "serve", "--no-browser"]
