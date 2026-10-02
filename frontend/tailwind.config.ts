import type { Config } from "tailwindcss";

// The Signal token layer. Every hue the components reference — including Tailwind's own
// `stone`/`slate`/`white` names that were hardcoded across the app — resolves through CSS
// variables declared in src/index.css, so the whole UI re-themes from one place and the
// tenant's branding (accent, contrast, user bubble) layers on top without forks.
//
// Neutral scale semantics on the dark canvas: 50 = raised surface … 900 = primary ink.
// Variables hold space-separated RGB channels so opacity modifiers (`bg-white/70`) work.
const n = (v: string) => `rgb(var(${v}) / <alpha-value>)`;
const scale = (name: string) =>
  Object.fromEntries([50, 100, 200, 300, 400, 500, 600, 700, 800, 900].map((s) => [s, n(`--ac-${name}-${s}`)]));
// Semantic hues on a dark canvas: the light shades are translucent TINTS (fills, borders)
// and the dark shades are legible foregrounds. Alpha is baked in here because a utility
// like bg-red-50 sets --tw-bg-opacity:1 in its own rule and cannot be overridden from CSS.
const TINT_ALPHA: Record<number, number> = { 50: 0.1, 100: 0.16, 200: 0.26, 300: 0.45 };
const hue = (name: string) =>
  Object.fromEntries(
    [50, 100, 200, 300, 400, 500, 600, 700, 800, 900].map((s) => [
      s,
      s in TINT_ALPHA ? `rgb(var(--ac-${name}-${s}) / ${TINT_ALPHA[s]})` : n(`--ac-${name}-${s}`),
    ]),
  );

export default {
  content: ["./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      boxShadow: {
        // Signal is flat: hairlines carry structure. Shadows are a faint lift only.
        sm: "0 1px 0 rgb(0 0 0 / 0.35)",
        DEFAULT: "0 1px 0 rgb(0 0 0 / 0.35)",
        md: "0 2px 6px rgb(0 0 0 / 0.35)",
        lg: "0 6px 18px rgb(0 0 0 / 0.4)",
        xl: "0 10px 28px rgb(0 0 0 / 0.45)",
        panel: "0 1px 0 rgb(0 0 0 / 0.35)",
      },
      borderRadius: {
        none: "0",
        sm: "2px",
        DEFAULT: "3px",
        md: "4px",
        lg: "4px",
        xl: "6px",
        "2xl": "6px",
        "3xl": "8px",
        full: "9999px",
      },
      colors: {
        ink: "var(--ac-ink)",
        muted: "var(--ac-muted)",
        accent: "var(--ac-accent)",
        "on-accent": "var(--ac-accent-contrast)",
        canvas: "var(--ac-canvas)",
        surface: "var(--ac-surface)",
        line: "var(--ac-line)",
        agent: "var(--ac-state-active)",
        white: n("--ac-surface-rgb"),
        stone: scale("n"),
        slate: scale("n"),
        gray: scale("n"),
        red: hue("red"),
        amber: hue("amber"),
        orange: hue("amber"),
        emerald: hue("emerald"),
        green: hue("emerald"),
        sky: hue("sky"),
        blue: hue("sky"),
      },
      fontFamily: {
        ui: ["'Source Sans 3'", "Segoe UI", "system-ui", "sans-serif"],
        display: ["'Source Sans 3'", "Segoe UI", "system-ui", "sans-serif"],
        mono: ["'JetBrains Mono'", "Menlo", "SF Mono", "monospace"],
      },
    },
  },
  plugins: [],
} satisfies Config;
