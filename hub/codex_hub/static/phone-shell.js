(() => {
  'use strict';
  if (document.documentElement.dataset.hubOffline === 'true' || window.pywebview) return;
  const root = new URL('../', document.currentScript.src);
  if ('serviceWorker' in navigator && window.isSecureContext) {
    navigator.serviceWorker.register(new URL('phone-worker.js', root), {scope:root.pathname, updateViaCache:'none'}).catch(() => {});
  }
  const scope = 'hub.phone.' + root.pathname;
  function clearBinding() {
    try { sessionStorage.removeItem(scope + '.viewer'); } catch {}
  }
  if (location.pathname === new URL('login', root).pathname) clearBinding();
  document.addEventListener('submit', event => {
    if (event.target.action !== new URL('logout', root).href) return;
    clearBinding();
    try { localStorage.setItem(scope + '.signout', String(Date.now())); } catch {}
  });
  window.addEventListener('storage', event => { if (event.key === scope + '.signout') clearBinding(); });
})();
