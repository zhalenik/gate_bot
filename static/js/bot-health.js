(() => {
    const host = document.querySelector('[data-bot-health]');
    if (!host) return;
    const labels = {ok:'Доступен',off:'Выключен',error:'Недоступен',unknown:'Ожидание проверки',delayed:'Задержка доставки webhook',queued:'У Telegram есть очередь обновлений'};
    async function refresh() {
        let services = {};
        try {
            const response = await fetch('/admin/api/bot-health', {cache:'no-store'});
            if (response.ok) services = await response.json();
        } catch { /* Show an unknown state until the next sample. */ }
        for (const badge of host.children) {
            const value = services[badge.dataset.service] || {state:'unknown'};
            badge.dataset.state = value.state;
            const name = {telegram:'Telegram',max:'MAX',proxy:'Прокси Telegram'}[badge.dataset.service];
            const timing = Number.isFinite(value.ms) ? value.ms + ' мс' : '';
            badge.querySelector('small').textContent = timing;
            const status = value.state === 'ok' && badge.dataset.service !== 'proxy' ? 'API доступен, обработчик запущен' : labels[value.state];
            badge.title = name + ' · ' + status + (timing ? ' · HTTPS через прокси ' + timing : '');
            badge.setAttribute('aria-label', badge.title);
        }
    }
    refresh();
    setInterval(() => { if (!document.hidden) refresh(); }, 60000);
})();
