# HMI Authentication — Feature Notes, Before/After, and Blast Zone

This document describes the operator login added to `hmi-web` and the exact
difference from the previous behavior. It is intentionally operational: read it
before deploying, changing the auth DB path, or troubleshooting a lockout.

---

## 1. Summary

The HMI now requires an operator to sign in before it will serve the UI, REST
API, WebSocket stream, camera stream, or event logs. Accounts are **pre-provisioned
by an administrator**; there is no sign-up, no self-service registration, and no
default password. Credentials are stored as salted PBKDF2 hashes in a dedicated
SQLite database owned by the HMI, not in the orchestrator's read-only event DB.

- Auth DB: `backend/data/hmi_auth.db` by default (or `EAA_HMI_AUTH_DB`).
- Login: username + password, validated in the backend.
- Session: browser-session cookie (`eaa_hmi_session`), `HttpOnly`, `SameSite=Lax`,
  no `Max-Age`/`Expires`; server-side cap of 24 hours.
- Break-glass: `EAA_HMI_AUTH_ENABLED=false` disables the gate for recovery and
  logs a loud warning on every start.

---

## 2. Before vs after

### 2.1 Access control

| Area | Before | After |
| :--- | :--- | :--- |
| SPA (`/`, `/logs`, `/diagnostics`, `/settings`) | Anyone who reached port 8000 | Login page until a valid session exists |
| `GET /api/system`, `/api/state` | Public | 401 without a valid session |
| `GET /api/logs`, `/api/logs/export.csv`, snapshots | Public | 401 without a valid session |
| `GET /api/camera/status`, `/snapshot.jpg`, `/stream.mjpg` | Public | 401 at start; stream revalidated every 30 s |
| `POST /api/commands` | Public | 401 without a valid session |
| `GET/PUT /api/settings`, update/cloud actions | Public | 401 without a valid session |
| `GET /api/health` | Public | Still public (monitoring probe) |
| `GET /ws` | Public | Cookie required; `4401` close when missing/expired/revoked |
| `GET /api/auth/context` | Did not exist | Public, exposes station id/name + whether accounts exist |
| `POST /api/auth/login`, `/logout`, `GET /api/auth/me` | Did not exist | New auth endpoints |

### 2.2 Operator identity

| Area | Before | After |
| :--- | :--- | :--- |
| `SystemInfo.operator` | `config.json` `operator` / `EAA_OPERATOR_NAME` | Logged-in user's `display_name`; falls back to the old value only when auth is disabled |
| `TopNav` name | `system.operator` | `AuthContext` user display name (same source as the backend session) |
| `UICommandWire.parameters.operator` | Fixed configured operator name | Logged-in user's `display_name` |
| Local HMI event description | No identity | Still no separate identity field; command attribution travels in `parameters.operator` |

The `UICommandWire` **shape is unchanged**: `{"action": str, "parameters": {...}}`.
Only the value of the existing `operator` key changes. The orchestrator's
`EventRouter` and `continuous_pipeline` require no changes.

### 2.3 Credentials and persistence

| Area | Before | After |
| :--- | :--- | :--- |
| Credentials | None (the HMI trusted the network) | `users` table in `hmi_auth.db` |
| Password storage | N/A | `pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>` |
| Session storage | N/A | `sessions` table; only SHA-256 of the cookie token is stored |
| Provisioning | N/A | Admin CLI `python -m app.auth_cli ...` or one-time bootstrap env vars |
| Event DB (`edge_system.db`) | Opened read-only by the HMI | **Unchanged**; still opened read-only and never written by auth |
| Backup | Event DB only | Event DB + `hmi_auth.db` (accounts/sessions) |

### 2.4 Frontend behavior

| Area | Before | After |
| :--- | :--- | :--- |
| App bootstrap | `HmiProvider` immediately fetched `/api/system` and opened `/ws` | `AuthProvider` resolves `/api/auth/me`; `HmiProvider` mounts only after authentication |
| Routing | Direct to `/` | `/login` when anonymous; `RequireAuth` preserves the intended path |
| User chip | Static icon + configured name | Session name + logout button |
| Session expiry | N/A | 401 or WS `4401` clears auth and returns to `/login` |
| Logout | N/A | Revokes the server session and clears the cookie |

---

## 3. Architecture and data flow

```
Browser
  │  GET /api/auth/context          (public: station name, accounts_configured)
  │  POST /api/auth/login {u,p}     (public)
  ▼
FastAPI gateway
  │  AuthService.authenticate()
  │    ├─ AuthStore.get_user_by_username()
  │    ├─ PBKDF2 verify (asyncio.to_thread)
  │    ├─ lockout / disabled checks
  │    └─ AuthStore.record_success()
  │  AuthStore.create_session()
  │    └─ insert SHA-256(token) + expiry
  │  Set-Cookie: eaa_hmi_session=<raw token>; HttpOnly; SameSite=Lax
  ▼
Browser authenticated
  │  GET /api/system, /api/logs, ...   (require_user dependency)
  │  WS /ws                           (cookie + Origin check, 30 s guard)
  │  GET /api/camera/stream.mjpg      (cookie + 30 s revalidation)
  ▼
HMI UI
```

