// J.A.R.V.I.S. Comms service worker: instant app-shell loads; API and WebSockets always go to the network.
const CACHE = "jarvis-shell-v1";
const SHELL = ["/comms/", "/static/css/hud.css", "/static/css/comms.css", "/static/js/api.js", "/static/js/comms.js",
  "/static/js/reactor.js", "/static/js/voice.js", "/static/js/worklets.js", "/static/icons/icon-192.png", "/manifest.webmanifest"];

self.addEventListener("install", (e) => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws/")) return;
  // Network first (fresh code after upgrades), cache as offline fallback.
  e.respondWith(fetch(e.request).then((res) => {
    if (res.ok && (SHELL.includes(url.pathname) || url.pathname.startsWith("/static/"))) {
      const copy = res.clone(); caches.open(CACHE).then(c => c.put(e.request, copy));
    }
    return res;
  }).catch(() => caches.match(e.request, { ignoreSearch: true })));
});
