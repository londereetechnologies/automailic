import { apiRequest } from "@/lib/api";

// Web Push: subscribe this device so alerts reach it while the app is closed. The server
// (src/automailic/push) encrypts each alert to the device and sends it through the browser's
// push service; the service worker (static/app/sw.js) shows it.
//
// Needs an active service worker and the Push API: Chrome, Edge and Firefox; Safari on macOS;
// on iOS, only the app installed to the home screen (16.4+). Elsewhere (the desktop app's
// webview, the Claude browser pane) the in-page notifications in lib/notify.ts still work
// while the app is open.

async function registration(): Promise<ServiceWorkerRegistration | null> {
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
  try {
    const found = await navigator.serviceWorker.getRegistration("/ui");
    return found?.active ? found : null;
  } catch {
    return null;
  }
}

export async function isPushSupported(): Promise<boolean> {
  return (await registration()) !== null;
}

function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const padded = base64url.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (base64url.length % 4)) % 4);
  const raw = atob(padded);
  const bytes = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

function deviceLabel(): string {
  const ua = navigator.userAgent;
  const standalone = window.matchMedia?.("(display-mode: standalone)").matches;
  const platform = /iPhone|iPad/.test(ua)
    ? "iPhone or iPad"
    : /Android/.test(ua)
      ? "Android"
      : /Mac OS X/.test(ua)
        ? "Mac"
        : /Windows/.test(ua)
          ? "Windows"
          : "this device";
  return `${standalone ? "App" : "Browser"} on ${platform}`;
}

// Subscribe (or refresh an existing subscription) and register it with the server.
// Resolves true when the server has it. Call after notification permission is granted.
export async function subscribeDevicePush(tenantId: string): Promise<boolean> {
  const reg = await registration();
  if (!reg) return false;
  try {
    const { public_key } = await apiRequest<{ public_key: string }>("/api/push/key", { tenantId });
    const serverKey = keyBytes(public_key);
    let subscription = await reg.pushManager.getSubscription();
    // A subscription made with a different server key can't receive our pushes: replace it.
    const existingKey = subscription?.options.applicationServerKey;
    if (subscription && existingKey && !sameBytes(new Uint8Array(existingKey), serverKey)) {
      await subscription.unsubscribe();
      subscription = null;
    }
    subscription ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: serverKey });
    const json = subscription.toJSON();
    await apiRequest("/api/push/subscriptions", {
      method: "POST",
      tenantId,
      body: { endpoint: json.endpoint, keys: json.keys, label: deviceLabel() },
    });
    return true;
  } catch (error) {
    console.warn("Automailic: couldn't subscribe this device to push notifications", error);
    return false;
  }
}

export async function unsubscribeDevicePush(tenantId: string): Promise<void> {
  const reg = await registration();
  const subscription = await reg?.pushManager.getSubscription();
  if (!subscription) return;
  try {
    await apiRequest("/api/push/subscriptions/remove", {
      method: "POST",
      tenantId,
      body: { endpoint: subscription.endpoint },
    });
  } catch {
    // Already gone on the server; unsubscribing below is what stops delivery anyway.
  }
  await subscription.unsubscribe().catch(() => false);
}

// Ask the server to push a test notification to this device. Resolves the server's result:
// "sent", "gone" (the push service no longer knows this device) or "failed".
export async function sendTestPush(tenantId: string): Promise<string> {
  const reg = await registration();
  const subscription = await reg?.pushManager.getSubscription();
  if (!subscription) return "failed";
  try {
    const { result } = await apiRequest<{ result: string }>("/api/push/test", {
      method: "POST",
      tenantId,
      body: { endpoint: subscription.endpoint },
    });
    return result;
  } catch {
    return "failed";
  }
}

function sameBytes(a: Uint8Array, b: Uint8Array): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index]);
}