The HMI never writes `edge_system.db`. `hmi_auth.db` is the only new writable
database. The two databases have different lifecycles:

- `edge_system.db` — orchestrator-owned telemetry/audit log, opened `mode=ro`.
- `hmi_auth.db` — HMI-owned accounts and sessions, opened read-write.

---

## 4. Auth database schema

`hmi_auth.db` uses WAL mode and `user_version = 1`.

```sql
CREATE TABLE users (
    id              INTEGER PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name    TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    disabled        INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
    locked_until    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    last_login_at   REAL
);

CREATE TABLE sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL,
    last_seen_at REAL NOT NULL
);
```

Important properties:

- `username` is case-insensitive; `display_name` is what the UI shows.
- The password hash embeds its algorithm, iteration count, and random salt so
  iteration counts can be raised later. A successful login with an older hash
  transparently rehashes it.
- Session tokens are 32 random bytes (URL-safe). The raw token exists only in
  the cookie; the database stores its SHA-256 digest.
- Failed attempts and lockout deadlines survive restarts.
- Password reset and disable delete the user's sessions.

---

## 5. Public API changes

### 5.1 New endpoints

| Method | Path | Auth | Request | Response |
| :--- | :--- | :--- | :--- | :--- |
| `POST` | `/api/auth/login` | public | `{"username": "...", "password": "..."}` | `{"user": {"username", "display_name"}}` + `Set-Cookie` |
| `POST` | `/api/auth/logout` | cookie optional | none | `{"ok": true}`, clears cookie, revokes session |
| `GET` | `/api/auth/me` | cookie | none | `{"username", "display_name"}` or 401 |
| `GET` | `/api/auth/context` | public | none | `{"station_id", "station_name", "auth_enabled", "accounts_configured"}` |

Status behavior:

- `200` — success.
- `401` — invalid credentials, disabled account, missing/expired session.
  Login failures use a generic message; unknown user, wrong password, and
  disabled account are indistinguishable.
- `429` — account locked after 5 consecutive failures; `Retry-After` header.
- `503` — auth is enabled but no accounts exist (provisioning required).
- `400` — auth is disabled (`EAA_HMI_AUTH_ENABLED=false`) and login was attempted.

### 5.2 Changed semantics (same shapes)

- `GET /api/system` → `operator` is the session user's display name.
- `UICommandWire.parameters.operator` → session user's display name.
- `GET /ws` → `4401` close when unauthenticated/expired/revoked; `4403` for a
  disallowed `Origin`.

No other request/response schema changed.

---

## 6. Configuration

### 6.1 `config.json`

```json
"auth": {
  "enabled": true,
  "db_path": null,
  "pbkdf2_iterations": 600000,
  "session_ttl_s": 86400,
  "cookie_secure": false,
  "session_cookie": "eaa_hmi_session"
}
```

