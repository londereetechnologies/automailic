import type { Alert, AlertSeverity } from "@/features/attention/types";

// The alert visual language extends the vitals state tokens (index.css / lib/vitals.ts)
// rather than inventing a palette. Severity maps onto the existing semantic colors, and
// each severity carries a SHAPE glyph + label so the state never relies on color alone
// (the StatusDot accessibility idiom). See docs/alerts-and-visibility.md §11.

export interface SeverityToken {
  colorVar: string; // CSS custom property from index.css
  glyph: string; // accessible shape, not color-only
  label: string;
  needsYou: boolean; // counts toward the "needs you" badge
}

export const SEVERITY_TOKENS: Record<AlertSeverity, SeverityToken> = {
  critical: { colorVar: "var(--ac-state-failed)", glyph: "✕", label: "Critical", needsYou: true },
  warning: { colorVar: "var(--ac-state-stuck)", glyph: "▲", label: "Needs you", needsYou: true },
  notice: { colorVar: "var(--ac-state-stalled)", glyph: "◇", label: "Notice", needsYou: false },
  info: { colorVar: "var(--ac-state-offline)", glyph: "·", label: "FYI", needsYou: false },
};

export const RESOLVED_COLOR = "var(--ac-state-done)";

// Where an alert came from is shown with the stroke icon set (AlertCard's SourceIcon), never a
// text glyph — the Signal language has no emoji or dingbats.

/** Compact age for alert rows: "now", "4m", "2h", "3d". */
export function formatAge(iso: string): string {
  const ms = Date.now() - new Date(iso).getTime();
  const m = Math.floor(ms / 60000);
  if (m < 1) return "now";
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h`;
  return `${Math.floor(h / 24)}d`;
}

export const SEVERITY_RANK: Record<AlertSeverity, number> = {
  critical: 3,
  warning: 2,
  notice: 1,
  info: 0,
};

// Band an alert belongs to in the Attention view.
export type AttentionBand = "needs-you" | "watching" | "fyi";

export function bandFor(alert: Alert): AttentionBand {
  if (alert.source.kind === "watch" || alert.category === "watch") return "watching";
  if (SEVERITY_TOKENS[alert.severity].needsYou) return "needs-you";
  return "fyi";
}
