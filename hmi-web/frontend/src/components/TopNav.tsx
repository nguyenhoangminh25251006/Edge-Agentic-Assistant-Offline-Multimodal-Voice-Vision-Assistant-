import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";
import { LogOut, User } from "lucide-react";
import { clsx } from "clsx";
import { useAuth } from "../store/AuthContext";
import { useHmi } from "../store/HmiContext";
import { FSM_LABEL, FSM_TONE, fmtDateTimeUtc, type Tone } from "../lib/format";

const TABS = [
  { to: "/", label: "Live Overview", end: true },
  { to: "/logs", label: "Event Logs", end: false },
  { to: "/diagnostics", label: "Diagnostics", end: false },
  { to: "/settings", label: "Settings", end: false },
];

const NAV_STATE_PILL: Record<Tone, { wrap: string; dot: string }> = {
  ok: { wrap: "border-emerald-500/75 bg-emerald-950/55 text-emerald-400", dot: "bg-emerald-400" },
  warn: { wrap: "border-amber-400/75 bg-amber-950/55 text-amber-300", dot: "bg-amber-400" },
  crit: { wrap: "border-red-500/80 bg-red-950/60 text-red-300", dot: "bg-red-400" },
  info: { wrap: "border-sky-400/75 bg-sky-950/55 text-sky-300", dot: "bg-sky-400" },
  muted: { wrap: "border-slate-500/60 bg-slate-900/60 text-slate-300", dot: "bg-slate-400" },
};

export function TopNav() {
  const { fsm, system } = useHmi();
  const { user, logout } = useAuth();
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const id = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const stateKey = fsm?.current ?? "unknown";
  const pill = NAV_STATE_PILL[FSM_TONE[stateKey]];

  return (
    <header className="bg-[#0d253f] text-white select-none">
      <div className="mx-auto flex min-h-14 max-w-[1600px] flex-wrap items-center justify-between gap-x-4 gap-y-2 px-3 py-2 xl:h-14 xl:flex-nowrap xl:px-5 xl:py-0">
        {/* Left: Brand + FSM State Pill */}
        <div className="flex shrink-0 items-center gap-2 sm:gap-3.5">
          <span className="text-[15px] font-bold tracking-tight whitespace-nowrap">EAA HMI Console</span>
          <span className="h-4 w-px bg-[#284566]" aria-hidden="true" />
          <div
            className={clsx(
              "inline-flex items-center gap-2 rounded-[2px] border px-2.5 py-1 font-mono text-[11px] font-semibold uppercase tracking-wide tabular whitespace-nowrap",
              pill.wrap,
            )}
          >
            <span className={clsx("h-2 w-2 rounded-full", pill.dot, stateKey === "running" && "animate-pulse-dot")} />
            <span className="hidden sm:inline">SYSTEM STATE: {FSM_LABEL[stateKey]}</span>
            <span className="sm:hidden">{FSM_LABEL[stateKey]}</span>
          </div>
        </div>

        {/* Center: 4 Navigation Tabs (full height, active = solid white) */}
        <nav className="order-3 flex w-full shrink-0 items-stretch overflow-x-auto xl:order-none xl:w-auto" aria-label="Primary">
          {TABS.map((tab) => (
            <NavLink
              key={tab.to}
              to={tab.to}
              end={tab.end}
              className={({ isActive }) =>
                clsx(
                  "flex items-center px-3 text-[13px] whitespace-nowrap transition-colors sm:px-5 sm:text-[14px]",
                  isActive
                    ? "bg-white text-[#0d253f] font-bold"
                    : "text-slate-300 font-medium hover:text-white hover:bg-[#153558]",
                )
              }
            >
              {tab.label}
            </NavLink>
          ))}
        </nav>

        {/* Right: UTC Timestamp Box + User Square Icon & Name */}
        <div className="ml-auto flex shrink-0 items-center gap-2 sm:gap-3">
          <div className="hidden md:block rounded-[2px] border border-[#284566] bg-[#071628] px-2.5 py-1.5 font-mono text-[11px] text-slate-200 tabular whitespace-nowrap">
            {fmtDateTimeUtc(now)}
          </div>
          <div className="flex items-center gap-2 text-xs font-mono text-slate-100 whitespace-nowrap">
            <span className="inline-flex h-7 w-7 items-center justify-center rounded-[2px] bg-white text-[#0d253f]">
              <User className="h-4 w-4" />
            </span>
            <span className="hidden sm:inline">
              {user?.display_name ?? system?.operator ?? "Operator"}
            </span>
            <button
              type="button"
              onClick={() => void logout()}
              title="Log out"
              aria-label="Log out"
              className="inline-flex h-7 w-7 items-center justify-center rounded-[2px] border border-[#284566] text-slate-300 hover:bg-[#153558] hover:text-white"
            >
              <LogOut className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      </div>
    </header>
  );
}
