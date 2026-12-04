FROM node:20-bookworm-slim AS frontend-builder

WORKDIR /build
COPY hmi-web/frontend/package.json hmi-web/frontend/package-lock.json ./
RUN npm ci
COPY hmi-web/frontend ./
RUN npm run build

FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EAA_IPC_DIR=/tmp/eaa

WORKDIR /app/hmi-web/backend

COPY hmi-web/backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY hmi-web/config.json /app/hmi-web/config.json
COPY hmi-web/backend /app/hmi-web/backend
COPY --from=frontend-builder /build/dist /app/hmi-web/frontend/dist

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
