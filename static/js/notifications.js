'use strict';
(() => {
    const $ = id => document.getElementById(id);
    const list = $('notificationList');
    if (!list) return;

    const url = '/admin/api/notification-inbox';
    const picker = $('notificationFilterDialog');
    const deletion = $('notificationDeleteDialog');
    const selected = new Set();
    let filter = {events: [], unread: false};
    let inbox = {items: [], types: [], total: 0};
    let busy = false, allMatching = false;

    function element(tag, cls, text) {
        const node = document.createElement(tag);
        node.className = cls;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function icon(kind){
        const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('width','20');svg.setAttribute('height','20');svg.setAttribute('fill','none');svg.setAttribute('stroke','currentColor');svg.setAttribute('stroke-width','1.7');svg.setAttribute('stroke-linecap','round');svg.setAttribute('stroke-linejoin','round');svg.setAttribute('aria-hidden','true');
        const path=document.createElementNS(svg.namespaceURI,'path');path.setAttribute('d',kind==='read'?'m5 12 4 4L19 6':kind.includes('sms')||kind.includes('delivery')?'M4 4h16v12H9l-5 4V4m4 4h8m-8 4h5':kind.includes('gate')?'M5 20V9h5v11M7 9l12-5M16 20v-8m-3 3 3-3 3 3':kind.includes('error')||kind.includes('exhausted')?'M12 8v5m0 4h.01M12 3 2 21h20L12 3':'M12 3a6 6 0 0 0-6 6v5l-2 3h16l-2-3V9a6 6 0 0 0-6-6m-2 17h4');svg.append(path);return svg;
    }

    function fail(message) {
        const area = $('notificationError');
        area.textContent = message;
        area.hidden = false;
        area.scrollIntoView({block: 'nearest'});
    }

    async function request(path, data) {
        const options = {credentials: 'same-origin', cache: 'no-store'};
        if (data) {
            options.method = 'POST';
            options.headers = {'Content-Type': 'application/json',
                'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content};
            options.body = JSON.stringify(data);
        }
        const response = await GateBotForms.fetch(path, options);
        const value = await response.json().catch(() => null);
        if (!response.ok || !value) throw Error(value?.message || 'Не удалось обновить события.');
        return value;
    }

    async function update(operation) {
        if (busy) return;
        busy = true;
        $('notificationView').inert = true;
        $('notificationError').hidden = true;
        list.setAttribute('aria-busy', 'true');
        try {
            await operation();
        } catch (error) {
            fail(error.message);
        } finally {
            $('notificationView').inert = false;
            list.setAttribute('aria-busy', 'false');
            busy = false;
        }
    }

    // The filter snapshot belongs to the first page. Appending a page or
    // receiving a new event must never expand a pending bulk operation.
    async function load(query = filter, cursor = null) {
        const params = new URLSearchParams();
        query.events.forEach(event => params.append('event', event));
        if (query.unread && inbox.types) params.set('unread', '1');
        if (cursor) params.set('cursor', cursor);
        const result = await request(url + (params.size ? '?' + params : ''));
        if (cursor) {
            inbox.items.push(...result.items);
            inbox.next_cursor = result.next_cursor;
        } else {
            filter = query;
            inbox = result;
            clearSelection();
        }
        render();
    }

    function changeFilter(events, unread) {
        const query = {events, unread};
        if (!inbox.snapshot && !inbox.types) {
            // A cached response from before server-side filtering has only one page.
            filter = query;
            render();
        } else {
            update(() => load(query));
        }
    }

    function mutate(path, body) {
        update(async () => {
            await request(path, body);
            clearSelection();
            updateSelection();
            await load();
        });
    }

    function clearSelection() {
        selected.clear();
        allMatching = false;
    }

    function count() {
        return allMatching ? inbox.total : selected.size;
    }

    function updateSelection() {
        const n = count();
        const master = $('selectAllNotifications');
        master.checked = n > 0 && n === inbox.total;
        master.indeterminate = n > 0 && !master.checked;
        $('selectAllLabel').hidden = !inbox.snapshot || !inbox.total;
        $('notificationSelectionCount').textContent = n ? 'Выбрано ' + n + ' из ' + inbox.total
            : (filter.events.length || filter.unread ? 'Все по фильтру' : 'Выбрать все') + ' · ' + inbox.total;
        $('notificationBulk').hidden = !n;
        $('readAllNotifications').hidden = Boolean(filter.events.length || n);
        $('readSelectedNotifications').disabled = allMatching ? !inbox.unread_filtered
            : !inbox.items.some(item => selected.has(item.id) && !item.read);
        for (const box of list.querySelectorAll('input[type=checkbox]')) {
            box.checked = allMatching || selected.has(box.value);
            // A selection spanning unloaded pages cannot be represented by
            // individual IDs. Clear the master selection before picking rows.
            box.disabled = allMatching && (inbox.total > inbox.items.length || inbox.total > 500);
        }
    }

    function selectItem(item, box) {
        if (allMatching) {
            allMatching = false;
            inbox.items.forEach(row => selected.add(row.id));
        }
        if (!box.checked) selected.delete(item.id);
        else if (selected.size < 500) selected.add(item.id);
        else fail('По одному можно отметить до 500 событий. Для всего списка используйте общий флажок.');
        updateSelection();
    }

    function bulk(action) {
        if (!count()) return;
        const scope = allMatching ? {...filter, snapshot: inbox.snapshot} : {ids: [...selected]};
        mutate(url + '/bulk', {action, ...scope});
    }

    $('selectAllNotifications').onchange = event => {
        selected.clear();
        allMatching = event.target.checked;
        updateSelection();
    };
    $('readSelectedNotifications').onclick = () => bulk('read');
    $('deleteSelectedNotifications').onclick = () => {
        const label = allMatching && (filter.events.length || filter.unread) ? 'Все события по фильтру'
            : allMatching ? 'Все мои события' : 'Выбранные события';
        $('notificationDeleteDescription').textContent = label + ' (' + count() + ') будут удалены из вашего списка. Отменить удаление нельзя.';
        deletion.showModal();
    };
    $('cancelNotificationDelete').onclick = () => deletion.close();
    $('confirmNotificationDelete').onclick = () => {
        deletion.close();
        bulk('delete');
    };

    $('notificationFilter').onclick = () => {
        const options = $('notificationTypes');
        options.replaceChildren();
        const types = [...inbox.types].sort((a,b) => a.title.localeCompare(b.title, 'ru'));
        for (const {event, title} of types) {
            const label = element('label', '');
            const box = document.createElement('input');
            box.type = 'checkbox';
            box.value = event;
            box.checked = filter.events.includes(event);
            box.onchange = () => label.classList.toggle('badge', box.checked);
            box.onchange();
            label.append(box, title);
            options.append(label);
        }
        picker.showModal();
        options.scrollTop = 0;
    };
    $('closeNotificationFilter').onclick = () => picker.close();
    $('resetNotificationFilter').onclick = () => {
        picker.close();
        changeFilter([], filter.unread);
    };
    $('applyNotificationFilter').onclick = () => {
        const events = Array.from($('notificationTypes').querySelectorAll('input:checked'), box => box.value);
        picker.close();
        changeFilter(events, filter.unread);
    };

    function renderFilter() {
        $('showAllNotifications').setAttribute('aria-pressed', String(!filter.unread));
        $('showUnreadNotifications').setAttribute('aria-pressed', String(filter.unread));
        $('notificationFilter').disabled = !inbox.types?.length;
        $('notificationFilterCount').hidden = !filter.events.length;
        $('notificationFilterCount').textContent = filter.events.length;
        const chips = $('notificationChips');
        chips.replaceChildren();
        chips.hidden = !filter.events.length;
        for (const code of filter.events) {
            const title = inbox.types.find(type => type.event === code)?.title || code;
            const remove = element('button', 'badge', title + ' ×');
            remove.type = 'button';
            remove.setAttribute('aria-label', 'Убрать фильтр «' + title + '»');
            remove.onclick = () => changeFilter(filter.events.filter(event => event !== code), filter.unread);
            chips.append(remove);
        }
    }

    function deskLinks(content, item) {
        const thread = encodeURIComponent(item.thread_id);
        const actions = element('div', 'notification-links');
        const link = element('a', 'btn-action', 'Перейти к диалогу');
        link.href = (location.pathname.startsWith('/office/') ? '/office/messages' : '/admin/client-messages') + '?thread=' + thread;
        actions.append(link);
        content.append(actions);
        if (item.event !== 'pass_requested' || !item.desk_message_id) return;
        const allow = element('button', 'btn-action', 'Выдать разовый пропуск');
        allow.type = 'button';
        actions.append(allow);
        allow.onclick = () => update(async () => {
            await request('/admin/api/desk/threads/' + thread + '/approve/' + encodeURIComponent(item.desk_message_id), {});
            allow.textContent = 'Пропуск разрешён';
            allow.disabled = true;
        });
    }

    function card(item) {
        const article = element('article', 'notification-item' + (item.read ? '' : ' is-unread'));
        const lines = String(item.text || '').split('\n');
        const title = lines.shift() || inbox.types?.find(type => type.event === item.event)?.title || 'Событие';
        const mark = element('span', 'notification-icon');
        mark.append(icon(item.event || ''));
        const content = element('div', 'notification-content');
        const heading = element('div', 'notification-heading');
        const stamp = new Date(Number(item.created) * 1000);
        const time = element('time', '');
        if (!Number.isNaN(stamp.getTime())) {
            time.dateTime = stamp.toISOString();
            time.textContent = stamp.toLocaleString('ru-RU', {day:'numeric', month:'short', hour:'2-digit', minute:'2-digit'});
        }
        heading.append(element('h2', '', title), time);
        content.append(heading);
        if (lines.length) content.append(element('p', 'notification-text', lines.join('\n')));
        if (item.thread_id && ['pass_requested', 'client_message'].includes(item.event)) deskLinks(content, item);
        if (inbox.snapshot) {
            const label = element('label', 'notification-select');
            const box = document.createElement('input');
            box.type = 'checkbox';
            box.value = item.id;
            box.setAttribute('aria-label', 'Выбрать событие «' + title + '» ' + time.textContent);
            box.onchange = () => selectItem(item, box);
            label.append(box);
            article.append(label);
        }
        article.append(mark, content);
        if (!item.read) {
            const button = element('button','icon-button notification-read');
            button.type = 'button';
            button.title = 'Отметить прочитанным';
            button.setAttribute('aria-label', 'Отметить прочитанным: ' + title);
            button.append(icon('read'));
            button.onclick = () => mutate(url + '/' + encodeURIComponent(item.id) + '/read', {});
            article.append(button);
        }
        return article;
    }

    function render() {
        const unread = inbox.unread ?? inbox.items.filter(item => !item.read).length;
        $('readAllNotifications').disabled = !unread;
        $('notificationCount').textContent = unread;
        $('notificationCount').hidden = !unread;
        $('moreNotifications').hidden = !inbox.next_cursor;
        renderFilter();
        list.replaceChildren();
        const rows = inbox.items.filter(item => !filter.unread || !item.read);
        if (rows.length) {
            for (const item of rows) list.append(card(item));
        } else {
            const empty = element('div', 'empty-state');
            const title = filter.events.length ? 'По фильтру нет событий' : filter.unread ? 'Всё прочитано' : 'Пока нет уведомлений';
            empty.append(element('h2', '', title));
            list.append(empty);
        }
        updateSelection();
    }

    $('showAllNotifications').onclick = () => changeFilter(filter.events, false);
    $('showUnreadNotifications').onclick = () => changeFilter(filter.events, true);
    $('refreshNotifications').onclick = () => update(() => load());
    $('moreNotifications').onclick = () => update(() => load(filter, inbox.next_cursor));
    $('readAllNotifications').onclick = () => mutate(url + '/read-all', {});
    update(() => load());
    setInterval(() => {
        if (!document.hidden && !count() && inbox.items.length <= 100 && !deletion.open && !picker.open) {
            update(() => load());
        }
    }, 30000);
})();
