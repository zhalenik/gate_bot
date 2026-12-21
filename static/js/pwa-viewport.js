(() => {
  if (window.top !== window) return;
  const mode = matchMedia('(display-mode: standalone)');
  const meta = document.querySelector('meta[name="viewport"]');
  const original = meta.content;
  const installed = () => mode.matches || navigator.standalone === true;
  const handheld = () => navigator.standalone === true || (navigator.maxTouchPoints > 0 &&
    (matchMedia('(pointer: coarse)').matches || /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)));
  let prompt;
  function landscape() {
    // A soft keyboard can make the viewport wider than tall on an upright phone.
    // Prefer device rotation over the dimensions of the visible window.
    if (screen.orientation?.type) return screen.orientation.type.startsWith('landscape');
    if (typeof window.orientation === 'number') return Math.abs(window.orientation) === 90;
    return screen.width > screen.height;
  }
  function orientationGuard() {
    if (!document.body) return;
    if (!installed() || !handheld() || !landscape()) {
      if (prompt?.open) prompt.close();
      return;
    }
    if (!prompt) {
      prompt = document.createElement('dialog');
      prompt.className = 'pwa-portrait';
      prompt.setAttribute('aria-label', 'Вертикальный режим');
      prompt.textContent = 'Поверните устройство вертикально';
      prompt.addEventListener('cancel', event => event.preventDefault());
      document.body.append(prompt);
    }
    if (!prompt.open && prompt.showModal) prompt.showModal();
  }
  function update() {
    document.documentElement.classList.toggle('installed-viewport', installed());
    meta.content = original + (installed() ? ', maximum-scale=1, user-scalable=no' : '');
    if (installed() && handheld() && screen.orientation?.lock) {
      try { screen.orientation.lock('portrait').then(orientationGuard, orientationGuard); } catch {}
    }
    orientationGuard();
  }
  update();
  mode.addEventListener('change', update);
  screen.orientation?.addEventListener('change', orientationGuard);
  window.addEventListener('orientationchange', orientationGuard);
  window.addEventListener('resize', orientationGuard);
  window.addEventListener('pageshow', orientationGuard);
  document.addEventListener('DOMContentLoaded', orientationGuard);
  // WebKit can allow a pinch despite the viewport maximum, or leave the root
  // scrolled after dismissing the keyboard. Only the inner page should scroll.
  for (const gesture of ['gesturestart', 'gesturechange', 'touchmove']) {
    document.addEventListener(gesture, event => {
      if (installed() && event.cancelable && (gesture !== 'touchmove' || event.touches.length > 1)) event.preventDefault();
    }, {passive:false});
  }
  function restoreOrigin() {
    if (installed() && document.body?.matches('[data-office],.client-pwa-installed') && (window.scrollY || window.scrollX) &&
        !document.activeElement?.matches('input,select,textarea,[contenteditable=true]')) {
      window.scrollTo(0, 0);
    }
  }
  window.visualViewport?.addEventListener('resize', restoreOrigin);
  document.addEventListener('focusout', () => requestAnimationFrame(restoreOrigin));
})();
