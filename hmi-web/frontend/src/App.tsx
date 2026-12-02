import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { RequireAuth } from "./components/RequireAuth";
import { TopNav } from "./components/TopNav";
import { DiagnosticsPage } from "./pages/DiagnosticsPage";
import { EventLogsPage } from "./pages/EventLogsPage";
import { LiveOverviewPage } from "./pages/LiveOverviewPage";
import { LoginPage } from "./pages/LoginPage";
import { SettingsPage } from "./pages/SettingsPage";
import { AuthProvider } from "./store/AuthContext";
import { HmiProvider, useHmi } from "./store/HmiContext";

function Shell() {
  const { system } = useHmi();
  return (
    <div className="min-h-screen bg-canvas text-ink">
      <TopNav />
      {system === null ? (
        <div className="flex h-[calc(100vh-56px)] items-center justify-center font-mono text-xs text-slate-500">
          Loading station configuration...
        </div>
      ) : (
        <Routes>
          <Route path="/" element={<LiveOverviewPage />} />
          <Route path="/logs" element={<EventLogsPage />} />
          <Route path="/diagnostics" element={<DiagnosticsPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      )}
    </div>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route
            path="/*"
            element={
              <RequireAuth>
                <HmiProvider>
                  <Shell />
                </HmiProvider>
              </RequireAuth>
            }
          />
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  );
}

export default App;
