// Offline shell only. NEVER cache API, auth, or private/financial pages.
const CACHE = 'building-shell-v3';
const SHELL = ['/offline', '/manifest.webmanifest', '/static/icon.svg', '/static/icon-192.png', '/static/icon-512.png',
  '/static/fonts/vazirmatn-arabic-400.woff2', '/static/fonts/vazirmatn-arabic-700.woff2',
  '/static/fonts/vazirmatn-latin-400.woff2', '/static/fonts/vazirmatn-latin-700.woff2'];
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)));
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(caches.keys().then((keys) =>
    Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  const isShell = SHELL.includes(url.pathname);
  if (e.request.method !== 'GET' || !isShell) {
    // Network-only for everything else (pages, /api, files): financial and
    // personal data must never be served from a cache. Navigation falls
    // back to the offline page when the network is gone.
    if (e.request.mode === 'navigate') {
      e.respondWith(fetch(e.request).catch(() => caches.match('/offline')));
    }
    return;
  }
  e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request)));
});
