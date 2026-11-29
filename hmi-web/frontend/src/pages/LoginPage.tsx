import { type FormEvent, useEffect, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { AlertTriangle, LockKeyhole, LogIn, ShieldCheck, User } from "lucide-react";
import { ApiError, api } from "../api/client";
import type { AuthContextInfo } from "../api/types";
import { useAuth } from "../store/AuthContext";

interface LoginLocationState {
  from?: { pathname?: string; search?: string };
}

export function LoginPage() {
  const { status, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const state = location.state as LoginLocationState | null;
  const from = `${state?.from?.pathname ?? "/"}${state?.from?.search ?? ""}`;

  const [context, setContext] = useState<AuthContextInfo | null>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    api
      .authContext()
      .then((data) => !cancelled && setContext(data))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  if (status === "loading") {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#0d253f] font-mono text-xs text-slate-300">
        Checking operator session...
      </div>
    );
  }

  if (status === "authenticated") {
    return <Navigate to={from} replace />;
  }

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(username.trim(), password);
      navigate(from, { replace: true });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Unable to reach the HMI gateway");
    } finally {
      setBusy(false);
    }
  }

  const accountsConfigured = context?.accounts_configured ?? true;

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#0d253f] px-4 py-8">
      <div className="w-full max-w-[430px]">
        <div className="mb-6 text-center text-white">
          <div className="mb-2 inline-flex h-11 w-11 items-center justify-center rounded-[3px] border border-[#284566] bg-[#153558]">
            <ShieldCheck className="h-6 w-6 text-emerald-400" />
          </div>
          <h1 className="text-lg font-bold tracking-tight">EAA HMI Console</h1>
          <p className="mt-1 font-mono text-[11px] text-slate-300">
            {context ? `${context.station_name} (${context.station_id})` : "PCB Inspection Conveyor"}
          </p>
        </div>

        <form
          onSubmit={(event) => void onSubmit(event)}
          className="rounded-[3px] border border-[#cbd5e1] bg-white p-6 shadow-card"
        >
          <div className="mb-5 border-b border-[#e2e8f0] pb-3">
            <h2 className="font-mono text-sm font-bold uppercase tracking-wide text-[#0f172a]">
              Operator Sign-In
            </h2>
            <p className="mt-1 font-mono text-[11px] text-slate-500">
              Sign in to operate station {context?.station_id ?? "CVY001"}.
            </p>
          </div>

          {!accountsConfigured && (
            <div className="mb-4 flex items-start gap-2 rounded-[2px] border border-[#f59e0b] bg-[#fffbeb] px-3 py-2 font-mono text-[11px] text-[#b45309]">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                No operator accounts are provisioned. Ask the site administrator to run
                <code className="mx-1 rounded bg-white/70 px-1">python -m app.auth_cli add-user</code>.
              </span>
            </div>
          )}

          <label className="mb-3 block">
            <span className="mb-1 block font-mono text-[11px] font-semibold uppercase tracking-wide text-slate-600">
              Username
            </span>
            <span className="relative block">
              <User className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
              <input
                type="text"
                value={username}
                onChange={(event) => setUsername(event.target.value)}
                autoComplete="username"
                autoFocus
                required
                maxLength={64}
                className="h-10 w-full rounded-[2px] border border-[#94a3b8] bg-white pl-9 pr-2.5 font-mono text-sm text-[#0f172a] focus:border-[#1e3a8a] focus:outline-none"
              />
            </span>
          </label>

          <label className="mb-4 block">
            <span className="mb-1 block font-mono text-[11px] font-semibold uppercase tracking-wide text-slate-600">
              Password
            </span>
            <span className="relative block">
              <LockKeyhole className="pointer-events-none absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />
              <input
                type="password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                autoComplete="current-password"
                required
                maxLength={256}
                className="h-10 w-full rounded-[2px] border border-[#94a3b8] bg-white pl-9 pr-2.5 font-mono text-sm text-[#0f172a] focus:border-[#1e3a8a] focus:outline-none"
              />
            </span>
          </label>

          {error && (
            <div className="mb-4 rounded-[2px] border border-[#ef4444] bg-[#fef2f2] px-3 py-2 font-mono text-[11px] text-[#b91c1c]">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={busy || !username.trim() || !password}
            className="inline-flex h-11 w-full items-center justify-center gap-2 rounded-[3px] bg-[#1e3a8a] px-4 font-mono text-sm font-bold text-white hover:bg-[#172e6e] disabled:opacity-50"
          >
            <LogIn className="h-4 w-4" />
            {busy ? "Signing in..." : "Sign In"}
          </button>

          <p className="mt-4 border-t border-[#e2e8f0] pt-3 text-center font-mono text-[10px] leading-relaxed text-slate-500">
            Accounts are provisioned by the site administrator. There is no self-service sign-up.
          </p>
        </form>
      </div>
    </div>
  );
}
