/* ATC Ops service worker: push notifications, plus an offline copy of the
 * app shell so the home-screen app opens (and says it's offline) when the
 * tracker is unreachable. API responses are never cached — stale aircraft
 * positions are worse than none. */
'use strict';
const SHELL = 'atc-shell-v4';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== SHELL) await caches.delete(k);
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin || url.pathname.includes('/api/')) return;
  const scope = new URL(self.registration.scope).pathname;
  const shell = url.pathname === scope || /\/(app\.js|app\.css|icon[-\w]*\.(png|svg)|apple-touch-icon\.png|[-\w]+\.woff2)$/.test(url.pathname);
  if (!shell) return;
  // Network first, cache as fallback.
  e.respondWith(fetch(req).then(resp => {
    if (resp.ok) { const copy = resp.clone(); caches.open(SHELL).then(c => c.put(req, copy)); }
    return resp;
  }).catch(() => caches.match(req, {ignoreSearch: true})));
});

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {title: 'ATC Ops', body: e.data ? e.data.text() : ''}; }
  const opts = {
    body: d.body || '',
    tag: d.tag || undefined,
    renotify: !!d.tag,
    icon: 'icon-192.png',
    badge: 'icon-192.png',
    data: {url: d.url || ''},
    timestamp: d.ts ? d.ts * 1000 : Date.now(),
    requireInteraction: d.category === 'emergency' || !!d.urgent,
    vibrate: d.urgent ? [400, 150, 400, 150, 400] : undefined,
  };
  e.waitUntil(self.registration.showNotification(d.title || 'ATC Ops', opts));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const raw = (e.notification.data && e.notification.data.url) || '';
  const target = new URL(raw || './', self.registration.scope).href;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    for (const w of wins) {
      if (w.url.startsWith(self.registration.scope)) {
        try { if (raw && w.navigate) await w.navigate(target); } catch (err) {}
        return w.focus();
      }
    }
    return self.clients.openWindow(target);
  })());
});
