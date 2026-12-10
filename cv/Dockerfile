FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EAA_IPC_DIR=/tmp/eaa

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/cv

RUN pip install --no-cache-dir \
    "numpy>=1.24.0" \
    "opencv-python-headless>=4.10,<5" \
    "pydantic>=2.10,<3" \
    "pyyaml>=6.0,<7" \
    "pyzmq>=26,<28"

COPY cv /app/cv

ENTRYPOINT ["python", "-u", "/app/cv/main.py"]
