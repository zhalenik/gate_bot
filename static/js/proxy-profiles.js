'use strict';
(() => {
    const root = document.getElementById('proxyProfiles');
    if (!root) return;
    const dialog = root.querySelector('dialog'), form = dialog.querySelector('form');
    const lines = form.elements.lines, formError = dialog.querySelector('[role=alert]');
    const note = root.querySelector('[role=status]'), table = root.querySelector('tbody');
    const controls = Object.fromEntries([...root.querySelectorAll('[data-proxy]')].map(button => [button.dataset.proxy, button]));
    const timings = new Map(), cells = new Map();
    let rows = [], busy = false, scanController = null, lastScan = 0, proxyEnabled = false;

    async function request(body, signal) {
        const controller = new AbortController();
        const cancel = () => controller.abort();
        const timeout = setTimeout(cancel, 12000);
        signal?.addEventListener('abort', cancel, {once:true});
        if (signal?.aborted) cancel();
        try {
            const options = {cache:'no-store', credentials:'same-origin', signal:controller.signal};
            if (body) Object.assign(options, {
                method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},
                body:JSON.stringify(body)
            });
            const response = await fetch('/admin/api/system-settings/proxies', options);
            const data = await response.json().catch(() => ({}));
            const checking = body?.action === 'check_batch';
            const valid = checking ? data?.results && typeof data.results === 'object' && !Array.isArray(data.results)
                                   : Array.isArray(data?.profiles);
            if (!response.ok || !valid) {
                const error = Error(data?.message || 'Не удалось получить ответ GateBot');
                error.status = response.status;
                throw error;
            }
            if (!checking) {
                rows = data.profiles;
                proxyEnabled = data.enabled;
                render();
            }
            return data;
        } catch (error) {
            if (error.name === 'AbortError' && !signal?.aborted) throw Error('GateBot не ответил вовремя. Повторите проверку.');
            throw error;
        } finally {
            clearTimeout(timeout);
            signal?.removeEventListener('abort', cancel);
        }
    }

    function updateControls() {
        controls.check.disabled = controls.clear.disabled = controls.prune.disabled = busy || !rows.length;
        controls.add.disabled = busy;
        controls.stop.hidden = !scanController;
        table.querySelectorAll('button').forEach(button => { button.disabled = busy || button.hasAttribute('aria-current'); });
    }

    function updateTiming(id) {
        const value = timings.get(id), cell = cells.get(id);
        if (!cell) return;
        const labels = {down:'Недоступен', unknown:'Не проверен', pending:'Проверяем…'};
        cell.textContent = value?.state === 'ok' ? value.ms + ' мс' : labels[value?.state] || '—';
    }

    function rowButton(action, row, label) {
        const button = document.createElement('button');
        button.className = 'btn-action';
        button.textContent = label;
        button.type = 'button';
        if (action === 'select' && row.active) button.setAttribute('aria-current', 'true');
        button.addEventListener('click', () => run(async () => {
            await request({action, id:row.id});
            if (action === 'select') note.textContent = proxyEnabled
                ? 'Telegram использует ' + row.address
                : 'Сервер выбран. Включите «Использовать прокси» в настройках Telegram Bot.';
            else {
                timings.delete(row.id);
                lastScan = 0;
                note.textContent = 'Профиль удалён.';
            }
        }));
        return button;
    }

    function render() {
        cells.clear();
        table.replaceChildren();
        const selected = rows.find(row => row.active);
        const status = root.querySelector('[data-current-proxy]');
        status.hidden = !selected;
        status.textContent = selected ? (proxyEnabled ? 'Используется · ' : 'Выбран · прокси выключен · ') + selected.address : '';
        for (const row of rows) {
            const tr = table.insertRow();
            if (row.active) tr.classList.add('proxy-current');
            tr.insertCell().textContent = row.address;
            cells.set(row.id, tr.insertCell());
            updateTiming(row.id);
            const actions = document.createElement('div');
            actions.className = 'proxy-row-actions';
            actions.append(rowButton('select', row, row.active ? 'Выбран' : 'Применить'), rowButton('remove', row, 'Удалить'));
            tr.insertCell().append(actions);
        }
        if (!rows.length) {
            const empty = table.insertRow().insertCell();
            empty.colSpan = 3;
            empty.textContent = 'Пока нет сохранённых серверов.';
        }
        updateControls();
    }

    function showFormError(message) {
        formError.textContent = message;
        formError.hidden = !message;
        if (message) {
            lines.setAttribute('aria-invalid', 'true');
            lines.focus();
        } else lines.removeAttribute('aria-invalid');
    }

    async function run(work, inDialog=false) {
        if (busy) return;
        busy = true;
        updateControls();
        form.querySelector('button[type=submit], .btn-primary').disabled = true;
        try {
            if (inDialog) showFormError('');
            else note.textContent = '';
            await work();
        } catch (error) {
            if (inDialog && dialog.open) showFormError(error.message);
            else note.textContent = error.message;
        } finally {
            busy = false;
            form.querySelector('.btn-primary').disabled = false;
            updateControls();
        }
    }

    async function checkAll() {
        lastScan = 0;
        const ids = rows.map(row => row.id);
        scanController = new AbortController();
        const signal = scanController.signal;
        updateControls();
        try {
            for (let offset = 0; offset < ids.length; offset += 3) {
                const batch = ids.slice(offset, offset + 3);
                note.textContent = 'Проверено ' + offset + ' из ' + ids.length;
                batch.forEach(id => { timings.set(id, {state:'pending'}); updateTiming(id); });
                let results = {};
                try {
                    ({results} = await request({action:'check_batch', ids:batch}, signal));
                } catch (error) {
                    if ([401,403].includes(error.status)) throw error;
                } finally {
                    batch.forEach(id => { timings.set(id, results[id] || {state:'unknown'}); updateTiming(id); });
                }
                if (signal.aborted) {
                    note.textContent = 'Проверка остановлена.';
                    return false;
                }
            }
            lastScan = Date.now();
            const count = state => ids.filter(id => timings.get(id)?.state === state).length;
            note.textContent = 'Доступны: ' + count('ok') + ' · Недоступны: ' + count('down') + ' · Не проверены: ' + count('unknown');
            return true;
        } finally {
            scanController = null;
            updateControls();
        }
    }

    root.addEventListener('toggle', () => { if (root.open) run(() => request()); });
    controls.add.onclick = () => { showFormError(''); dialog.showModal(); lines.focus(); };
    form.querySelector('[data-close]').onclick = () => dialog.close();
    lines.addEventListener('input', () => showFormError(''));
    form.onsubmit = event => {
        event.preventDefault();
        run(async () => {
            await request({action:'add', ...Object.fromEntries(new FormData(form))});
            lastScan = 0;
            form.reset();
            dialog.close();
            note.textContent = 'Список серверов сохранён.';
        }, true);
    };
    controls.check.onclick = () => run(checkAll);
    controls.stop.onclick = () => scanController?.abort();
    controls.clear.onclick = () => {
        if (confirm('Удалить все профили прокси?')) run(async () => {
            await request({action:'clear'});
            timings.clear();
            lastScan = 0;
        });
    };
    controls.prune.onclick = () => run(async () => {
        if (Date.now() - lastScan > 60000 && !await checkAll()) return;
        const failed = rows.filter(row => timings.get(row.id)?.state === 'down').map(row => row.id);
        if (!failed.length) { note.textContent = 'Нет серверов с подтверждённой ошибкой для удаления.'; return; }
        if (!confirm('Удалить недоступные серверы (' + failed.length + ')?')) return;
        await request({action:'remove_many', ids:failed});
        failed.forEach(id => timings.delete(id));
        lastScan = 0;
        note.textContent = 'Удалено серверов: ' + failed.length;
    });
})();
