# STETHO image. Built from the repository root: docker compose builds it from deploy/compose.yaml.
# Base images are pinned by digest; update the tag and the digest together.

FROM ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424 AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Runtime dependencies only, exactly as locked; uv never downloads a Python.
RUN uv sync --frozen --no-dev --no-install-project --python-preference only-system \
    && rm /usr/local/bin/uv
COPY stetho ./stetho
# Compiled now: the root file system of the container is read-only.
RUN .venv/bin/python -m compileall -q stetho

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --from=build /app /app
WORKDIR /app
# Root of the container on purpose: see docs/features/deployment.md, "Container user".
# Compose drops every capability, so it reads only what this user owns or what anyone may read.
USER 0:0
ENTRYPOINT ["/app/.venv/bin/python", "-m", "stetho", "--config", "/config/stetho.yaml"]
