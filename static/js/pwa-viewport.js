(() => {
  const mode = matchMedia('(display-mode: standalone)');
  const meta = document.querySelector('meta[name="viewport"]');
  const original = meta.content;
  const installed = () => mode.matches || navigator.standalone === true;
  function update() {
    document.documentElement.classList.toggle('installed-viewport', installed());
    meta.content = original + (installed() ? ', maximum-scale=1, user-scalable=no' : '');
  }
  update();
  mode.addEventListener('change', update);
  // WebKit can allow a pinch despite the viewport maximum, or leave the root
  // scrolled after dismissing the keyboard. Only the inner page should scroll.
  document.addEventListener('gesturestart', event => {
    if (installed()) event.preventDefault();
  }, {passive:false});
  function restoreOrigin() {
    if (installed() && (window.scrollY || window.scrollX) &&
        !document.activeElement?.matches('input,select,textarea,[contenteditable=true]')) {
      window.scrollTo(0, 0);
    }
  }
  window.visualViewport?.addEventListener('resize', restoreOrigin);
  document.addEventListener('focusout', () => requestAnimationFrame(restoreOrigin));
})();
