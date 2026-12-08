FROM docker:29-cli@sha256:34507eb5069d8be82c95dd3b6987d4250fd5fee49b82e2509b7d7a7030740d6d AS docker
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
# Compose and Buildx, for the dashboard's self-update helper (localci/updater.py).
COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY localci ./localci
COPY smoke.py smoke_parallel.py smoke_artifacts.py smoke_sysbox.py ./
COPY backup.py ./backup.py
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# The commit this image was built from, shown on the dashboard; the self-update helper sets it.
ARG LOCALCI_VERSION=""
ENV LOCALCI_VERSION=$LOCALCI_VERSION
CMD ["python", "-m", "localci.web"]
