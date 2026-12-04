'use strict';
(() => {
    if (!isSecureContext || !('serviceWorker' in navigator)) return;
    navigator.serviceWorker.register('/person/sw.js', {scope:'/person', updateViaCache:'none'}).catch(() => {});
    const card = document.getElementById('personInstall');
    if (!card) return;
    const mode = matchMedia('(display-mode: standalone)');
    const update = () => { card.hidden = mode.matches || navigator.standalone === true; };
    let prompt;
    addEventListener('beforeinstallprompt', event => { event.preventDefault(); prompt = event; update(); });
    addEventListener('appinstalled', () => { prompt = null; card.hidden = true; });
    mode.addEventListener?.('change', update);
    card.querySelector('[data-install]').onclick = async () => {
        if (prompt) {
            const offer = prompt;
            prompt = null;
            await offer.prompt();
            await offer.userChoice;
            return;
        }
        const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
        const guide = card.querySelector('[data-guide]');
        guide.textContent = ios ? 'В Safari нажмите «Поделиться», затем «На экран Домой» и «Добавить».'
            : 'В меню браузера выберите «Установить приложение» или «Добавить на главный экран».';
        guide.hidden = false;
    };
    update();
})();
