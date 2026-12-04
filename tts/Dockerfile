FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EAA_IPC_DIR=/tmp/eaa

RUN apt-get update && apt-get install -y --no-install-recommends \
    libasound2-plugins \
    libportaudio2 \
    libpulse0 \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/tts

RUN pip install --no-cache-dir \
    "numpy>=1.24.0" \
    "piper-tts>=1.2.0" \
    "pydantic>=2.10,<3" \
    "pyzmq>=26,<28" \
    "sounddevice>=0.4.6"

COPY tts /app/tts

ENTRYPOINT ["/bin/sh", "-c", "if [ -n \"${PULSE_SERVER:-}\" ]; then printf 'pcm.!default { type pulse }\\nctl.!default { type pulse }\\n' > /etc/asound.conf; fi; exec python -u /app/tts/main.py \"$@\"", "--"]
