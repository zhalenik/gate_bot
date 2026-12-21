'use strict';
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
  const request = event.request, url = new URL(request.url);
  if (request.mode !== 'navigate' || request.method !== 'GET' || url.origin !== location.origin || !url.pathname.startsWith('/office/')) return;
  event.respondWith(fetch(request,{cache:'no-store'}).catch(() => new Response(
    '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Кабинет филиала</title><p>Отсутствует подключение к интернету</p><script>addEventListener("online",()=>location.reload())</script></html>',
    {status:503,headers:{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'}})));
});
function destination(value) {
  return typeof value === 'string' && (/^\/(?:office\/messages|admin\/client-messages)\?thread=[a-zA-Z0-9_-]{1,80}$/.test(value) ||
    value === '/admin/notifications') ? value : '/office/notifications';
}
self.addEventListener('push', event => {
  let payload; try { payload = event.data?.json(); } catch {}
  event.waitUntil(self.registration.showNotification('GateBot · Кабинет',{
    body:'В кабинете появилось новое событие.',
    icon:'/ui/branding/default/icon-192.png',data:{url:destination(payload?.url)}}));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  const target = new URL(destination(event.notification.data?.url),location.origin).href;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({type:'window',includeUncontrolled:true});
    // Older home-screen shortcuts subscribed on a desktop cabinet page.
    // A mobile notification still needs to open inside the service worker scope.
    const url = new URL(target);
    if(url.pathname.startsWith('/admin/') && (/Android|iPhone|iPad|iPod|Mobile/i.test(self.navigator.userAgent) ||
      windows.some(client => new URL(client.url).pathname.startsWith('/office/')))) {
      url.pathname = url.pathname === '/admin/client-messages' ? '/office/messages' : '/office/notifications';
    }
    for (const client of windows) {
      const current = new URL(client.url);
      if (current.origin===location.origin && current.pathname.startsWith(url.pathname.startsWith('/admin/')?'/admin/':'/office/')) {
        const navigated = await client.navigate(url.href); return (navigated || client).focus();
      }
    }
    return self.clients.openWindow(url.href);
  })());
});
