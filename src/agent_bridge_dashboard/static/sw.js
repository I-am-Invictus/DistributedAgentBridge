const CACHE = "dab-shell-p0-controls-1";
const SHELL = ["/", "/static/app.css?v=p0-controls-1", "/static/app.js?v=p0-controls-1", "/static/p0-session.js?v=p0-controls-1", "/static/project-workspace.js?v=p0-controls-1", "/static/icon.svg", "/manifest.webmanifest"];
self.addEventListener("install", event => event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL))));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;
  event.respondWith(caches.match(event.request).then(cached => cached || fetch(event.request)));
});
