import type { Alert } from "@/features/attention/types";

// One way to put an alert in front of the person, whatever is running the UI.
//
// UI code calls notify(alert) and never talks to a notification API directly. What
// actually shows the notification is a pluggable Notifier:
//   - in a browser or the installed web app: the browser's Notification API, through the
//     service worker when one is active (Android Chrome only allows it from there);
//   - in the desktop app: native notifications. The shell sets `window.automailicNotifier`
//     before the app loads, or calls setNotifier(), and nothing else changes.
// Web Push (notifications while the app is closed) is delivered by the server to the service
// worker (static/app/sw.js) and does not pass through here.

export interface DeviceNotification {
  title: string;
  body?: string;
  // Same-origin page to open when the notification is tapped.
  url?: string;
  // Notifications with the same tag replace each other instead of stacking.
  tag?: string;
}

export type NotifyPermission = "granted" | "denied" | "default" | "unsupported";

export interface Notifier {
  readonly kind: string;
  permission(): NotifyPermission;
  // Ask the person for permission. Call only from a user gesture (a tap or click).
  requestPermission(): Promise<NotifyPermission>;
  // Resolves true when the notification was shown.
  show(notification: DeviceNotification): Promise<boolean>;
}

declare global {
  interface Window {
    automailicNotifier?: Notifier;
  }
}

const ICON_URL = "/static/app/icon-192.png";

function browserPermission(): NotifyPermission {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  return Notification.permission;
}

async function activeServiceWorker(): Promise<ServiceWorkerRegistration | null> {
  if (!("serviceWorker" in navigator)) return null;
  try {
    const registration = await navigator.serviceWorker.getRegistration("/ui");
    return registration?.active ? registration : null;
  } catch {
    return null;
  }
}

export const browserNotifier: Notifier = {
  kind: "browser",
  permission: browserPermission,
  async requestPermission() {
    if (browserPermission() === "unsupported") return "unsupported";
    try {
      return await Notification.requestPermission();
    } catch {
      return browserPermission();
    }
  },
  async show(notification) {
    if (browserPermission() !== "granted") return false;
    const options: NotificationOptions = {
      body: notification.body ?? "",
      tag: notification.tag,
      icon: ICON_URL,
      data: { url: notification.url },
    };
    try {
      const registration = await activeServiceWorker();
      if (registration) {
        await registration.showNotification(notification.title, options);
        return true;
      }
      const shown = new Notification(notification.title, options);
      shown.onclick = () => {
        window.focus();
        if (notification.url) window.location.assign(notification.url);
        shown.close();
      };
      return true;
    } catch {
      return false;
    }
  },
};

let override: Notifier | null = null;

// For hosts that bring their own notifications (the desktop app). Pass null to go back to
// the default.
export function setNotifier(notifier: Notifier | null): void {
  override = notifier;
}

export function getNotifier(): Notifier {
  return override ?? (typeof window !== "undefined" ? window.automailicNotifier : undefined) ?? browserNotifier;
}

export function isNotifySupported(): boolean {
  return getNotifier().permission() !== "unsupported";
}

// The page a notification opens: the workspace for the alert's tenant. `conversation` is
// carried for the deep link; the workspace does not read it yet.
export function alertUrl(alert: Alert): string {
  const params = new URLSearchParams();
  if (alert.tenant_id) params.set("tenantId", alert.tenant_id);
  if (alert.source.conversation_id) params.set("conversation", alert.source.conversation_id);
  const query = params.toString();
  return `/ui${query ? `?${query}` : ""}`;
}

export function notificationForAlert(alert: Alert): DeviceNotification {
  const repeats = alert.count > 1 ? ` (${alert.count})` : "";
  return {
    title: `${alert.title}${repeats}`,
    body: alert.reason,
    url: alertUrl(alert),
    tag: alert.dedup_key || alert.id,
  };
}

// Show an alert as a device notification. Resolves false when notifications are
// unsupported, not permitted, or failed; callers keep their in-app display either way.
export async function notify(alert: Alert): Promise<boolean> {
  return getNotifier().show(notificationForAlert(alert));
}
