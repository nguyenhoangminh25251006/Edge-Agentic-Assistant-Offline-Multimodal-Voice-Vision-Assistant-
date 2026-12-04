FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/orchestrator \
    EAA_IPC_DIR=/tmp/eaa

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libgomp1 \
    libssl3 \
    libzstd1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/orchestrator

RUN pip install --no-cache-dir \
    "pydantic>=2.10,<3" \
    "pyzmq>=26,<28" \
    "aiosqlite>=0.20,<1" \
    "httpx>=0.27,<1" \
    "pyyaml>=6.0,<7"

COPY orchestrator /app/orchestrator
RUN sed -i 's/\r$//' /app/orchestrator/entrypoint.sh \
    && chmod +x /app/orchestrator/entrypoint.sh

ENTRYPOINT ["/app/orchestrator/entrypoint.sh"]
