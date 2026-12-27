# Base images. Local builds and pull requests use python:3.14-slim; published images
# (main, release tags) pass the Docker Hardened Images pair from
# `.github/workflows/docker.yml` (dhi.io/python:3.14-debian13-dev and
# dhi.io/python:3.14-debian13). Always pass a matched pair: the venv links to the
# builder's interpreter path, which the runtime image must have too.
# CI tests this version: keep the `image: true` leg in `.github/workflows/test.yml` in step
ARG BUILD_BASE=python:3.14-slim
ARG RUNTIME_BASE=python:3.14-slim

FROM ${BUILD_BASE} AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv

# The venv uses the base image's Python, never one uv downloads.
ENV UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev

# No RUN in this stage: the hardened runtime image has no shell.
FROM ${RUNTIME_BASE}

WORKDIR /app

# Runs as UID/GID 65532 (`nonroot` in Docker Hardened Images); no passwd entry is
# needed. Nothing writes inside /app at run time and files keep their default modes,
# so the image also runs under another UID (e.g. `--user 1000:1000`).
COPY --from=builder --chown=65532:65532 /app /app

ARG APP_VERSION=develop
ARG GIT_COMMIT=N/A
ENV APP_VERSION=${APP_VERSION} \
    GIT_COMMIT=${GIT_COMMIT} \
    HOME=/tmp \
    PATH="/app/.venv/bin:$PATH"

USER 65532:65532

EXPOSE 5001

ENTRYPOINT ["python", "-m", "lumen.entrypoint"]
