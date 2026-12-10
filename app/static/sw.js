// nook service worker: makes the page installable and shows the last-loaded
// shell when offline. Live data (/api) always goes to the network.
const CACHE = "nook-shell-v2";
const SHELL = ["/", "/static/style.css?v=1", "/static/app.js?v=2", "/static/fonts/fredoka.woff2", "/static/fonts/nunito.woff2"];
self.addEventListener("install", e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/") || url.pathname.startsWith("/img/")) return;
  e.respondWith(fetch(e.request).then(r => {   // network first, keep the shell fresh
    if (r.ok && (url.pathname === "/" || url.pathname.startsWith("/static/"))) {
      const copy = r.clone();
      caches.open(CACHE).then(c => c.put(e.request, copy));
    }
    return r;
  }).catch(() => caches.match(e.request).then(m => m || caches.match("/"))));
});
