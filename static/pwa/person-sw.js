'use strict';
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
    const url = new URL(event.request.url);
    if (event.request.method !== 'GET' || event.request.mode !== 'navigate' ||
        url.origin !== self.location.origin || !(url.pathname === '/person' || url.pathname.startsWith('/person/'))) return;
    event.respondWith(fetch(event.request, {cache:'no-store'}).catch(() => new Response(
        '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>GateBot</title><p>Отсутствует подключение к интернету</p><script>addEventListener("online",()=>location.reload())</script></html>',
        {status:503, headers:{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'}}
    )));
});
