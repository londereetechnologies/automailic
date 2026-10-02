/**
 * Plugin panel dev harness.
 *
 * Mounts <PluginPanel> with a MockHostAdapter and constrains it to ~360px
 * so it reads as a pinned sidebar. Access via the /plugin-dev route
 * (see plugin-dev.html + vite.config additions).
 *
 * Usage: npm run dev, then open http://localhost:5173/plugin-dev.html
 */
import React from "react";
import { createRoot } from "react-dom/client";

import "../index.css";
import { MockHostAdapter } from "./MockHostAdapter";
import { PluginPanel } from "./PluginPanel";

// Resolve backend base URL from query param or fall back to the current origin.
function resolveBackendBase(): string {
  if (typeof window !== "undefined") {
    const param = new URLSearchParams(window.location.search).get("backend");
    if (param) return param;
  }
  return window.location.origin;
}

const adapter = new MockHostAdapter();
const backendBaseUrl = resolveBackendBase();

function DevHarness() {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "flex-start",
        justifyContent: "center",
        minHeight: "100vh",
        background: "#e8ecef",
        padding: "24px 16px",
        gap: 24,
      }}
    >
      {/* Simulated mail client background column */}
      <div
        style={{
          flex: 1,
          maxWidth: 640,
          minHeight: 600,
          background: "#fff",
          borderRadius: 12,
          border: "1px solid #d1d5db",
          padding: 24,
          boxShadow: "0 1px 4px rgba(0,0,0,0.08)",
        }}
      >
        <p style={{ color: "#6b7280", fontSize: 13 }}>
          ← Simulated mail client (email body would appear here)
        </p>
        <p style={{ marginTop: 16, color: "#9ca3af", fontSize: 12 }}>
          The plugin panel on the right is the vertical companion. It is ~360px
          wide, just like a real Outlook taskpane or Gmail Side Panel.
        </p>
        <p style={{ marginTop: 8, color: "#9ca3af", fontSize: 12 }}>
          <strong>Mock message:</strong> mock-message-001 (fires after 800ms).
        </p>
        <p style={{ marginTop: 8, color: "#9ca3af", fontSize: 12 }}>
          Backend: <code style={{ fontSize: 11 }}>{backendBaseUrl}</code>
          {" "}(set ?backend= to override)
        </p>
      </div>

      {/* Plugin panel — width-constrained to ~360px */}
      <div
        style={{
          width: 360,
          height: 680,
          borderRadius: 12,
          border: "1px solid #d1d5db",
          overflow: "hidden",
          boxShadow: "0 2px 8px rgba(0,0,0,0.12)",
          flexShrink: 0,
        }}
      >
        <PluginPanel adapter={adapter} backendBaseUrl={backendBaseUrl} />
      </div>
    </div>
  );
}

const root = document.getElementById("plugin-dev-root");
if (root) {
  createRoot(root).render(
    <React.StrictMode>
      <DevHarness />
    </React.StrictMode>,
  );
}
