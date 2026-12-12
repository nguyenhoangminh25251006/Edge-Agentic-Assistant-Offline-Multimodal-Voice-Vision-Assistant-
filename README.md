# Edge Agentic Assistant

Edge Agentic Assistant (EAA) is an offline-first, multimodal control and monitoring system for an inspection conveyor. It combines voice commands, a browser-based human-machine interface (HMI), computer-vision inspection, telemetry, and a controller bridge. The application services communicate locally through ZeroMQ and a shared IPC directory; the HMI and orchestrator use SQLite for persisted state and event history.

> **Safety notice:** This repository is a software project, not a certified industrial safety system. Test with the simulator before connecting hardware. Do not rely on this software as the sole means of emergency stopping or personnel protection.

## Capabilities

- **Voice control:** captures audio, detects speech with voice-activity detection, transcribes locally with Vosk, and maps recognized speech to structured intents.
- **Text-to-speech:** synthesizes local speech with Piper, handles prioritized playback, and streams playback status/audio to the HMI.
- **Control and orchestration:** routes events, applies a finite-state machine and safety invariants, bridges commands and telemetry to an MCU, and stores selected events in SQLite.
- **Computer vision:** ingests camera frames, performs model-backed detection when configured, extracts inspection events, and publishes results and evidence.
- **HMI:** a React interface served by a FastAPI backend for monitoring, operator commands, inspection results, settings, diagnostics, and event history.
- **Simulation:** a simulated MCU and sensor/CV event source for development without conveyor hardware.

The local SLM pipeline is optional. When enabled and its llama-server binary and model are available, it supports the orchestrator's local language-model functions; otherwise the orchestrator can run without the local server.

## Architecture

```text
Browser HMI ── HTTP/WebSocket ──> FastAPI gateway ── ZeroMQ ──┐
                                                              │
Microphone ──> STT (Vosk/VAD) ── ZeroMQ ──────────────────────┤
                                                              v
Camera ──> CV service ── ZeroMQ ──> Orchestrator ── MCU bridge/socket
                                      │                       ^
                                      ├──> TTS (Piper)        │
                                      ├──> SQLite             │
                                      └──> Local SLM     Simulator or MCU
```

Services exchange messages under the shared `EAA_IPC_DIR` (default `/tmp/eaa` in containers). The base Compose configuration uses a Unix socket for the MCU bridge. The simulation overlay adds a simulated MCU, sensor publisher, and inspection-event publisher.

## Repository layout

| Path | Purpose |
| --- | --- |
| `orchestrator/` | Event routing, control state machine, safety arbiter, MCU bridge, persistence, HMI publishing, and optional SLM pipeline |
| `stt/` | Audio capture/ingress, VAD, offline Vosk transcription, intent parsing, and event publishing |
| `tts/` | Piper synthesis, prioritized audio playback, and browser playback/status publishing |
| `cv/` | Camera ingestion, model manifest and inference, detection processing, event extraction, and evidence |
| `hmi-web/backend/` | FastAPI gateway, authentication, API/WebSocket endpoints, and event/settings services |
| `hmi-web/frontend/` | React/TypeScript HMI, built into static assets served by the backend |
| `simulation/` | Simulated MCU, sensor data, and synthetic PCB inspection events |
| `docker-compose.yml` | Main multi-container deployment |
| `docker-compose.pi3b-sim.yml` | Resource-limited simulation overlay with Raspberry Pi 3B-style limits |
| `volumes/data/` | Persistent runtime database and CV evidence data |
| `volumes/model_weights/` | Local model assets; ignored by Git and must be supplied separately |

## Requirements

