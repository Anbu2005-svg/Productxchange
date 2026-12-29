// ProductXchange Progressive Web App Service Worker (v5.0)
const CACHE_NAME = "px-pwa-v5";
const STATIC_PRECACHE = [
  "/offline.html",
  "/offline.js",
  "/manifest.json",
  "/icons/icon.svg",
  "/icons/icon-192x192.png",
  "/icons/icon-512x512.png",
  "/icons/apple-touch-icon.png",
];

// Install: precache offline fallback and essential app shell
self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(STATIC_PRECACHE))
      .then(() => self.skipWaiting())
  );
});

// Activate: clean up outdated legacy caches
self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((key) => key.startsWith("px-pwa-") && key !== CACHE_NAME).map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

// Fetch: Strategy depending on request type
self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);

  if (request.method !== "GET" || url.origin !== self.location.origin || request.headers.has("Authorization")) {
    return;
  }

  // Cache public assets only. Navigation and API responses may contain private data.
  const isStatic = !url.search && (
    STATIC_PRECACHE.includes(url.pathname) ||
    url.pathname.startsWith("/_next/static/") ||
    url.pathname.startsWith("/icons/")
  );
  if (isStatic) {
    event.respondWith((async () => {
      const cache = await caches.open(CACHE_NAME);
      const cached = await cache.match(request);
      if (cached) return cached;
      const response = await fetch(request);
      if (response.status === 200 && !response.redirected &&
          !/private|no-store/i.test(response.headers.get("Cache-Control") || "")) {
        await cache.put(request, response.clone()).catch(() => {});
      }
      return response;
    })());
    return;
  }

  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(async () => {
        const offlinePage = await caches.match("/offline.html", { cacheName: CACHE_NAME });
        return offlinePage || new Response("Offline", { status: 503 });
      })
    );
  }
});

// Push notification handling
self.addEventListener("push", (event) => {
  let data = {
    title: "ProductXchange Notification",
    body: "You have a new update on ProductXchange.",
    url: "/deals",
    icon: "/icons/icon-192x192.png",
  };

  try {
    if (event.data) {
      const parsed = event.data.json();
      data = { ...data, ...parsed };
    }
  } catch {
    if (event.data) {
      data.body = event.data.text();
    }
  }

  const options = {
    body: data.body,
    icon: data.icon || "/icons/icon-192x192.png",
    badge: "/icons/icon-192x192.png",
    vibrate: [100, 50, 100],
    data: {
      url: data.url || data.link || "/deals",
    },
    actions: [
      { action: "open", title: "View Update" },
      { action: "dismiss", title: "Dismiss" },
    ],
  };

  event.waitUntil(self.registration.showNotification(data.title, options));
});

// Notification click interaction
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const rawUrl = event.notification.data?.url || "/deals";
  let targetUrl = "/deals";
  if (typeof rawUrl === "string" && !/[\u0000-\u001f\u007f\\]/.test(rawUrl) && rawUrl.startsWith("/") && !rawUrl.startsWith("//")) {
    try {
      const parsed = new URL(rawUrl, self.location.origin);
      if (parsed.origin === self.location.origin) {
        targetUrl = `${parsed.pathname}${parsed.search}${parsed.hash}`;
      }
    } catch {
      targetUrl = "/deals";
    }
  }

  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        if (client.url === new URL(targetUrl, self.location.origin).href && "focus" in client) {
          return client.focus();
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
    })
  );
});
