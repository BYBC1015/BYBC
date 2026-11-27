/* One destination policy for server pages, retained links and workspace panels. */
(() => {
  'use strict';
  const settings = {members:'connections', control:'connections', 'codex-projects':'connections', 'codex-workspaces':'connections', settings:'project'};
  const archive = new Set(['tasks', 'project-memory', 'memory']);
  const tabs = new Set(['project', 'connections', 'models', 'appearance']);
  const mount = new URL('../', document.currentScript.src);
  const projectPath = /^projects\/[\w-]+(?:\/conversations\/\d+)?\/?$/;
  function settingsTab(hash) {
    const value = String(hash || '').replace(/^#/, '');
    if (Object.prototype.hasOwnProperty.call(settings, value)) return settings[value];
    const tab = value.startsWith('settings=') ? value.slice(9) : '';
    return tabs.has(tab) ? tab : '';
  }
  function destination(value) {
    const url = new URL(value, location.href);
    if (url.origin !== mount.origin || !url.pathname.startsWith(mount.pathname) ||
        !projectPath.test(url.pathname.slice(mount.pathname.length))) return url;
    const fragment = url.hash.slice(1), tab = settingsTab(url.hash);
    if (fragment === 'files' || tab) {
      url.searchParams.delete('view');
      url.hash = fragment === 'files' ? 'files' : 'settings=' + tab;
    } else if (archive.has(fragment)) url.searchParams.set('view', 'archive');
    return url;
  }
  function upgradeLinks(root = document) {
    for (const link of root.querySelectorAll('a[href]')) {
      try { const target = destination(link.href); if (target.href !== link.href) link.href = target.href; } catch (_) {}
    }
  }
  window.HubNavigation = {destination, settingsTab, upgradeLinks};
  // WebView2's cached document has no fragment. Restore only this tab's exact workspace and account.
  const viewer = document.documentElement.dataset.hubViewer;
  if (viewer && projectPath.test(location.pathname.slice(mount.pathname.length))) {
    const key = 'hub.workspace.panel.' + mount.pathname + viewer;
    const address = location.pathname + location.search;
    const offline = document.documentElement.dataset.hubOffline === 'true';
    const panel = hash => hash === '#files' || !!settingsTab(hash);
    try {
      const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
      if ((offline || saved?.reconnecting) && !location.hash && saved?.address === address && panel(saved.hash)) {
        history.replaceState(history.state, '', address + saved.hash);
      }
      sessionStorage.removeItem(key);
      window.addEventListener('pagehide', () => {
        if (panel(location.hash)) sessionStorage.setItem(key, JSON.stringify({address, hash:location.hash, reconnecting:offline}));
        else sessionStorage.removeItem(key);
      });
    } catch {}
  }
  const target = destination(location.href);
  if (target.href !== location.href) { location.replace(target.href); return; }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => upgradeLinks(), {once:true});
  else upgradeLinks();
})();
