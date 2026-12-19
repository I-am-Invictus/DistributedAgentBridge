const CACHE = "dab-shell-network-first-cc-11";
const SHELL = ["/", "/static/app.css?v=workspace-p0-20261215-02", "/static/organization.css?v=cc-6", "/static/app.js?v=cc-2", "/static/p0-session.js?v=workspace-p0-20261216-01", "/static/document-viewer.js?v=cc-1", "/static/organization.js?v=cc-11", "/static/control-center.js?v=cc-10", "/static/project-workspace.js?v=cc-4", "/static/icon.svg", "/manifest.webmanifest"];
self.addEventListener("install", event => event.waitUntil(
  caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())
));
self.addEventListener("activate", event => event.waitUntil(
  caches.keys().then(names => Promise.all(names.filter(name => name.startsWith("dab-shell-") && name !== CACHE).map(name => caches.delete(name))))
    .then(() => self.clients.claim())
));
self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;
  if (event.request.mode === "navigate") {
    event.respondWith((async () => {
      try {
        const response = await fetch(event.request, { cache: "no-store" });
        if (response.ok && (url.pathname === "/" || url.pathname === "/index.html")) {
          const copy = response.clone();
          await caches.open(CACHE).then(cache => cache.put("/", copy)).catch(() => {});
        }
        return response;
      } catch (error) {
        const cached = await caches.open(CACHE).then(cache => cache.match("/"));
        if (cached) return cached;
        throw error;
      }
    })());
    return;
  }
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const cached = await cache.match(event.request);
    if (cached) return cached;
    const response = await fetch(event.request);
    if (response.ok && url.pathname.startsWith("/static/")) {
      await cache.put(event.request, response.clone()).catch(() => {});
    }
    return response;
  })());
});
