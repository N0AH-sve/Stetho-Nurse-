# NURSE image. Built from the repository root: docker compose builds it from deploy/compose.yaml.
# NURSE uses the standard library only: no dependency is installed.
# The base image is pinned by digest; update the tag and the digest together.

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
COPY nurse ./nurse
# Compiled now: the root file system of the container is read-only.
RUN python -m compileall -q nurse
# Root of the container on purpose: see docs/features/deployment.md, "Users of phase 3".
# Compose drops every capability. The commands in Hermes run as the user of the catalogue.
USER 0:0
ENTRYPOINT ["python", "-m", "nurse", "--config", "/config/nurse.toml"]
