# syntax=docker/dockerfile:1.28@sha256:bb22d9815c728170f72750f4e5b0d672e06176142e1d602c7e66c050100b7e5b
# STAGE 1: Go Builder
FROM golang:1.27-alpine@sha256:d200d2dd76b03a99b52651fd1325aff7dcd35422c35c01bac56571b0507f3deb AS builder
SHELL ["/bin/sh", "-o", "pipefail", "-c"]
RUN apk add --no-cache git
RUN go install -v github.com/projectdiscovery/subfinder/v2/cmd/subfinder@v2.14.0 && \
    go install -v github.com/projectdiscovery/httpx/cmd/httpx@v1.10.0 && \
    go install -v github.com/projectdiscovery/nuclei/v3/cmd/nuclei@v3.11.0

# STAGE 2: uv, used only as a RUN --mount source below, so it is never left in the final image.
# The uv version is pinned in exactly two places: this tag@digest and setup-uv's `version:`
# in .github/workflows/ci.yml. A uv bump changes both in one PR (Dependabot ignores this
# image and never bumps setup-uv's `version:`).
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv

# STAGE 3: Python Runner
FROM python:3.14-slim@sha256:cea0e6040540fb2b965b6e7fb5ffa00871e632eef63719f0ea54bca189ce14a6
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

LABEL org.opencontainers.image.source="https://github.com/glunk-works/bounty-infra" \
      org.opencontainers.image.description="bounty_scanner reconnaissance image: runs subfinder, httpx and nuclei on a per-scan ephemeral VM" \
      org.opencontainers.image.licenses="NOASSERTION"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/sec-ops/bin:${PATH}" \
    NUCLEI_TEMPLATES_DIR="/opt/sec-ops/nuclei-templates" \
    HOME="/opt/sec-ops" \
    PYTHONSAFEPATH=1

WORKDIR /opt/sec-ops
RUN groupadd --gid 10001 sec-ops \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /opt/sec-ops --shell /usr/sbin/nologin sec-ops

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /go/bin/subfinder /opt/sec-ops/bin/subfinder
COPY --from=builder /go/bin/httpx /opt/sec-ops/bin/httpx
COPY --from=builder /go/bin/nuclei /opt/sec-ops/bin/nuclei

# Install the scanner from the committed lock, never from open-ended ranges. The build
# directory and the project environment are root-owned and outside /opt/sec-ops (which the
# chown below hands to sec-ops), so the runtime user cannot rewrite the code it runs.
# uv uses the base image's Python 3.14 and never downloads one. The last step removes uv's
# environment lock file, so nothing under the environment is writable by sec-ops.
COPY pyproject.toml uv.lock .python-version /opt/scanner-build/
COPY bounty_scanner/ /opt/scanner-build/bounty_scanner/
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    cd /opt/scanner-build \
    && UV_PROJECT_ENVIRONMENT=/opt/scanner-venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
       uv sync --locked --no-dev --no-editable --no-cache \
    && rm -f /opt/scanner-venv/.lock

RUN /opt/sec-ops/bin/nuclei -update-templates -ud ${NUCLEI_TEMPLATES_DIR}
RUN chown -R sec-ops:sec-ops /opt/sec-ops
# Strip setuid/setgid bits from every file the layers above added.
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} +
USER 10001:10001

ENTRYPOINT ["/opt/scanner-venv/bin/python", "-m", "bounty_scanner.scanner"]
