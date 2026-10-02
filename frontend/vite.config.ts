import { resolve } from "node:path";

import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";


// Dev-only: forward API/UI-asset calls to the local HTTPS backend (self-signed cert) so the
// Vite dev server at http://localhost:5173 works against `automailic serve` without CORS or
// certificate trust prompts. Production serves the built assets from the backend itself.
const backend = process.env.AUTOMAILIC_BACKEND_URL ?? process.env.AUTOCOMMS_BACKEND_URL ?? "https://127.0.0.1:3000";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: backend, changeOrigin: true, secure: false, ws: true },
      "/ui": { target: backend, changeOrigin: true, secure: false },
      "/static": { target: backend, changeOrigin: true, secure: false },
      "/health": { target: backend, changeOrigin: true, secure: false },
    },
  },
  resolve: {
    alias: {
      "@": resolve(__dirname, "src"),
    },
  },
  build: {
    manifest: "manifest.json",
    outDir: resolve(__dirname, "../src/automailic/web/static/ui"),
    emptyOutDir: true,
    assetsDir: "assets",
    sourcemap: true,
    rollupOptions: {
      input: {
        main: resolve(__dirname, "src/main.tsx"),
        "plugin-dev": resolve(__dirname, "plugin-dev.html"),
        "widget-dev": resolve(__dirname, "widget-dev.html"),
      },
    },
  },
});