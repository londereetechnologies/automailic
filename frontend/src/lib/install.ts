// Installing Automailic as an app (the PWA) and the icon badge.
//
// Chrome and Edge (Android and desktop) fire `beforeinstallprompt` once, early in the page's
// life, when the site can be installed; we keep the event so a button can show the browser's
// install dialog later. iPhone and iPad have no such event: the person adds the app from
// Safari's Share menu, and notifications only work once it's on the Home Screen (iOS 16.4+).

interface InstallPromptEvent extends Event {
  prompt(): Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

export type InstallState =
  | "installed" // running as the installed app or inside the desktop shell
  | "available" // the browser can show its install dialog
  | "ios" // iPhone/iPad Safari: add from the Share menu
  | "unavailable"; // nothing to offer (unsupported browser, or the dialog isn't ready yet)

let deferred: InstallPromptEvent | null = null;
let installedNow = false;
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of listeners) listener();
}

/** Start listening for the browser's install events. Call once, as early as possible. */
export function listenForInstall(): void {
  if (typeof window === "undefined") return;
  // Caught by /static/app/register-sw.js before this bundle ran.
  const early = (window as Window & { __automailicInstallPrompt?: InstallPromptEvent }).__automailicInstallPrompt;
  if (early) deferred = early;
  window.addEventListener("beforeinstallprompt", (event) => {
    // Keep the mini-infobar away; we offer the install from our own card instead.
    event.preventDefault();
    deferred = event as InstallPromptEvent;
    notify();
  });
  window.addEventListener("appinstalled", () => {
    deferred = null;
    installedNow = true;
    notify();
  });
}

export function onInstallChange(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function isStandalone(): boolean {
  return (
    window.matchMedia?.("(display-mode: standalone)").matches === true ||
    (navigator as Navigator & { standalone?: boolean }).standalone === true
  );
}

function isIosSafari(): boolean {
  const ua = navigator.userAgent;
  // iPadOS reports itself as a Mac; a touch screen gives it away.
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  // Other iOS browsers (Chrome = CriOS, Firefox = FxiOS, Edge = EdgiOS) can add to the Home
  // Screen on recent iOS too, but the steps differ; keep the guide to Safari's.
  return ios && !/CriOS|FxiOS|EdgiOS/.test(ua);
}

export function installState(): InstallState {
  if (typeof window === "undefined") return "unavailable";
  if (installedNow || isStandalone() || /AutomailicDesktop\//.test(navigator.userAgent)) return "installed";
  if (deferred) return "available";
  if (isIosSafari()) return "ios";
  return "unavailable";
}

/** Show the browser's install dialog. Resolves true if the person installed. */
export async function promptInstall(): Promise<boolean> {
  const event = deferred;
  if (!event) return false;
  // The event can only be used once.
  deferred = null;
  await event.prompt();
  const { outcome } = await event.userChoice;
  notify();
  return outcome === "accepted";
}

/** The count on the app's icon (Android, desktop installs, iOS Home Screen apps). */
export function setAppBadge(count: number): void {
  if (typeof navigator === "undefined") return;
  const nav = navigator as Navigator & {
    setAppBadge?: (count?: number) => Promise<void>;
    clearAppBadge?: () => Promise<void>;
  };
  // Unsupported or not allowed (iOS needs notification permission): ignore.
  if (count > 0) void nav.setAppBadge?.(count).catch(() => undefined);
  else void nav.clearAppBadge?.().catch(() => undefined);
}
