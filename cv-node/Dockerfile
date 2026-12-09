FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY cv-node/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY cv-node /app/cv-node
WORKDIR /app/cv-node

ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "cv_node"]