### 6.2 Environment variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `EAA_HMI_AUTH_ENABLED` | `true` | Master switch. `false` is break-glass. |
| `EAA_HMI_AUTH_DB` | `backend/data/hmi_auth.db` | Auth SQLite path; must be writable by the service user. |
| `EAA_HMI_PBKDF2_ITERATIONS` | `600000` | Password hash cost. Lower only for tests. |
| `EAA_HMI_SESSION_TTL_S` | `86400` | Server-side session cap in seconds. |
| `EAA_HMI_COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS (reverse proxy/TLS). |
| `EAA_HMI_SESSION_COOKIE` | `eaa_hmi_session` | Cookie name. |
| `EAA_HMI_BOOTSTRAP_USER` | unset | One-time first account when `users` is empty. |
| `EAA_HMI_BOOTSTRAP_PASSWORD` | unset | One-time password; remove after first start. |
| `EAA_HMI_BOOTSTRAP_NAME` | username | Display name for the bootstrap account. |

Existing variables (`EAA_DB_PATH`, `EAA_IPC_DIR`, `EAA_HMI_PORT`, station/sensor
variables) are unchanged.

---

## 7. Provisioning

### 7.1 First account (choose one)

Bootstrap env (convenient for a fresh device):

```bash
EAA_HMI_BOOTSTRAP_USER=alice \
EAA_HMI_BOOTSTRAP_PASSWORD='change-me-now' \
EAA_HMI_BOOTSTRAP_NAME='Alice' \
python -m app
# then remove the EAA_HMI_BOOTSTRAP_* variables and restart
```

CLI (preferred for normal administration):

```bash
cd hmi-web/backend
python -m app.auth_cli add-user --username alice --name "Alice"
```

### 7.2 Other commands

```bash
python -m app.auth_cli list-users
python -m app.auth_cli reset-password --username alice   # revokes sessions
python -m app.auth_cli disable-user --username alice     # revokes sessions
python -m app.auth_cli enable-user --username alice
```

Passwords are read with `getpass`; they are never echoed or logged. Minimum
length is 8 characters. A numeric PIN is valid as a password if it meets that
minimum.

---

## 8. Security behavior

### 8.1 Passwords

- PBKDF2-HMAC-SHA256, 600,000 iterations by default, 16-byte random salt,
  32-byte derived key.
- Verification uses `hmac.compare_digest`.
- Hashing runs in `asyncio.to_thread`, so a login does not block telemetry or
  WebSocket fan-out.

### 8.2 Sessions

- 32 random bytes from `secrets.token_urlsafe(32)`.
- Cookie has no `Max-Age`/`Expires`, so it is a browser-session cookie.
- Server TTL (24 h) bounds orphaned sessions even if the browser restores them.
- `HttpOnly` prevents JavaScript access.
- `SameSite=Lax` blocks cross-site POST cookies; all mutations are POST/PUT JSON.
- `Secure` is off by default because the device currently serves plain HTTP.
  Set `EAA_HMI_COOKIE_SECURE=true` behind TLS.
- Logout and password reset/disable revoke sessions. WebSocket and MJPEG streams
  revalidate at most 30 seconds later.

### 8.3 Lockout

- 5 consecutive failures → 60-second lock.
- Successful login resets the counter.
- Lockout is per account and persisted in SQLite.
- Unknown usernames still pay the PBKDF2 cost, reducing timing differences.

### 8.4 WebSocket origin check

The `/ws` handshake validates the cookie and, when a browser sends `Origin`,
requires it to match the request host or one of `EAA_HMI_CORS_ORIGINS`. This
blocks cross-site WebSocket hijacking in addition to the cookie policy.

### 8.5 What this is not

This is local-panel authentication, not an internet-facing identity system. It
does **not** provide:

- Multi-factor authentication.
- Roles or per-action permissions.
- SSO/LDAP.
- A login audit trail in the event database.
- A password-reset UI or self-service account recovery.
- CSRF tokens (SameSite=Lax + JSON-only mutations is the current control).
- Protection against a compromised local OS account or physical access.

If the HMI is exposed beyond the trusted shop-floor network, put it behind TLS
and set `EAA_HMI_COOKIE_SECURE=true`; consider a reverse proxy with its own
access controls.

---

## 9. Blast zone

### 9.1 What changes in the repository

Backend:

- `app/config.py` — auth settings and env parsing.
- `app/auth_store.py` — new SQLite store, hashing, sessions.
- `app/auth.py` — new auth policy/service.
- `app/auth_deps.py` — new FastAPI dependencies/cookie helpers.
- `app/auth_cli.py` — new provisioning CLI.
- `app/routers/auth.py` — new login/logout/me/context endpoints.
- `app/deps.py` — `Services.auth`.
- `app/main.py` — service lifecycle, auth router, CORS credentials.
- `app/schemas.py` — auth models.
- `app/commands.py` — optional `operator` parameter.
- `app/routers/control.py`, `settings.py`, `events.py`, `camera.py`, `system.py`,
  `hub.py` — protection, identity propagation, stream revalidation.
- `requirements-dev.txt`, `pytest.ini`, `tests/` — test infrastructure.

Frontend:

- `src/store/AuthContext.tsx` — new auth state.
- `src/components/RequireAuth.tsx` — route gate.
- `src/pages/LoginPage.tsx` — new login screen.
- `src/App.tsx` — auth provider and routes.
- `src/components/TopNav.tsx` — session name + logout.
- `src/store/HmiContext.tsx` — handle `4401` WebSocket closure.
- `src/api/client.ts`, `src/api/types.ts` — auth calls and 401 handling.

Config/docs:

- `config.json` — `auth` block.
- `README.md` — auth env/provisioning summary.
- `docs/AUTHENTICATION.md` — this file.

### 9.2 What is explicitly untouched

- `eaa-pr-worktree` / `edge_system.db` schema, writes, migrations, retention.
- Orchestrator `EventRouter`, `UICommandWire` shape, telemetry, FSM, safety
  arbiter, MCU bridge, camera/voice pipelines.
- The HMI's read-only SQLite connection (`mode=ro`, `query_only=ON`).
- Station/sensor/speed-limit configuration.
- `ui.pull` / `hmi.pub` endpoints and ZeroMQ framing.
- Existing event log, diagnostics, settings, and command response shapes
  (other than the two identity values listed in §5.2).

### 9.3 Operational blast radius

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| Auth enabled with no accounts | Nobody can use the HMI; login returns 503 | Provision before enabling; bootstrap env; break-glass |
| Auth DB path not writable | Startup fails closed | Set `EAA_HMI_AUTH_DB` to `/var/lib/eaa/hmi_auth.db`; ensure service user ownership |
| Auth DB lost | Accounts/sessions lost; event data unaffected | Back up `hmi_auth.db` separately |
| Forgotten password | No access to a given account | CLI `reset-password`; admin/OS access required |
| Cookie not sent | Login appears to succeed then requests 401 | Check `SameSite`, HTTPS/`Secure`, reverse-proxy host, CORS credentials |
| Plain HTTP | Cookie not encrypted in transit | Keep on trusted LAN; terminate TLS and set `EAA_HMI_COOKIE_SECURE=true` |
| Session expiry during a long shift | Re-login required after 24 h | Tune `EAA_HMI_SESSION_TTL_S`; browser-close behavior still primary |
| Brute force | Account locked for 60 s | Lockout; monitor logs; reset via CLI |
| Password reset/disable | All user sessions revoked | Expected; the operator must log in again |
| Logout | WS closed, other tabs redirected within one API call | Expected |
| PBKDF2 cost on slow edge CPU | Login takes longer; telemetry unaffected | Tune `EAA_HMI_PBKDF2_ITERATIONS`; do not lower below a safe baseline in production |
| Auth DB file permissions | Hashes/session digests readable by other local users | `chmod 600`, restrict parent directory, service user only |

### 9.4 Failure and recovery matrix

| Situation | HTTP/WS result | Recovery |
| :--- | :--- | :--- |
| No accounts | Login `503`; context shows `accounts_configured=false` | CLI/bootstrap |
| Wrong password | `401` generic | Retry |
| 5 failures | `429` + `Retry-After` | Wait 60 s or reset via CLI |
| Disabled account | `401` generic | `enable-user` |
| Expired/revoked session | REST `401`; WS `4401`; MJPEG ends | Log in again |
| Auth DB corrupt/unopenable | App startup fails | Restore backup; or `EAA_HMI_AUTH_ENABLED=false` for break-glass |
| Auth disabled | All API/WS open as configured operator | Re-enable after fixing |
| Bad WS Origin | WS `4403` | Check host/proxy/CORS config |

---

## 10. Rollout and rollback

Recommended order:

1. Deploy code with `EAA_HMI_AUTH_ENABLED=false` if you need zero downtime; the
   gate is bypassed and the previous behavior is preserved.
2. Create the auth DB directory and set permissions.
3. Provision the first account with the CLI or bootstrap env.
4. Set `EAA_HMI_AUTH_ENABLED=true` and restart.
5. Verify login, logout, a command, event logs, camera, and settings.
6. Remove bootstrap env vars.

Rollback:

- Immediate: set `EAA_HMI_AUTH_ENABLED=false` and restart. No schema migration
  or event-data change is involved.
- Full: revert this commit. The `hmi_auth.db` file can remain; it is ignored by
  the old code and contains no event data.

---

## 11. Verification

Backend:

```bash
cd hmi-web/backend
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Frontend:

