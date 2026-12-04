FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EAA_IPC_DIR=/tmp/eaa

WORKDIR /app

RUN pip install --no-cache-dir \
    "pydantic>=2.10,<3" \
    "pyzmq>=26,<28"

COPY orchestrator/bridge /app/orchestrator/bridge
COPY orchestrator/constants /app/orchestrator/constants
COPY orchestrator/contracts.py /app/orchestrator/contracts.py
COPY orchestrator/schemas /app/orchestrator/schemas
COPY simulation /app/simulation

CMD ["python", "-u", "-m", "simulation.main"]