- Docker Engine with the Docker Compose plugin for the containerized deployment.
- Python 3.12 for local development and tests.
- Node.js 20 and npm for frontend development/building.
- Local model assets for voice and model-backed CV/SLM features (see [Model assets](#model-assets)).
- For live audio/camera use, compatible host devices and appropriate container device/audio configuration.

## Run with Docker Compose

From the repository root:

```sh
docker compose up --build -d
docker compose ps
docker compose logs -f
```

Open [http://localhost:8000](http://localhost:8000). The API documentation is available at [http://localhost:8000/docs](http://localhost:8000/docs). The published host port defaults to `8000`; override it with `EAA_HMI_PORT`, for example `EAA_HMI_PORT=8080 docker compose up --build -d`.

The HMI has authentication enabled by default and does not provide public sign-up. Provision an operator account from the running backend container:

```sh
docker compose exec -it container-web \
  python -m app.auth_cli add-user --username operator --name "Operator"
```

The command prompts for a password. Other account-management commands are available through `python -m app.auth_cli --help` inside `container-web`.

To stop the services:

```sh
docker compose down
```

Runtime SQLite data is stored under `volumes/data/`. Docker Compose does not download the model files; see the next section before expecting voice, CV inference, or SLM features to work. The base Compose file also does not grant camera or audio-device access automatically.

### Simulation mode

The overlay adds `container-sim` and constrains resources to approximate a Raspberry Pi 3B:

```sh
docker compose \
  -f docker-compose.yml \
  -f docker-compose.pi3b-sim.yml \
  up --build
```

The overlay currently references `/dev/sdd` for block-I/O throttling and `/mnt/wslg/PulseServer` for audio. Adjust those host-specific paths (or remove the corresponding limits/mounts) for your machine. It is a development simulator, not a hardware or safety certification environment.

## Model assets

Model weights are excluded from Git by `.gitignore`. Place compatible files under `volumes/model_weights/` or set the corresponding environment variable in your runtime configuration.

| Feature | Default expected asset |
| --- | --- |
| STT | `volumes/model_weights/stt/vosk-model-small-en-us-0.15/` (Vosk model directory) |
| TTS | `volumes/model_weights/tts/en_US-lessac-low.onnx` and `en_US-lessac-low.onnx.json` |
| CV | `volumes/model_weights/cv/best.onnx` (as referenced by `cv/model_manifest.yaml`) |
| SLM | `volumes/model_weights/slm/Qwen3-0.6B-L20-Q3v2kdL20Fs1v32k.Q4_K_M-himx-o4.gguf` |

The SLM also needs a compatible `llama-server` binary. The Compose file mounts the host directory selected by `LLAMA_BIN_DIR` (default `/home/admin_mike/bin/llama/llama-b12894`) at `/opt/llama`; the orchestrator entrypoint expects `/opt/llama/llama-server` unless `EAA_LLAMA_BIN` is set. To run without the SLM, set `EAA_SLM_ENABLED=0` in the environment used by Docker Compose.

Useful configuration variables include:

| Variable | Purpose | Default |
| --- | --- | --- |
| `EAA_HMI_PORT` | Host port for the HMI | `8000` |
| `EAA_LOG_LEVEL` | Service log level | `INFO` |
| `EAA_TRANSPORT_PROFILE` | Orchestrator MCU transport profile | `socket` in Compose |
| `EAA_SOCKET_PATH` | MCU Unix socket path inside the shared IPC directory | `/tmp/eaa/mcu.sock` |
| `EAA_CV_CAPTURE_SOURCE` | CV capture source | `uvc` |
| `EAA_CV_UVC_DEVICE` | Camera device path | `/dev/video0` |
| `EAA_CV_MODEL_MANIFEST` | Optional CV model-manifest override | unset |
| `EAA_SLM_ENABLED` | Enable the local SLM startup attempt | `1` |
| `EAA_SLM_MODEL_PATH` | SLM GGUF model path inside the orchestrator container | As listed above |
| `EAA_SLM_CTX_SIZE` / `EAA_SLM_THREADS` | Local llama-server context size and thread count | `2048` / `4` |
| `LLAMA_BIN_DIR` | Host directory mounted for the llama-server executable | `/home/admin_mike/bin/llama/llama-b12894` |

Docker Compose reads interpolation values from the shell or a root `.env` file. Variables needed inside a container must also be passed through that service's `environment` section.

## Local development

Create a Python environment and install the shared dependencies:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Install the frontend dependencies and run the development server:

```sh
cd hmi-web/frontend
npm ci
npm run dev
```

Build and type-check the frontend with:

```sh
npm run build
npm run typecheck
```

The FastAPI backend can be run from its directory after installing its requirements:

```sh
cd hmi-web/backend
python -m pip install -r requirements-dev.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

For local audio and model-backed service runs, install the needed system audio libraries/devices and provide the model paths described above. Some components expect a peer service on the shared IPC endpoints; the Compose deployment is the simplest way to start the full service set.

## Tests

Install the root development dependencies from `requirements.txt`, then run the Python test suites:

```sh
python -m pytest orchestrator/tests stt/tests tts/tests cv/tests hmi-web/backend/tests
```

Run the frontend checks from `hmi-web/frontend`:

```sh
npm run typecheck
npm run build
```

## Security and deployment notes

- Keep the HMI on a trusted local network. Configure secure cookies and a TLS-terminating reverse proxy before deploying beyond a local development environment.
- Provision strong operator credentials; do not commit passwords, model weights, or production secrets.
- Verify MCU transport paths, command limits, emergency-stop behavior, and hardware interlocks on the target device before operation.
- The default camera/audio settings assume local hardware; container device permissions and host audio routing are platform-specific.
- Cloud telemetry and remote updates are disabled/deferred in the checked-in HMI configuration.
