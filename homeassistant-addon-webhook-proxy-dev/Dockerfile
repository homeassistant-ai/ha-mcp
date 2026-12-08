# Webhook Proxy for HA MCP
# Thin proxy — does NOT run an MCP server.
# Points at an existing ha-mcp addon (stable or dev) and exposes it
# via a Home Assistant webhook for remote access.

# PYTHON_BASE lets CI point the runtime base at another registry holding the
# same digest when ECR Public rate-limits the pull; the default is the pin.
ARG PYTHON_BASE=public.ecr.aws/docker/library/python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604
FROM ${PYTHON_BASE}

# The base image ships Debian packages as of its last upstream rebuild, which
# can lag Debian security fixes by weeks; take them at build time (#3333).
# BUILD_VERSION is declared first because every RUN after it takes it as an
# environment variable: a new version misses the layer cache, so a cached
# package set from an earlier build cannot be reused. --error-on=any fails the
# build when an index cannot be fetched instead of upgrading nothing.
ARG BUILD_VERSION
RUN apt-get update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY start.py /
COPY app_options.py /
COPY supervisor_transport.py /
COPY mcp_proxy_dev /opt/mcp_proxy_dev

ARG BUILD_ARCH
LABEL \
    io.hass.name="Nabu Casa - Webhook Proxy for HA MCP (Dev)" \
    io.hass.description="DEV channel — remote access proxy for HA MCP via webhook" \
    io.hass.version="${BUILD_VERSION}" \
    io.hass.type="addon" \
    io.hass.arch="${BUILD_ARCH}"

CMD ["python3", "/start.py"]
