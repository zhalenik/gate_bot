'use strict';
(() => {
    const key = document.currentScript.dataset.guideKey;
    const storageKey = 'gatebot:branch-setup:' + key;
    let seen = false;
    try { seen = localStorage.getItem(storageKey) === 'seen'; } catch {}
    const steps = [
        ['phones', '#branchPhoneList', 'Разрешите звонки от GateBot', 'Передайте номера с пометкой «Звонки на ворота» управляющей компании или добавьте их в список доверенных номеров контроллера.'],
        ['gates', '#addSettingsButton', 'Добавьте ворота', 'Для каждой точки въезда добавьте кнопку, укажите её название и номер контроллера. Перетащите кнопки в нужном порядке и сохраните настройки.'],
        ['access', '#settingsPassHours', 'Укажите время доступа', 'Выберите срок временного пропуска и рабочие часы филиала.'],
        ['notifications', '#settingsClientNotifications', 'Настройте выдачу и уведомления', 'Выберите, как сообщать клиентам о пропусках и нужно ли автоматически одобрять их запросы.']
    ];
    const settings = document.getElementById('branchSettingsForm');
    let dialog, heading, body, next, back, marker, index;
    function dismiss() {
        try { if (key) localStorage.setItem(storageKey, 'seen'); } catch {}
        seen = true;
        dialog?.close();
    }
    function showStep() {
        const [tab, selector, title, copy] = steps[index];
        document.querySelector('[data-branch-tab="' + tab + '"]').click();
        const target = document.querySelector(selector);
        target.scrollIntoView({block:'center'});
        marker.textContent = 'Шаг ' + (index + 1) + ' из ' + steps.length;
        heading.textContent = title;
        body.textContent = copy;
        back.hidden = index === 0;
        next.textContent = index === steps.length - 1 ? 'Готово' : 'Далее';
        dialog.classList.add('branch-tour-step');
        document.querySelector('.branch-tour-target')?.classList.remove('branch-tour-target');
        target.classList.add('branch-tour-target');
        if (index === 0 && target.textContent) body.textContent += ' ' + Array.from(target.children, row => row.innerText.trim().replace(/\n+/g, ' — ')).join('. ');
    }
    function open(intro) {
        if (dialog?.open) return;
        dialog = document.createElement('dialog');
        dialog.className = 'branch-tour';
        dialog.setAttribute('aria-labelledby','branchTourTitle');
        dialog.innerHTML = '<small></small><h2 id="branchTourTitle"></h2><p></p><div class="action-buttons"><button type="button" class="btn-action" data-close>Закрыть</button><button type="button" class="btn-action" data-back>Назад</button><button type="button" class="btn-primary" data-next>Далее</button></div>';
        [marker,heading,body] = dialog.querySelectorAll('small,h2,p');
        back = dialog.querySelector('[data-back]');
        next = dialog.querySelector('[data-next]');
        dialog.querySelector('[data-close]').onclick = dismiss;
        dialog.addEventListener('cancel', event => {event.preventDefault(); dismiss();});
        dialog.addEventListener('close', () => {
            document.querySelector('.branch-tour-target')?.classList.remove('branch-tour-target');
            dialog.remove();
        }, {once:true});
        document.body.append(dialog);
        index = intro ? -1 : 0;
        if (intro) {
            heading.textContent = 'Настроить въезд в филиал';
            body.textContent = 'Гид покажет номера для управляющей компании, кнопки ворот и часы работы пропусков.';
            next.textContent = 'Начать';
            back.hidden = true;
        } else showStep();
        next.onclick = () => {
            if (!settings) { location.assign('/admin/settings?view=desktop#tour'); return; }
            if (++index >= steps.length) dismiss();
            else showStep();
        };
        back.onclick = () => { if (index > 0) {index--;showStep();} };
        dialog.showModal();
    }
    if (settings) {
        document.getElementById('startBranchTour')?.addEventListener('click', () => open(false));
        function ready() {
            if (settings.dataset.ready !== 'true') return;
            document.removeEventListener('gatebot:branch-settings-loaded', ready);
            if (location.hash === '#tour') open(false);
            else if (key && !seen && !location.hash) open(true);
        }
        document.addEventListener('gatebot:branch-settings-loaded',ready);
        ready();
    } else if (key && !seen) open(true);
})();
