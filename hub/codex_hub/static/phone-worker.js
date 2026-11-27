/* Store only the public offline screen. Authenticated pages and API traffic stay on the network. */
const root = new URL(self.registration.scope);
const prefix = 'bybc-hub-phone:' + root.pathname + ':';
const cacheName = prefix + '2.16.0';
const offlineURL = new URL('static/phone-offline.html', root).href;
let recoveryWindow = 0;
self.addEventListener('message', event => {
  if (event.data === 'hub-link-restored' && event.source?.url?.startsWith(root.href)) {
    recoveryWindow = Date.now() + 45000;
    event.ports[0]?.postMessage('ready');
  }
});
self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const response = await fetch(offlineURL, {cache:'reload', credentials:'omit', redirect:'error'});
    if (!response.ok || !(await response.clone().text()).includes('id="hub-offline"')) throw new Error('offline screen unavailable');
    await (await caches.open(cacheName)).put(offlineURL, response);
    await self.skipWaiting();
  })());
});
self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key.startsWith(prefix) && key !== cacheName) await caches.delete(key);
    await self.clients.claim();
  })());
});
self.addEventListener('fetch', event => {
  const request = event.request, url = new URL(request.url);
  if (request.method !== 'GET' || request.mode !== 'navigate' || url.origin !== root.origin || !url.pathname.startsWith(root.pathname)) return;
  const path = url.pathname.slice(root.pathname.length);
  if (!/^(?:|instant-chat\/?|login|inbox|devices|downloads|settings\/notifications\/email|projects\/?|projects\/[\w-]+(?:\/(?:feedback|maintenance|(?:tasks|conversations|agents)\/\d+))?\/?)$/.test(path)) return;
  event.respondWith((async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), Date.now() < recoveryWindow ? 30000 : 6500);
    try {
      const response = await fetch(request.url, {mode:'same-origin', credentials:'same-origin', headers:{Accept:'text/html'}, signal:controller.signal, cache:'no-store'});
      if (response.ok && response.headers.has('X-Hub-Page')) {
        return response.redirected ? Response.redirect(response.url, 302) : response;
      }
      if (response.status >= 400 && response.status < 500 && response.headers.has('X-Hub-Page')) return response;
    } catch {} finally { clearTimeout(timeout); }
    const page = await (await caches.open(cacheName)).match(offlineURL);
    if (!page) return Response.error();
    return new Response(page.body, {headers:{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store','Referrer-Policy':'no-referrer'}});
  })());
});
