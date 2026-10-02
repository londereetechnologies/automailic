/**
 * Outlook taskpane entry point.
 *
 * Waits for Office.js to be ready, then mounts the shared PluginPanel with an
 * OutlookHostAdapter. The PluginPanel import is satisfied by:
 *   - integration-stubs.d.ts (ambient stub) while Lane A is pending
 *   - the real frontend/src/plugin/PluginPanel.tsx once Lane A lands
 *
 * INTEGRATION: Delete integration-stubs.d.ts after Lane A merges.
 */

import React from "react";
import { createRoot } from "react-dom/client";

import { PluginPanel } from "@/plugin/PluginPanel";
import { OutlookHostAdapter } from "./OutlookHostAdapter";

function mountPanel(): void {
  const container = document.getElementById("root");
  if (!container) {
    console.error("[taskpane] #root element not found — cannot mount PluginPanel");
    return;
  }

  const adapter = new OutlookHostAdapter();

  const root = createRoot(container);
  root.render(
    <React.StrictMode>
      <PluginPanel adapter={adapter} backendBaseUrl={window.location.origin} />
    </React.StrictMode>,
  );
}

// Office.onReady resolves after the Office.js library has initialised and the
// add-in is ready to interact with the host. We must not touch any Office.*
// API before this point.
Office.onReady((info) => {
  console.debug("[taskpane] Office.onReady host=%s platform=%s", info.host, info.platform);
  mountPanel();
});
