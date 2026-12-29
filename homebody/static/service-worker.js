const CACHE_NAME = "homebody-shell-v129";
const APP_SHELL = [
  "/",
  "/manifest.webmanifest",
  "/static/style.css?v=129",
  "/static/scene.css?v=129",
  "/static/scene.js?v=129",
  "/static/motion.js?v=129",
  "/static/gstwebrtc-api.js",
  "/static/camera.js?v=129",
  "/static/companion.js?v=129",
  "/static/main.js?v=129",
  "/static/ispy-input.js?v=129",
  "/static/shell.css?v=129",
  "/static/fable.css?v=129",
  "/static/radio.css?v=129",
  "/static/live-view.css?v=129",
  "/static/design.css?v=129",
  "/static/workspace-thread.js?v=129",
  "/static/workspace.js?v=129",
  "/static/native-workspace.js?v=129",
  "/static/agent-connection.js?v=129",
  "/static/owner.js?v=129",
  "/static/onboarding.js?v=129",
  "/static/onboarding.css?v=129",
  "/static/notifications.js?v=129",
  "/static/updates.js?v=129",
  "/static/volume.js?v=129",
  "/static/radio.js?v=129",
  "/static/live-view.js?v=129",
  "/static/assistant-modes.js?v=129",
  "/static/household.js?v=129",
  "/static/settings-layout.js?v=129",
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/icon-maskable-512.png",
  "/static/InstrumentSerif-Regular.woff2",
  "/static/InstrumentSerif-Italic.woff2",
  "/static/DMMono-Regular.woff2",
  "/static/DMMono-Medium.woff2",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(
      keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key)),
    )),
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request)
        .then((response) => {
          // Never let a 502 during an app restart become the offline shell.
          if (response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put("/", copy));
          }
          return response;
        })
        .catch(() => caches.match("/")),
    );
    return;
  }

  if (url.pathname.startsWith("/static/") || url.pathname === "/manifest.webmanifest") {
    event.respondWith(
      caches.match(request).then((cached) => cached || fetch(request).then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
        }
        return response;
      })),
    );
  }
});
