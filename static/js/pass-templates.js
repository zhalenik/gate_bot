'use strict';
document.querySelectorAll('[data-pass-templates]').forEach(form => {
    const menu = form.querySelector('[data-tag-menu]');
    let input, cursor;
    form.addEventListener('input', event => {
        input = event.target;
        if (!(input instanceof HTMLTextAreaElement)) return;
        cursor = input.selectionStart;
        menu.hidden = input.value[cursor - 1] !== '/';
        if (!menu.hidden) input.closest('label').after(menu);
    });
    form.addEventListener('keydown', event => { if (event.key === 'Escape') menu.hidden = true; });
    form.addEventListener('focusin', event => { if (event.target !== input && !menu.contains(event.target)) menu.hidden = true; });
    menu.addEventListener('click', event => {
        const tag = event.target.closest('[data-tag]');
        if (!input || !tag || input.value[cursor - 1] !== '/') return;
        input.setRangeText('{'+tag.dataset.tag+'}', cursor-1, cursor, 'end');
        menu.hidden = true;
        input.focus();
    });
});
