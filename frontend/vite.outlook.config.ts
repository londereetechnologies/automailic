/**
 * Vite build config for the Outlook taskpane bundle.
 *
 * Outputs to src/automailic/web/static/outlook/ so the Python backend can
 * serve it. The manifest.py generator points the add-in SourceLocation at
 * /outlook/taskpane.html (served from that directory) and icons at
 * /static/outlook/icon-{16,32,64,80,128}.png.
 *
 * Build with:  npm run build:outlook
 * Dev watch:   npm run dev:outlook
 *
 * This config is intentionally separate from vite.config.ts (the main app)
 * to avoid merge conflicts with Lane A, which may edit the main config.
 */

import { resolve } from "node:path";

import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const SRC = resolve(__dirname, "src");
const OUT = resolve(__dirname, "../src/automailic/web/static/outlook");

export default defineConfig({
  plugins: [react()],

  resolve: {
    alias: {
      // Mirror the main app's "@/" alias so shared imports work.
      "@": SRC,
    },
  },

  build: {
    outDir: OUT,
    // Do NOT empty the dir: it also holds committed static assets the backend
    // serves — taskpane.html (the shell that loads ./taskpane.js) and the
    // icon-*.png set. Emptying would wipe them on every build.
    emptyOutDir: false,
    sourcemap: true,

    rollupOptions: {
      input: resolve(SRC, "plugin/hosts/outlook/taskpane.tsx"),
      output: {
        // Stable output name so taskpane.html's <script src="./taskpane.js">
        // always resolves without a content-hash suffix.
        entryFileNames: "taskpane.js",
        chunkFileNames: "chunks/[name]-[hash].js",
        assetFileNames: "assets/[name]-[hash][extname]",
      },
    },
  },
});
