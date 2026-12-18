import React from "react";
import { createRoot } from "react-dom/client";

import { App } from "@/app/App";
import { readUiContext } from "@/lib/context";
import { listenForInstall } from "@/lib/install";

import "./index.css";


listenForInstall();

const rootElement = document.getElementById("automailic-app-root");

if (!rootElement) {
  throw new Error("automailic app root element is missing");
}


createRoot(rootElement).render(
  <React.StrictMode>
    <App context={readUiContext()} />
  </React.StrictMode>
);