# EAA Web HMI (`container-web`)

Offline local Web HMI for the **Edge Agentic Assistant (EAA)** PCB inspection conveyor (`CVY001`).

## Architecture

- **Frontend (`frontend/`)**: React 18 + Vite + TypeScript + Tailwind CSS + bundled `@fontsource/inter` & `@fontsource/ibm-plex-mono` (100% offline, zero external CDN dependencies).
- **Backend (`backend/`)**: FastAPI REST + WebSocket gateway (`app/`):
  - Subscribes to `container-orchestrator` ZeroMQ PUB socket (`hmi.pub`, prefix `hmi.*`: `hmi.telemetry`, `hmi.state`, `hmi.event`, `hmi.inspection`, `hmi.voice`, `hmi.voice_status`, `hmi.diagnostics`, `hmi.frame`, `hmi.snapshot`).
  - Pushes operator commands (`UICommandWire`) to the orchestrator's ZeroMQ PULL socket (`ui.pull`, `ZMQ_IMMEDIATE=1`).
  - Reads the orchestrator's append-only SQLite WAL database (`EAA_DB_PATH`, schema v2) strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`), falling back to the in-memory event ring when `EAA_DB_PATH` is unset.
  - Serves the compiled React SPA (`frontend/dist`) in production so everything runs from one process on port `8000`.

## Running Locally

### 1. Frontend (Build or Dev)
```bash
cd hmi-web/frontend
npm install
npm run build     # builds into frontend/dist (served directly by FastAPI)
# or for hot-reload dev:
npm run dev       # http://127.0.0.1:5173 (proxies /api and /ws -> :8000)
```

### 2. Backend (FastAPI Gateway)
```bash
cd hmi-web/backend
python -m venv .venv
# activate .venv, then:
pip install -r requirements.txt
python -m app     # serves API + built SPA on http://0.0.0.0:8000
```

## Operator Login

The HMI now requires an operator sign-in. Accounts are provisioned by an
administrator; there is no sign-up page and no default password.

```bash
cd hmi-web/backend
python -m app.auth_cli add-user --username alice --name "Alice"
python -m app.auth_cli list-users
```

The first account can also be created from
`EAA_HMI_BOOTSTRAP_USER` / `EAA_HMI_BOOTSTRAP_PASSWORD` on a fresh database.
Credentials and sessions live in a dedicated `hmi_auth.db`, separate from the
orchestrator's read-only `edge_system.db`.

See [docs/AUTHENTICATION.md](docs/AUTHENTICATION.md) for the full before/after,
security model, API reference, and deployment blast zone.

## Key Environment Variables

| Variable | Default (Linux / Windows) | Description |
| :--- | :--- | :--- |
| `EAA_IPC_DIR` | `/tmp/eaa` | Directory for ZeroMQ IPC sockets (`hmi.pub`, `ui.pull`) on Linux |
| `EAA_HMI_SUB_ENDPOINT` | `ipc://<EAA_IPC_DIR>/hmi.pub` / `tcp://127.0.0.1:5560` | Orchestrator HMI PUB endpoint |
| `EAA_UI_PUSH_ENDPOINT` | `ipc://<EAA_IPC_DIR>/ui.pull` / `tcp://127.0.0.1:5561` | Orchestrator UI PULL endpoint |
| `EAA_DB_PATH` | *(unset -> memory fallback)* | Path to orchestrator SQLite WAL database (`edge_system.db`) |
| `EAA_CONFIG_PATH` | `hmi-web/config.json` | Path to master JSON config file (station, stations, interchangeable `sensors`, `speed_limits`, `ipc`, `server`) |
| `EAA_STATION_ID` | `CVY001` | Active conveyor station ID (overrides `config.json`) |
| `EAA_STATIONS` | *(single station)* | Optional comma-separated station list (`ID:Name:Host,...`) |
| `EAA_SENSORS` | `motor_driver:Motor Driver,rotary_encoder:Rotary Encoder,...` | Comma-separated interchangeable sensor pills (`id:Label,...`), overridden live whenever `hmi.telemetry` sends `sensors` |
| `EAA_OPERATOR_NAME` | `Operator` | Fallback operator display name (auth disabled, or before login) |
| `EAA_HMI_AUTH_ENABLED` | `true` | Require operator login; `false` is a break-glass recovery switch |
| `EAA_HMI_AUTH_DB` | `backend/data/hmi_auth.db` | Writable SQLite database for accounts and sessions |
| `EAA_HMI_PBKDF2_ITERATIONS` | `600000` | Password hash cost |
| `EAA_HMI_SESSION_TTL_S` | `86400` | Server-side session lifetime (browser-session cookie still ends on close) |
| `EAA_HMI_COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS |
| `EAA_HMI_BOOTSTRAP_USER` | *(unset)* | One-time first account when the auth DB is empty |
| `EAA_HMI_BOOTSTRAP_PASSWORD` | *(unset)* | One-time password for the bootstrap account |
| `EAA_HMI_BOOTSTRAP_NAME` | username | Display name for the bootstrap account |
| `EAA_HMI_PORT` | `8000` | HTTP/WebSocket listening port |
