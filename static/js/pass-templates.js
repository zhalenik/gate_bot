'use strict';
document.querySelectorAll('[data-pass-templates]').forEach(form => {
    const menu = form.querySelector('[data-tag-menu]');
    const reply = form.dataset.reply === '1';
    const tags = new Set([...menu.querySelectorAll('[data-tag]')].map(button => button.dataset.tag));
    tags.add('pass_until');
    let input, start, end, toggle;
    function close() {
        menu.hidden = true;
        toggle?.setAttribute('aria-expanded', 'false');
    }
    function open(field, slash) {
        close();
        input = field;
        start = input.selectionStart - (slash ? 1 : 0);
        end = input.selectionEnd;
        toggle = input.closest('.notice-channel').querySelector('[data-insert-tag]');
        input.after(menu);
        menu.hidden = false;
        toggle.setAttribute('aria-expanded', 'true');
        if (!slash) menu.querySelector('button').focus({preventScroll:true});
        if (menu.getBoundingClientRect().bottom > innerHeight) menu.scrollIntoView({block:'nearest'});
    }
    form.addEventListener('click', event => {
        const button = event.target.closest('[data-insert-tag]');
        if (button && (menu.hidden || toggle !== button)) open(button.closest('.notice-channel').querySelector('textarea'), false);
        else if (!menu.contains(event.target)) close();
    });
    form.addEventListener('input', event => {
        const field = event.target;
        if (!(field instanceof HTMLTextAreaElement)) return;
        form.querySelector('[role=status]')?.remove();
        if (field.value[field.selectionStart - 1] === '/') open(field, true);
        else close();
    });
    form.addEventListener('keydown', event => {
        if (menu.hidden) return;
        if (event.key === 'Escape') { close(); input.focus(); }
        if (event.target === input && event.key === 'ArrowDown') { event.preventDefault(); menu.querySelector('button').focus(); }
    });
    form.addEventListener('focusout', event => {
        if (event.relatedTarget !== toggle && !menu.contains(event.relatedTarget) && event.relatedTarget !== input) close();
    });
    menu.addEventListener('click', event => {
        const tag = event.target.closest('[data-tag]');
        if (!input || !tag) return;
        input.setRangeText('{'+tag.dataset.tag+'}', start, end, 'end');
        close();
        input.focus();
        input.dispatchEvent(new Event('input',{bubbles:true}));
    });
    form.addEventListener('submit', event => {
        for (const field of form.querySelectorAll('textarea')) {
            const text = field.value.trim();
            if (!text) continue;
            const required = reply ? '{message}' : field.name === 'tpl_push' ? '' : '{link}';
            const rest = text.replace(/\{([a-z_]+)\}/g, (tag, key) => tags.has(key) ? '' : tag);
            const error = text.length > 1024 ? 'Сократите текст до 1024 символов.' :
                /[{}]/.test(rest) ? 'Выберите тег из списка.' :
                !text.includes(required) ? 'Добавьте тег ' + required : '';
            if (error) {
                event.preventDefault();
                GateBotForms.show(field, error);
                field.focus();
                break;
            }
        }
    });
});
