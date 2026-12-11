// Automailic service worker, served from /ui/sw.js with scope /ui.
//
// Deliberately small. It never intercepts /api, /static, event streams or long polls:
// the only requests it handles are top-level page loads, which fall back to an offline
// page when the server can't be reached (phone off the network, laptop asleep). It also
// shows notifications, both for the in-app notify() adapter and for Web Push.
//
// Registration is optional (see register-sw.js): the app must work without it.

const OFFLINE_CACHE = "automailic-offline-v1";
const OFFLINE_URL = "/static/app/offline.html";
const OFFLINE_ASSETS = [OFFLINE_URL, "/static/app/icon-192.png"];
const ICON_URL = "/static/app/icon-192.png";
const HOME_PATH = "/ui";

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(OFFLINE_CACHE)
      .then((cache) => cache.addAll(OFFLINE_ASSETS))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith("automailic-offline-") && key !== OFFLINE_CACHE)
            .map((key) => caches.delete(key)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  // Page loads only. Everything else goes straight to the network, untouched.
  if (event.request.mode !== "navigate") return;
  event.respondWith(
    fetch(event.request).catch(async () => (await caches.match(OFFLINE_URL)) || Response.error()),
  );
});

// Only ever open pages on this server: a notification can't send the user elsewhere.
function sameOriginUrl(raw) {
  const fallback = new URL(HOME_PATH, self.location.origin).href;
  if (typeof raw !== "string" || !raw) return fallback;
  try {
    const url = new URL(raw, self.location.origin);
    return url.origin === self.location.origin ? url.href : fallback;
  } catch {
    return fallback;
  }
}

function showAlert(data) {
  const title = typeof data.title === "string" && data.title ? data.title : "Automailic";
  return self.registration.showNotification(title, {
    body: typeof data.body === "string" ? data.body : "",
    tag: typeof data.tag === "string" && data.tag ? data.tag : undefined,
    icon: ICON_URL,
    badge: ICON_URL,
    data: { url: sameOriginUrl(data.url) },
  });
}

// Web Push (server side lands in a later phase). Payload: {title, body, url, tag}.
self.addEventListener("push", (event) => {
  let data = {};
  if (event.data) {
    try {
      data = event.data.json();
    } catch {
      data = { body: event.data.text() };
    }
  }
  event.waitUntil(showAlert(data && typeof data === "object" ? data : {}));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = sameOriginUrl(event.notification.data && event.notification.data.url);
  event.waitUntil(
    (async () => {
      // An open workspace window handles the link in place (frontend/src/lib/notify.ts,
      // listenForOpenRequests), so a half-written reply survives. With none open, open one.
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const scope = new URL("/ui", self.location.origin).href;
      const open = windows.find((client) => client.url === scope || client.url.startsWith(scope + "?"));
      if (open) {
        const focused = await open.focus();
        (focused || open).postMessage({ type: "automailic:open", url: target });
        return focused;
      }
      return self.clients.openWindow(target);
    })(),
  );
});
