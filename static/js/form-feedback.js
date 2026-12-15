'use strict';
(() => {
    const controls = 'input:not([type=hidden]):not([type=submit]):not([type=button]),select,textarea';
    const notes = new WeakMap();
    let serial = 0, lastAction;

    function clear(target) {
        const note = notes.get(target);
        if (!note) return;
        const ids = (target.getAttribute('aria-describedby') || '').split(/\s+/).filter(id => id && id !== note.id);
        if (ids.length) target.setAttribute('aria-describedby', ids.join(' '));
        else target.removeAttribute('aria-describedby');
        if (target.matches(controls)) target.removeAttribute('aria-invalid');
        note.remove();
        notes.delete(target);
    }

    function show(target, message, reveal = true) {
        if (!target?.isConnected || !message) return false;
        // A form-associated field may live in a folded panel outside its form.
        for (let parent = target.parentElement; parent; parent = parent.parentElement) {
            if (parent.tagName === 'DETAILS') parent.open = true;
        }
        let note = notes.get(target);
        if (!note) {
            note = document.createElement('span');
            note.className = 'field-feedback';
            note.setAttribute('role','alert');
            note.id = 'field-feedback-' + ++serial;
            (target.closest('label') || target.closest('.contact-entry') || target).insertAdjacentElement('afterend', note);
            target.setAttribute('aria-describedby', [target.getAttribute('aria-describedby'), note.id].filter(Boolean).join(' '));
            notes.set(target, note);
        }
        if (target.matches(controls)) target.setAttribute('aria-invalid','true');
        note.textContent = message;
        if (reveal && note.getClientRects().length) {
            const rect = note.getBoundingClientRect();
            if (rect.bottom > innerHeight || rect.top < 0) note.scrollIntoView({block:'center'});
        }
        return true;
    }

    let invalidBatch = false;
    document.addEventListener('invalid', event => {
        const field = event.target;
        if (!field.matches(controls)) return;
        show(field, field.validationMessage, !invalidBatch);
        if (!invalidBatch) setTimeout(() => { invalidBatch = false; }, 0);
        invalidBatch = true;
    }, true);
    for (const type of ['input','change']) document.addEventListener(type, event => {
        if (event.target.matches(controls)) clear(event.target);
    }, true);

    function action(source, scope) {
        if (!scope) return null;
        const fields = scope.elements ? Array.from(scope.elements) : Array.from(scope.querySelectorAll(controls));
        return {source, scope, fields:fields.filter(input => input.matches(controls)), at:Date.now()};
    }
    document.addEventListener('click', event => {
        const button = event.target.closest?.('button,input[type=submit]');
        if (button) {
            clear(button);
            lastAction = action(button, button.form || button.closest('dialog,.modal,.panel'));
        }
    }, true);
    document.addEventListener('submit', event => {
        lastAction = action(event.submitter, event.target);
        for (const field of lastAction.fields) clear(field);
    }, true);

    function fieldFor(fields, key) {
        return typeof key === 'string' && fields.find(input => input.name === key || input.id === key);
    }
    const commonFields = [
        [/подтвержден.*парол|пароли не совпад/i, /confirmation|confirmPassword|password_confirm/i],
        [/текущий пароль|старый пароль/i, /oldPassword|current_password/i],
        [/парол/i, /newPassword|new_password|^password$/i],
        [/телефон|номер.*международном/i, /phone|^tel$/i], [/почт|email|e-mail/i, /email/i],
        [/sms-код|смс-код|код.*(?:невер|ист[её]к)|неверный код/i, /^code$|sms_code|otp/i],
    ];
    function showResponse(context, data) {
        if (!context?.scope.isConnected || !data?.message) return;
        const {fields, source} = context;
        let field = fieldFor(fields, data.field);
        const visible = fields.filter(value => !value.closest('[hidden]') && value.getClientRects().length);
        if (!field) {
            for (const [pattern, name] of commonFields) {
                if (!pattern.test(data.message)) continue;
                const matches = visible.filter(input => name.test(input.name) || name.test(input.type));
                if (matches.length === 1) field = matches[0];
                break;
            }
        }
        if (!field && visible.length === 1) field = visible[0];
        if (field || source) show(field || source, data.message);
    }
    async function formFetch(url, options = {}) {
        const context = lastAction;
        const method = (options.method || 'GET').toUpperCase();
        const response = await fetch(url, options);
        if (context && !['GET','HEAD'].includes(method) && [400,422].includes(response.status)
            && context === lastAction && Date.now() - context.at < 120000
            && new URL(response.url, location.href).origin === location.origin
            && response.headers.get('Content-Type')?.includes('application/json')) {
            try { showResponse(context, await response.clone().json()); } catch { /* The caller handles malformed responses. */ }
        }
        return response;
    }
    window.GateBotForms = {show, clear, fetch:formFetch};
})();
