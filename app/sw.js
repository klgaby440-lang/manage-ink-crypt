const CACHE_NAME = "manageink-shell-v13";
const APP_SHELL = [
  "/",
  "/app-static/manifest.webmanifest",
  "/app-static/offline.js",
  "/app-static/business.js",
  "/app-static/llink-bridge.js",
  "/app-static/stock-navigation.js",
  "/app-static/sync.js",
  "/app-static/icons/manageink.svg"
];

self.addEventListener("install", event => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.addAll(APP_SHELL);
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(key => key.startsWith("manageink-shell-") && key !== CACHE_NAME)
      .map(key => caches.delete(key)));
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname.startsWith("/api/")) return;

  if (request.mode === "navigate") {
    event.respondWith((async () => {
      try {
        const response = await fetch(request);
        if (response && response.ok) {
          const cache = await caches.open(CACHE_NAME);
          await cache.put("/", response.clone());
        }
        return response;
      } catch (error) {
        const cached = await caches.match("/");
        if (cached) return cached;
        return new Response("ManageInk est hors ligne. Ouvrez l'application une première fois avec une connexion Internet.", {
          status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" }
        });
      }
    })());
    return;
  }

  if (url.pathname.startsWith("/app-static/")) {
    event.respondWith((async () => {
      const cache = await caches.open(CACHE_NAME);

      // Les scripts et le manifeste sont vérifiés sur le réseau en priorité :
      // une ancienne version de l'interface ne doit pas rester bloquée dans le cache.
      const mustRefresh = url.pathname.endsWith("/offline.js") ||
        url.pathname.endsWith("/business.js") ||
        url.pathname.endsWith("/llink-bridge.js") ||
        url.pathname.endsWith("/stock-navigation.js") ||
        url.pathname.endsWith("/sync.js") ||
        url.pathname.endsWith("/manifest.webmanifest");

      if (mustRefresh) {
        try {
          const response = await fetch(request, { cache: "no-store" });
          if (response && response.ok) await cache.put(request, response.clone());
          return response;
        } catch (error) {
          const cached = await cache.match(request);
          return cached || new Response("Ressource indisponible hors ligne.", {
            status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" }
          });
        }
      }

      const cached = await cache.match(request);
      if (cached) return cached;
      try {
        const response = await fetch(request);
        if (response && response.ok) await cache.put(request, response.clone());
        return response;
      } catch (error) {
        return new Response("Ressource indisponible hors ligne.", {
          status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" }
        });
      }
    })());
  }
});

