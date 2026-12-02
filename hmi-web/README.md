# EAA Web HMI (`hmi-web`) — Laptop Setup & Run Guide

Local Web HMI for the **Edge Agentic Assistant (EAA)** PCB inspection conveyor (`CVY001`).

- **Frontend (`frontend/`):** React 18 + Vite + TypeScript + Tailwind CSS (100% offline, bundled `@fontsource/inter` and `@fontsource/ibm-plex-mono`).
- **Backend (`backend/`):** FastAPI REST + WebSocket gateway (`app/`) on port `8000`.
- **Database:** Single shared SQLite WAL database (`orchestrator/data/edge_system.db` by default, or `EAA_DB_PATH`), containing `telemetry_events` (read-only by `LogService`) plus `users` and `sessions` (managed by `AuthStore`).

---

## Prerequisites

- **Python** 3.11+ (tested on Python 3.13)
- **Node.js** 18+ and **npm**

---

## 1. Backend Setup (`hmi-web/backend`)

From the repository root (`E:\edge` or `/path/to/edge`):

```bash
cd hmi-web/backend
python -m venv .venv
```

Activate the virtual environment:

- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **Linux / macOS:**
  ```bash
  source .venv/bin/activate
  ```

Install dependencies:

```bash
pip install -r requirements.txt
```

*(Optional, for running backend tests:)*
```bash
pip install -r requirements-dev.txt
```

---

## 2. Provision an Operator Account (Required for Login)

Authentication is enabled by default (`hmi-web/config.json` -> `"auth.enabled": true`), and there is no default password or self-signup.

Create an operator account in the shared `edge_system.db` before logging in:

```bash
cd hmi-web/backend
python -m app.auth_cli add-user --username alice --name "Alice"
python -m app.auth_cli list-users
```

Alternatively, for first-run automation, set one-time bootstrap environment variables before starting the backend:

- `EAA_HMI_BOOTSTRAP_USER=alice`
- `EAA_HMI_BOOTSTRAP_PASSWORD=<min-8-chars>`
- `EAA_HMI_BOOTSTRAP_NAME="Alice"`

> **Local dev break-glass:** To bypass login during local UI development, set `EAA_HMI_AUTH_ENABLED=false`.

---

## 3. Start the Backend

From `hmi-web/backend`:

```bash
python -m app
```

The FastAPI server listens on **`http://0.0.0.0:8000`** (REST API, `/ws` WebSocket, and `frontend/dist` if built).

---

## 4. Frontend Setup & Run (`hmi-web/frontend`)

Open a second terminal from the repository root:

```bash
cd hmi-web/frontend
npm install
```

### Option A: Development Server (Hot Reload)

```bash
npm run dev
```

- Opens on **`http://localhost:5173`** (or `http://127.0.0.1:5173`).
- Vite automatically proxies `/api/*` and `/ws` to `http://127.0.0.1:8000` (override with `EAA_HMI_BACKEND`).

The Diagnostics page receives synchronized synthetic telemetry at 20 Hz over the authenticated `/ws/telemetry` socket. The simulator defaults to the Arduino UNO Q; change `ACTIVE_PROFILE` in `backend/app/diagnostics_simulator.py` to select another code-defined profile. These are simulation values, not measurements from the host, containers, MCU, or sensors; the existing `/ws` stream continues to carry live orchestrator data separately.

### Option B: Production Build (Single Process on Port `8000`)

```bash
npm run build
```

This outputs static assets to `hmi-web/frontend/dist/`, which the FastAPI backend (`python -m app`) serves directly at **`http://localhost:8000`**.

---

## 5. Optional: Connect the Orchestrator

The HMI backend can start standalone, but live telemetry, FSM state updates, and command execution require the orchestrator. For a local Windows demo, start the simulator first in a terminal from the repository root:

```bash
python simulation/main.py
```

Then start the orchestrator in a second terminal:

```bash
cd orchestrator
python main.py
```

On Windows, the simulator serves the MCU bridge at `127.0.0.1:5570`; override it with `EAA_TCP_HOST` and `EAA_TCP_PORT` in both terminals. The HMI connects via TCP ZeroMQ defaults (`tcp://127.0.0.1:5560` for `hmi.pub` and `tcp://127.0.0.1:5561` for `ui.pull`).

---

## 6. Verification & Tests

### Backend Tests
```bash
cd hmi-web/backend
python -m pytest -v
```

### Frontend Typecheck
```bash
cd hmi-web/frontend
npm run typecheck
```

---

## Key Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `EAA_DB_PATH` | `orchestrator/data/edge_system.db` | Shared SQLite WAL database (`telemetry_events`, `users`, `sessions`) |
| `EAA_HMI_AUTH_DB` | *(same as `EAA_DB_PATH`)* | Optional override for auth tables (mainly for isolated tests) |
| `EAA_HMI_AUTH_ENABLED` | `true` | Require operator login (`false` disables auth for local recovery/dev) |
| `EAA_HMI_PORT` | `8000` | Backend HTTP/WebSocket listening port |
| `EAA_HMI_SUB_ENDPOINT` | `tcp://127.0.0.1:5560` (Win) / `ipc:///tmp/eaa/hmi.pub` (Linux) | Orchestrator ZMQ PUB endpoint |
| `EAA_UI_PUSH_ENDPOINT` | `tcp://127.0.0.1:5561` (Win) / `ipc:///tmp/eaa/ui.pull` (Linux) | Orchestrator ZMQ PULL endpoint |
| `EAA_HMI_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Allowed CORS origins for Vite dev server |
| `EAA_HMI_BACKEND` | `http://127.0.0.1:8000` | Backend target used by Vite dev proxy |
