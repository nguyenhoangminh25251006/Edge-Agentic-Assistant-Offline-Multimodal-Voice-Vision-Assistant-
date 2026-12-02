# Auth Migration Log (`auth-check` -> `finalize-pipeline`)

**Date:** 2026-12-02  
**Target Branch:** `finalize-pipeline` (treated as authoritative/ahead)  
**Source:** `auth-check/hmi-web` (deprecated non-auth divergences discarded)

---

## 1. Migration Policy Applied

- `finalize-pipeline` was treated as the **truth/ahead** baseline.
- Non-auth differences in `auth-check/hmi-web` were **deprecated and excluded**:
  - Kept `hmi-web/backend/app/config.py` auto-discovery of `orchestrator/data/edge_system.db`.
  - Kept `hmi-web/backend/app/ingest.py` (`database_available` tracking, `orchestrator_offline` IDLE reset, `cam.online` notification).
  - Kept `hmi-web/backend/app/logs.py` (SQLite-only read-only query path, no in-memory fallback).
  - Kept `hmi-web/backend/app/main.py` startup seeding of the latest 50 events from SQLite.
  - Kept `confirm`, `cancel`, `mic_on`, `mic_off` actions and `CommandRequest.request_id` in `schemas.py`, `routers/control.py`, and `frontend/src/api/types.ts`.
  - Kept `frontend/src/components/ConfirmModal.tsx` and `frontend/src/pages/LiveOverviewPage.tsx` untouched.
- **Single Shared SQLite Database (`aiosqlite`):**
  - Integrated `users` and `sessions` tables into the single shared `edge_system.db` (`orchestrator/data/edge_system.db` by default, or `EAA_DB_PATH` / `ipc.db_path`).
  - Removed `PRAGMA user_version = 1;` from `AuthStore._SCHEMA` so `AuthStore` never interferes with `orchestrator/db_client/database.py`'s schema migration versioning.

---

## 2. Tasks Completed

### Backend
1. **Copied auth modules & test suite** into `hmi-web/backend/`:
   - `app/auth.py` (`AuthService`, PBKDF2 verification, lockout, session lifecycle, env bootstrap)
   - `app/auth_deps.py` (`require_user`, `UserDep`, `OptionalUserDep`, cookie & WebSocket origin helpers)
   - `app/auth_cli.py` (operator account provisioning CLI)
   - `app/routers/auth.py` (`/api/auth/login`, `/logout`, `/me`, `/context`)
   - `pytest.ini`, `requirements.txt`, `requirements-dev.txt`, `tests/` (`conftest.py`, `test_auth_api.py`, `test_auth_store.py`, `test_auth_ws.py`)
2. **Adapted `app/auth_store.py` for single shared `.db`**:
   - Removed `PRAGMA user_version = 1;` from `_SCHEMA` so `AuthStore` coexists cleanly with `orchestrator/db_client/database.py` in `edge_system.db` (WAL mode, `busy_timeout=5000`, `foreign_keys=ON`).
3. **Updated `hmi-web/config.json` & `app/config.py`**:
   - Added `"auth"` config block (`enabled`, `pbkdf2_iterations`, `session_ttl_s`, `cookie_secure`, `session_cookie`) without a separate `hmi_auth.db`.
   - Configured `Settings.auth_db_path` to resolve to `db_path` (`_DEFAULT_ORCHESTRATOR_DB` / `EAA_DB_PATH`), with `EAA_HMI_AUTH_DB` retained only as an optional test/override hook.
4. **Updated `app/deps.py`, `app/commands.py`, `app/hub.py`, `app/main.py`, `app/schemas.py`**:
   - Added `auth: AuthService` to `Services`.
   - Added optional `operator` kwarg to `CommandPublisher.send(...)`.
   - Added 30s `guard` revalidation and `4401` close handling to `WebSocketHub.serve(...)`.
   - Wired `AuthService.create(cfg)`, `bootstrap_from_env()`, `auth.close()`, CORS `allow_credentials=True`, and `auth.router` into `main.py` while preserving DB event seeding.
   - Added `AuthUserInfo`, `LoginRequest`, `LoginResponse`, `AuthContextInfo` to `schemas.py` while keeping all SLM/voice command actions and `request_id`.
5. **Protected existing routers**:
   - `routers/camera.py`: `require_user` dependency + 30s stream session revalidation.
   - `routers/events.py`: `require_user` dependency.
   - `routers/control.py`: `UserDep` + `operator=user.display_name` (keeping `request_id`).
   - `routers/settings.py`: `UserDep` + `operator=user.display_name` on all endpoints.
   - `routers/system.py`: `UserDep` on `/api/system` & `/api/state`, `origin_allowed` + `websocket_user` + `guard` on `/ws`.
6. **Added shared-DB coexistence test** in `tests/test_auth_store.py`:
   - Verified `AuthStore` and `orchestrator.db_client.database.Database` share one `edge_system.db` WAL file with `telemetry_events`, `users`, and `sessions` tables coexisting cleanly.

### Frontend
7. **Copied auth UI modules** into `hmi-web/frontend/src/`:
   - `store/AuthContext.tsx`
   - `components/RequireAuth.tsx`
   - `pages/LoginPage.tsx`
8. **Merged auth hooks into existing frontend files**:
   - `App.tsx`: wrapped routes with `AuthProvider`, `/login` route, and `RequireAuth`.
   - `components/TopNav.tsx`: displayed `user.display_name` and added logout button.
   - `store/HmiContext.tsx`: dispatched `hmi:unauthorized` on WS close codes `4401`/`4403`.
   - `api/client.ts`: added `credentials: "same-origin"`, 401 `hmi:unauthorized` dispatch, and `authContext`/`login`/`logout`/`me` API methods.
   - `api/types.ts`: added `AuthUser`, `LoginResponse`, `AuthContextInfo` while keeping `connection` WS message and `mic_on`/`mic_off` actions.

---

## 3. Verification Results

- **Backend (`hmi-web/backend`):** `python -m pytest -v` — **28 passed** (including `test_shared_edge_database_coexists_with_orchestrator`).
- **Frontend (`hmi-web/frontend`):** `npx tsc --noEmit` — **0 TypeScript errors**.
