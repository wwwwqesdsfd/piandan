"use strict";

const cacheName = "personal-video-mobile-v15";
const indexPath = "/mobile/index.html";
const assets = [
  indexPath, "/mobile/app.js", "/mobile/library.js", "/mobile/style.css", "/mobile/manifest.webmanifest",
  "/mobile/icon-192.png", "/mobile/icon-512.png", "/mobile/platforms.svg"
];

self.addEventListener("install", event => {
  event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(assets)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(key => key.startsWith("personal-video-mobile-") && key !== cacheName)
      .map(key => caches.delete(key)));
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin) return;
  const entry = url.pathname === indexPath || url.pathname === "/mobile/";
  if (!entry && !assets.includes(url.pathname)) return;
  event.respondWith((async () => {
    // Share targets may carry private text in their query. Never cache or forward that query.
    const canonical = entry ? indexPath : url.pathname;
    const cache = await caches.open(cacheName);
    const stored = await cache.match(canonical);
    return stored || fetch(canonical, { credentials: "same-origin", redirect: "error" });
  })());
});
