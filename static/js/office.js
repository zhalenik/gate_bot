(() => {
  'use strict';
  const installed = () => matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  const names = JSON.parse(document.currentScript.dataset.names || '{}');
  // Only navigation is scoped. Fetch calls and downloads still use their original APIs.
  function officeURL(value) {
    let url;
    try { url = new URL(value, location.href); } catch { return value; }
    if(url.origin !== location.origin || !url.pathname.startsWith('/admin/')) return value;
    const path = url.pathname.slice('/admin/'.length);
    const dynamicPage = /^people\/[\w-]+(?:\/roles|\/token\/revoke)?$|^documents\/[\w-]+$/.test(path);
    if (!Object.hasOwn(names, path) && !dynamicPage) return value;
    url.pathname = '/office/' + (dynamicPage ? path : names[path]);
    return url.pathname + url.search + url.hash;
  }
  window.gateBotOfficeURL = officeURL;
  function route(link) {
    if(!link || link.hasAttribute('data-office-desktop') || link.hasAttribute('download')) return;
    const key = link.tagName === 'FORM' ? 'action' : 'href';
    const current = link.getAttribute(key);
    if(!current) return;
    const target = officeURL(current);
    if(target !== current) {
      link.setAttribute(key, target);
      link.removeAttribute('target');
    }
  }
  document.querySelectorAll('a[href],form[action]').forEach(route);
  document.addEventListener('click', event => route(event.target.closest('a[href]')), true);
  document.addEventListener('submit', event => route(event.target), true);
  let installPrompt;
  window.addEventListener('beforeinstallprompt', event => { event.preventDefault(); installPrompt = event; });
  const menu = document.querySelector('.office-menu');
  const search = menu?.querySelector('[data-office-search]');
  function filterMenu() {
    const term = search.value.trim().toLocaleLowerCase('ru-RU');
    let found = false;
    for (const section of menu.querySelectorAll('section')) {
      let any = false;
      for (const action of section.querySelectorAll('a,button')) {
        const hidden = installed() && action.matches('[data-office-desktop],[data-install-office]');
        action.hidden = hidden || !action.textContent.toLocaleLowerCase('ru-RU').includes(term);
        if (!action.hidden) any = true;
      }
      section.hidden = !any;
      if(any) found = true;
    }
    menu.querySelector('[data-office-empty]').hidden = found;
    menu.querySelector('.office-menu-items').scrollTop = 0;
  }
  search?.addEventListener('input', filterMenu);
  // The native toggle event can arrive after the first input in the search box.
  menu?.addEventListener('toggle', () => {
    if (!menu.open) search.value = '';
    filterMenu();
  });
  document.addEventListener('click', event => { if(menu?.open && !menu.contains(event.target)) menu.open=false; });
  document.addEventListener('keydown', event => {
    if(event.key==='Escape' && menu?.open){menu.open=false;menu.querySelector('summary').focus();}
  });
  const hint=document.querySelector('[data-install-hint]');
  const installButtons=document.querySelectorAll('[data-install-office]');
  const touchBrowser=navigator.userAgentData?.mobile || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent) ||
    (navigator.platform==='MacIntel' && navigator.maxTouchPoints>1);
  function showInstall(){
    let dismissed=false;
    try { dismissed=localStorage.getItem('office.install.dismissed')==='1'; } catch {}
    if(hint) hint.hidden=installed() || !touchBrowser || dismissed;
    installButtons.forEach(button=>{button.hidden=installed();});
  }
  document.querySelector('[data-dismiss-install]')?.addEventListener('click',()=>{
    hint.hidden=true;
    try { localStorage.setItem('office.install.dismissed','1'); } catch {}
  });
  showInstall(); window.addEventListener('appinstalled',()=>{ if(hint)hint.hidden=true; installButtons.forEach(button=>{button.hidden=true;}); });
  for(const button of installButtons) button.addEventListener('click', async () => {
    if(menu) menu.open=false;
    if (installPrompt) { await installPrompt.prompt(); installPrompt = null; }
    else document.querySelector('[data-office-install-dialog]').showModal();
  });
  if (window.isSecureContext && 'serviceWorker' in navigator) {
    navigator.serviceWorker.register('/office/sw.js', {scope:'/office/',updateViaCache:'none'}).catch(() => {});
  }
})();
