# EAA Web HMI (`hmi-web`) Setup and Run Guide

Local web HMI for the Edge Agentic Assistant (EAA) PCB inspection conveyor (`CVY001`).

- **Frontend:** React 18, Vite, TypeScript, and Tailwind CSS.
- **Backend:** FastAPI REST and WebSocket gateway on port `8000` by default.
- **Diagnostics:** backend-owned synthetic telemetry at 20 Hz on authenticated `/ws/telemetry`.
- **Optional device simulation:** `simulation/main.py` and `orchestrator/main.py` provide simulated MCU/CV traffic and the EAA control/event pipeline.
- **Database:** shared SQLite WAL database at `orchestrator/data/edge_system.db` by default, containing orchestrator `telemetry_events` and HMI `users`/`sessions` tables.

The Diagnostics simulation runs without the MCU simulator or orchestrator. Its readings are synthetic benchmark values, not measurements from the host, containers, MCU, or sensors.

## Prerequisites

- Python 3.11 or newer (tested on Python 3.13)
- Node.js 18 or newer and npm for the frontend
- Git

For a full local simulation on Debian, install the Python build/venv tools and optional audio runtime libraries:

```bash
sudo apt update
sudo apt install -y python3-venv python3-dev build-essential libportaudio2 libsndfile1 nodejs npm
```

Use a trusted Node.js package source if the Debian package is older than version 18.

## 1. Set Up Python

Run from the repository root (`E:\edge` or `/path/to/edge`). The same root virtual environment can run the HMI, orchestrator, and simulation.

**Windows PowerShell:**

```powershell
cd E:\edge
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell blocks activation scripts, use `\.venv\Scripts\python.exe` and `\.venv\Scripts\pip.exe` directly, or activate from Command Prompt.

**Debian:**

```bash
cd /path/to/edge
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

For HMI-only development, install just the backend runtime dependencies instead of the full EAA stack:

```bash
pip install -r hmi-web/backend/requirements.txt
```

## 2. Start the Full Local Simulation

Skip this section for HMI-only development. For the full local conveyor simulation, use two terminals with the root `.venv` active.

**Terminal 1: simulated MCU and CV publisher, from the repository root:**

```bash
python simulation/main.py
```

**Terminal 2: orchestrator:**

Windows PowerShell:

```powershell
cd E:\edge\orchestrator
python main.py
```

Debian:

```bash
cd /path/to/edge/orchestrator
python main.py
```

The orchestrator initializes the shared database schema at `orchestrator/data/edge_system.db`. Keep both processes running. Defaults use TCP loopback on Windows and the shared `/tmp/eaa` IPC directory on Debian. If overriding `EAA_IPC_DIR`, use the same value in the simulator and orchestrator. The Windows MCU simulator endpoint defaults to `127.0.0.1:5570`; `EAA_TCP_HOST` and `EAA_TCP_PORT` must match in both processes.

## 3. Provision an Operator

Authentication is enabled by default (`hmi-web/config.json` → `auth.enabled`). There is no default password or self-signup.

For a full-stack first run, start the simulation and orchestrator first so the shared SQLite database and `telemetry_events` table exist. Then, from the backend directory, create an operator:

```bash
cd hmi-web/backend
python -m app.auth_cli add-user --username alice --name "Alice"
python -m app.auth_cli list-users
```

The CLI prompts for a password and confirmation. For automated first-run provisioning, set these variables before starting the backend:

- `EAA_HMI_BOOTSTRAP_USER=alice`
- `EAA_HMI_BOOTSTRAP_PASSWORD=<at-least-8-characters>`
- `EAA_HMI_BOOTSTRAP_NAME="Alice"`

Remove the bootstrap variables after the account is created. For **local-only HMI development**, you can bypass login:

Windows PowerShell:

```powershell
$env:EAA_HMI_AUTH_ENABLED = "false"
```

Debian:

```bash
export EAA_HMI_AUTH_ENABLED=false
```

Do not disable authentication on a reachable or production service.

## 4. Start the HMI Backend

With the Python environment active, run from `hmi-web/backend`:

```bash
cd hmi-web/backend
python -m app
```

FastAPI binds to `0.0.0.0:8000` by default. Open it locally at `http://127.0.0.1:8000`. It subscribes to the orchestrator if it is running; the Diagnostics simulation works independently.

## 5. Start the Frontend

Open another terminal, activate the Python environment if needed, and run:

```bash
cd hmi-web/frontend
npm ci
npm run dev
```

Vite serves the HMI at `http://localhost:5173` and proxies `/api/*` and `/ws*` to `http://127.0.0.1:8000`. Sign in with the operator account from step 3. Set `EAA_HMI_BACKEND` before starting Vite to proxy to a different backend URL.

### Production Build

```bash
cd hmi-web/frontend
npm ci
npm run build
```

The build is written to `hmi-web/frontend/dist/` and served by FastAPI at `http://127.0.0.1:8000`; Vite is not needed in this mode.

## Change the Diagnostics Profile

The active hardware profile is selected in code, not in the UI. Edit `ACTIVE_PROFILE` in `hmi-web/backend/app/diagnostics_simulator.py`:

```python
ACTIVE_PROFILE: SimulationProfile = "PI_3B_BASELINE"
```

Use `"UNO_Q_TARGET"` for Arduino UNO Q or `"PI_3B_BASELINE"` for Raspberry Pi 3B. The checked-in value is currently `"PI_3B_BASELINE"`.

The backend reads this constant when FastAPI starts and constructs `DiagnosticsSimulator`. After changing it, stop and restart the backend process/container for the new profile to take effect. Refreshing the browser or restarting Vite is not sufficient. The orchestrator and MCU simulator do not need restarting for this Diagnostics-only setting.

## Tests and Checks

Backend tests:

```bash
cd hmi-web/backend
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Frontend typecheck and production build:

```bash
cd hmi-web/frontend
npm run typecheck
npm run build
```

## Configuration

| Variable | Default | Description |
| :--- | :--- | :--- |
| `EAA_DB_PATH` | `orchestrator/data/edge_system.db` | Shared SQLite WAL database for event history and HMI accounts |
| `EAA_HMI_AUTH_DB` | Same as `EAA_DB_PATH` | Optional auth database override |
| `EAA_HMI_AUTH_ENABLED` | `true` | Require operator login; disable only for local development |
| `EAA_HMI_HOST` | `0.0.0.0` | Backend bind address; use `127.0.0.1` to restrict access to this machine |
| `EAA_HMI_PORT` | `8000` | Backend HTTP/WebSocket port |
| `EAA_HMI_SUB_ENDPOINT` | `tcp://127.0.0.1:5560` on Windows; `ipc:///tmp/eaa/hmi.pub` on Linux | Orchestrator HMI PUB endpoint |
| `EAA_UI_PUSH_ENDPOINT` | `tcp://127.0.0.1:5561` on Windows; `ipc:///tmp/eaa/ui.pull` on Linux | Orchestrator UI command endpoint |
| `EAA_HMI_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Allowed browser origins for API/WebSocket access |
| `EAA_HMI_BACKEND` | `http://127.0.0.1:8000` | Vite proxy target |
| `EAA_IPC_DIR` | System temp `eaa` directory on Windows; `/tmp/eaa` on Linux | Shared local IPC directory |

Environment variables override values in `hmi-web/config.json`. Keep `EAA_DB_PATH` consistent between the HMI and orchestrator when using shared event history and authentication.