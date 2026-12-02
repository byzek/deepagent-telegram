# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# A few commonly useful CLIs for the agent to work with. Add more as needed,
# then rebuild. Kept intentionally small.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git curl ca-certificates jq \
    && rm -rf /var/lib/apt/lists/*

# 1Password CLI + SMB client for smb_save.py (save_to_share).
ARG OP_VERSION=2.30.0
ARG TARGETARCH=amd64
RUN curl -fsSL -o /tmp/op.zip \
        "https://cache.agilebits.com/dist/1P/op2/pkg/v${OP_VERSION}/op_linux_${TARGETARCH}_v${OP_VERSION}.zip" \
    && python -m zipfile -e /tmp/op.zip /tmp/op \
    && install -m 0755 /tmp/op/op /usr/local/bin/op \
    && rm -rf /tmp/op /tmp/op.zip
RUN pip install --no-cache-dir "smbprotocol>=1.15,<2"

# Unprivileged user; own /workspace so the (initially empty) volume inherits
# writable ownership on first mount.
RUN useradd --create-home --uid 10002 sandboxer \
    && mkdir -p /workspace \
    && chown sandboxer:sandboxer /workspace

COPY exec_server.py smb_save.py /app/

USER sandboxer
WORKDIR /workspace

CMD ["python", "/app/exec_server.py"]
