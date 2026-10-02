/**
 * sidepanel.tsx — React entry point for the Gmail Chrome extension side panel.
 *
 * Mounts <PluginPanel adapter={new GmailHostAdapter()} backendBaseUrl={BACKEND_URL} />.
 *
 * The @/plugin/PluginPanel import is satisfied in this isolated worktree by the
 * ambient declaration in frontend/src/plugin/hosts/gmail/integration-stubs.d.ts.
 * That stub is removed once Lane A's PluginPanel.tsx lands and is merged.
 */

import React from "react";
import { createRoot } from "react-dom/client";

// INTEGRATION: PluginPanel is owned by Lane A. The import resolves to the real
// component after merge; in isolation it is satisfied by integration-stubs.d.ts.
import { PluginPanel } from "@/plugin/PluginPanel";
import { GmailHostAdapter } from "@/plugin/hosts/gmail/GmailHostAdapter";

// ---------------------------------------------------------------------------
// Backend base URL — injected by the build via vite.gmail.config.ts define.
// Falls back to localhost for development sideloading.
// ---------------------------------------------------------------------------
declare const __BACKEND_URL__: string | undefined;
const BACKEND_URL: string =
  typeof __BACKEND_URL__ !== "undefined" ? __BACKEND_URL__ : "http://localhost:8000";

// ---------------------------------------------------------------------------
// Mount
// ---------------------------------------------------------------------------

const container = document.getElementById("root");
if (!container) {
  throw new Error("[automailic/sidepanel] #root element not found in sidepanel.html");
}

const adapter = new GmailHostAdapter(BACKEND_URL);

createRoot(container).render(
  <React.StrictMode>
    <PluginPanel adapter={adapter} backendBaseUrl={BACKEND_URL} />
  </React.StrictMode>,
);
