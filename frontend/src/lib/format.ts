// Human-readable byte size for attachment chips: "812 B" / "44 KB" / "1.7 MB".
export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) {
    return "";
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return value;
  }
  return parsed.toLocaleString();
}

// A compact, list-friendly timestamp: "9:42 AM" today, "Mon" within the past week,
// "Jun 14" this year, else "Jun 14, 2024". Keeps mail rows quiet vs. a full datetime.
export function formatListDate(value: string | null | undefined): string {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  const now = new Date();
  const sameDay =
    parsed.getFullYear() === now.getFullYear() &&
    parsed.getMonth() === now.getMonth() &&
    parsed.getDate() === now.getDate();
  if (sameDay) {
    return parsed.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  const ageMs = now.getTime() - parsed.getTime();
  if (ageMs >= 0 && ageMs < 7 * 24 * 60 * 60 * 1000) {
    return parsed.toLocaleDateString([], { weekday: "short" });
  }
  if (parsed.getFullYear() === now.getFullYear()) {
    return parsed.toLocaleDateString([], { month: "short", day: "numeric" });
  }
  return parsed.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
}

// Prefer a real display name; fall back to the local-part of the address (title-cased
// lightly), then the raw address. Never returns an empty string for a present sender.
export function senderDisplay(name?: string | null, address?: string | null): string {
  const trimmedName = (name ?? "").trim();
  if (trimmedName) return trimmedName;
  const addr = (address ?? "").trim();
  if (!addr) return "Unknown sender";
  const local = addr.split("@")[0] ?? addr;
  return local || addr;
}

// A small, fixed palette of soft avatar backgrounds (Tailwind-ish hex pairs:
// [background, text]). Chosen to read as a designed set rather than random.
const AVATAR_PALETTE: ReadonlyArray<readonly [string, string]> = [
  ["#e0f2fe", "#075985"], // sky
  ["#fae8ff", "#86198f"], // fuchsia
  ["#dcfce7", "#166534"], // green
  ["#fef3c7", "#92400e"], // amber
  ["#ede9fe", "#5b21b6"], // violet
  ["#ffe4e6", "#9f1239"], // rose
  ["#ccfbf1", "#115e59"], // teal
  ["#e0e7ff", "#3730a3"], // indigo
];

// Deterministic per-sender avatar: a single initial plus a palette color keyed off
// a stable hash of the address (so the same sender is always the same color).
export function senderAvatar(
  name?: string | null,
  address?: string | null,
): { initial: string; bg: string; fg: string } {
  const display = senderDisplay(name, address);
  const initial = (display.match(/[a-z0-9]/i)?.[0] ?? "?").toUpperCase();
  const key = (address || display).trim().toLowerCase();
  let hash = 0;
  for (let i = 0; i < key.length; i++) {
    hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
  }
  const [bg, fg] = AVATAR_PALETTE[hash % AVATAR_PALETTE.length];
  return { initial, bg, fg };
}