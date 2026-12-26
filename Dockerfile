FROM docker:29-cli@sha256:34507eb5069d8be82c95dd3b6987d4250fd5fee49b82e2509b7d7a7030740d6d AS docker
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM python:3.14-slim-bookworm@sha256:4d84f2ac464feeb211ba2fdc3e8766446938404b01ab71b16171404119d20b85 AS runtime
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY localci ./localci
COPY backup.py ./backup.py
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
# The commit this image was built from, shown on the dashboard; the self-update helper sets it.
ARG LOCALCI_VERSION=""
ENV LOCALCI_VERSION=$LOCALCI_VERSION

FROM runtime AS executor
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
# Compose and Buildx, for the dashboard's self-update helper (localci/updater.py).
COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
COPY smoke.py smoke_parallel.py smoke_artifacts.py smoke_sysbox.py ./
CMD ["python", "-m", "localci.worker"]

FROM runtime AS dashboard
RUN groupadd -g 10001 editor && useradd --uid 10002 --gid editor --create-home dashboard
USER 10002:10001
CMD ["python", "-m", "localci.web"]
