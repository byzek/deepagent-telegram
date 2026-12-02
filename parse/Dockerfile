# syntax=docker/dockerfile:1
FROM python:3.12-slim AS model

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Weights + remote code are baked in (2.5 GB, own cached layer) so the service
# runs offline: Hugging Face isn't on the egress allowlist.
ARG PARSE_REVISION=ea2e1fe486bea3e7d0d505df9bafa4ad562407a0
RUN uvx --from "huggingface_hub>=1.24" hf download nvidia/Nemotron-3.5-Parse \
        --revision "$PARSE_REVISION" --local-dir /opt/parse35 \
        --exclude "assets/*" --exclude "dflash2/*" --exclude "reference/*" --exclude "tests/*" \
        --exclude ".eval_results/*" --exclude "model-cards/*" \
    && test -s /opt/parse35/model.safetensors \
    && rm -rf /opt/parse35/.cache

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    HF_HUB_OFFLINE=1 \
    HF_HOME=/tmp/hf

RUN uv venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --index-strategy unsafe-best-match \
        --extra-index-url https://download.pytorch.org/whl/cpu -r /tmp/requirements.txt

COPY --from=model /opt/parse35 /opt/parse35

RUN useradd --create-home --uid 10004 parser
COPY parse_server.py /app/parse_server.py

USER parser
WORKDIR /app
CMD ["python", "/app/parse_server.py"]
