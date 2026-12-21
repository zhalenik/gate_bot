'use strict';
(() => {
    const key = document.currentScript.dataset.guideKey;
    const storageKey = 'gatebot:branch-setup:' + key;
    const start = document.getElementById('startBranchTour');
    const settings = document.getElementById('branchSettingsForm');
    const targets = {
        phones:'branchPhoneList', gates:'addSettingsButton', access:'settingsPassHours',
        notifications:'settingsClientNotifications', general:'settingsName'
    };
    let guide, dialog, index, loading = false;
    let seen = false;
    try { seen = localStorage.getItem(storageKey) === 'seen'; } catch {}

    function dismiss() {
        try { if (key) localStorage.setItem(storageKey, 'seen'); } catch {}
        seen = true;
        dialog.close();
    }

    function display(position) {
        const {steps, intro, revision} = guide;
        if (position >= steps.length) return dismiss();
        const step = position < 0 ? intro : steps[position];
        const [endpoint, tab] = (step.endpoint || '').split('#');
        const path = endpoint && window.gateBotOfficeURL ? window.gateBotOfficeURL(endpoint) : endpoint;
        if (path && path !== location.pathname) {
            // The server only publishes destinations from its list of branch cabinet pages.
            location.replace(path + (window.gateBotOfficeURL ? '' : '?view=desktop') + '#tour-' + revision + '-' + position);
            return;
        }
        index = position;
        document.querySelector('.branch-tour-target')?.classList.remove('branch-tour-target');
        let text = step.text;
        if (tab && settings) {
            document.getElementById('branch-tab-' + tab)?.click();
            const target = document.getElementById(targets[tab] || 'branch-panel-' + tab);
            target?.classList.add('branch-tour-target');
            target?.scrollIntoView({block:'center'});
            if (tab === 'phones' && target?.children.length) {
                text += '\n\n' + Array.from(target.children, row => row.innerText.trim().replace(/\n+/g, ' — ')).join('\n');
            }
        }
        const introShown = index < 0;
        dialog.dataset.arrow = step.arrow || 'none';
        dialog.style.setProperty('--guide-x', (step.x ?? 50) / 100);
        dialog.style.setProperty('--guide-y', (step.y ?? 50) / 100);
        dialog.querySelector('small').textContent = introShown ? 'Гид по настройке' : 'Шаг ' + (index + 1) + ' из ' + steps.length;
        dialog.querySelector('h2').textContent = step.title;
        dialog.querySelector('p').textContent = text;
        dialog.querySelector('[data-back]').hidden = index <= 0;
        const next = dialog.querySelector('[data-next]');
        next.textContent = introShown ? 'Начать' : index === steps.length - 1 ? 'Готово' : 'Далее';
        if (!dialog.open) dialog.showModal();
        next.focus({preventScroll:true});
        dialog.querySelector('.tour-copy').scrollTop = 0;
    }

    function open(position) {
        dialog = document.createElement('dialog');
        dialog.className = 'branch-tour';
        dialog.setAttribute('aria-labelledby','branchTourTitle');
        dialog.setAttribute('aria-describedby','branchTourBody');
        dialog.innerHTML = '<div class="tour-copy" aria-live="polite"><small></small><h2 id="branchTourTitle"></h2><p id="branchTourBody"></p></div><div class="action-buttons"><button type="button" class="btn-action" data-close>Закрыть</button><button type="button" class="btn-action" data-back>Назад</button><button type="button" class="btn-primary" data-next>Далее</button></div>';
        dialog.querySelector('[data-next]').onclick = () => display(index + 1);
        dialog.querySelector('[data-back]').onclick = () => display(index - 1);
        dialog.querySelector('[data-close]').onclick = dismiss;
        dialog.addEventListener('cancel', event => {event.preventDefault(); dismiss();});
        dialog.addEventListener('close', () => {
            document.querySelector('.branch-tour-target')?.classList.remove('branch-tour-target');
            dialog.remove();
        }, {once:true});
        document.body.append(dialog);
        display(position);
    }

    async function launch(match) {
        if (loading || dialog?.open) return;
        loading = true;
        try {
            const response = await fetch('/admin/api/setup-guide');
            if (!response.ok) throw new Error();
            guide = await response.json();
            if (match) history.replaceState(history.state,'',location.pathname + location.search);
            if (!guide.steps.length) {
                if (match && start) GateBotForms.show(start, 'Гид для вашего филиала пока не настроен.');
                return;
            }
            const destination = Number(match?.[2]);
            const resume = Number(match?.[1]) === guide.revision && destination < guide.steps.length;
            open(!match ? -1 : resume ? destination : 0);
        } catch {
            if (match && start) GateBotForms.show(start, 'Не удалось загрузить гид. Попробуйте ещё раз.');
        } finally {
            loading = false;
        }
    }

    function ready() {
        if (settings && settings.dataset.ready !== 'true') return;
        document.removeEventListener('gatebot:branch-settings-loaded', ready);
        start?.addEventListener('click', () => launch([]));
        const match = /^#tour(?:-(\d+)-(\d+))?$/.exec(location.hash);
        if (match || (key && !seen && !location.hash)) launch(match);
    }
    if (settings) document.addEventListener('gatebot:branch-settings-loaded',ready);
    ready();
})();