```bash
cd hmi-web/frontend
npm install
npm run typecheck
npm run build
```

Manual acceptance:

1. With no session: `/api/system`, `/api/logs`, `/api/settings`, `/api/commands`
   return 401; `/api/health` returns 200; `/ws` closes 4401.
2. Login with a provisioned account: cookie is `HttpOnly; SameSite=Lax` and has
   no `Expires`/`Max-Age`; the UI loads.
3. TopNav shows the account display name; a command's
   `parameters.operator` matches it.
4. Reload preserves the session; closing the browser requires login again.
5. Logout returns to `/login`; the old cookie cannot access `/api/system`.
6. Five bad passwords produce `429` on the next attempt.
7. `EAA_HMI_AUTH_ENABLED=false` bypasses the gate and logs a warning.

---

## 12. File inventory

New backend files:

- `backend/app/auth_store.py`
- `backend/app/auth.py`
- `backend/app/auth_deps.py`
- `backend/app/auth_cli.py`
- `backend/app/routers/auth.py`
- `backend/tests/conftest.py`
- `backend/tests/test_auth_store.py`
- `backend/tests/test_auth_api.py`
- `backend/tests/test_auth_ws.py`
- `backend/requirements-dev.txt`
- `backend/pytest.ini`

New frontend files:

- `frontend/src/store/AuthContext.tsx`
- `frontend/src/components/RequireAuth.tsx`
- `frontend/src/pages/LoginPage.tsx`

New docs:

- `docs/AUTHENTICATION.md` (this file)
