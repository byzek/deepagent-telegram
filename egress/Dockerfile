# syntax=docker/dockerfile:1
# One image, two roles: `enforcer` (the only container with a route out) and
# `edge` (publishes the dashboard/SearXNG UI to the host).
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables \
    && rm -rf /var/lib/apt/lists/*

# uv for dependency install (see agent/Dockerfile for the pinning note).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN uv venv /opt/venv

WORKDIR /app
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install -r requirements.txt

RUN useradd --system --no-create-home --uid 10004 egress

COPY entrypoint.sh nft-enforcer.conf nft-edge.conf denyfeed.yaml ./
COPY policy.py enforcer.py edge.py ./

# Starts as root only to load nftables, then drops to `egress` with no
# capabilities (entrypoint.sh).
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["enforcer"]
