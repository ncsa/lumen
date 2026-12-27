# Base images. Local builds and pull requests use python:3.14-slim; published images
# (main, release tags) pass the Docker Hardened Images pair from
# `.github/workflows/docker.yml` (dhi.io/python:3.14-debian13-dev and
# dhi.io/python:3.14-debian13). Always pass a matched pair: the venv links to the
# builder's interpreter path, which the runtime image must have too.
ARG BUILD_BASE=python:3.14-slim
ARG RUNTIME_BASE=python:3.14-slim

# CI tests this version: keep the `image: true` leg in `.github/workflows/test.yml` in step
FROM ${BUILD_BASE} AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv

# The venv uses the base image's Python, never one uv downloads.
ENV UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable

COPY . .
# Non-editable: the image runs the installed package, as a wheel would.
RUN uv sync --frozen --no-dev --no-editable

# No RUN in this stage: the hardened runtime image has no shell.
FROM ${RUNTIME_BASE}

WORKDIR /app

# Runs as UID/GID 65532 (`nonroot` in Docker Hardened Images); no passwd entry is
# needed.
COPY --from=builder --chown=65532:65532 /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/tmp \
    MONITOR_CONFIG=/app/config.yaml

USER 65532:65532

EXPOSE 5002

# Upgrades the schema to head, then serves.
CMD ["monitor", "start"]
