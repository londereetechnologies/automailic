/**
 * vite.gmail.config.ts — separate Vite build config for the Gmail Chrome
 * extension bundles. Produces output in extension/dist/ with three entry points:
 *
 *   content.js        — content script (injected into mail.google.com)
 *   service-worker.js — MV3 background service worker
 *   sidepanel.js      — React side panel (+ sidepanel.css)
 *
 * Run via: npm run build:gmail (defined in package.json).
 * Does NOT modify the main vite.config.ts — Lane A may edit that file.
 */

import { resolve } from "node:path";

import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const ROOT = resolve(__dirname, "..");
const EXT_ROOT = resolve(ROOT, "extension");
const EXT_DIST = resolve(EXT_ROOT, "dist");

// ---------------------------------------------------------------------------
// Backend URL injected at build time via AUTOMAILIC_BACKEND_URL env var.
// Default to an empty string so the runtime fallback in each entry kicks in.
// ---------------------------------------------------------------------------
const BACKEND_URL = process.env["AUTOMAILIC_BACKEND_URL"] ?? "";

export default defineConfig({
  plugins: [react()],

  resolve: {
    alias: {
      "@": resolve(__dirname, "src"),
    },
  },

  // Inject __BACKEND_URL__ into every bundle so entry files can read it.
  define: {
    __BACKEND_URL__: JSON.stringify(BACKEND_URL),
  },

  build: {
    outDir: EXT_DIST,
    emptyOutDir: true,
    sourcemap: true,
    // Chrome MV3 does not support top-level await in content scripts or service
    // workers in all versions, so target a conservative baseline.
    target: "chrome112",

    rollupOptions: {
      input: {
        content: resolve(EXT_ROOT, "content.ts"),
        "service-worker": resolve(EXT_ROOT, "service-worker.ts"),
        sidepanel: resolve(EXT_ROOT, "sidepanel.tsx"),
      },
      output: {
        // Keep entry chunks as named flat files so the manifest can reference them.
        entryFileNames: "[name].js",
        chunkFileNames: "chunks/[name]-[hash].js",
        assetFileNames: "[name][extname]",
        // Content scripts and service workers must be non-module IIFE/CJS in
        // some Chrome versions. Use iife for content+sw, es for the side panel.
        format: "es",
      },
    },

    // Content scripts run in a restricted environment — don't minify identifiers
    // in development builds to keep debugging tractable; CI/release can set
    // NODE_ENV=production to get full minification.
    minify: process.env["NODE_ENV"] === "production",
  },
});
