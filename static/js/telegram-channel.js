'use strict';
(() => {
    const root = document.getElementById('telegramChannel');
    const settings = root.querySelector('[data-settings]'), login = root.querySelector('[data-login]');
    const begin = root.querySelector('[data-action=begin]'), sync = root.querySelector('[data-action=sync]');
    const note = root.querySelector('[data-note]');
    let data, pending = false, retryUntil = 0;
    function timer() {
        const remaining = Math.ceil((retryUntil-Date.now())/1000);
        begin.disabled = !data?.configured || pending || remaining > 0;
        begin.textContent = remaining > 0 ? 'Повторить через '+remaining+' с' : 'Получить код в Telegram';
    }
    function paint(fill) {
        const connected = data.step === 'connected';
        const verifying = ['code','password'].includes(data.step);
        settings.querySelector('[type=submit]').disabled = pending;
        if (fill) {
            settings.elements.channel.value = data.channel;
            settings.elements.trusted.value = data.trusted.join('\n');
            for(const k of ['enabled','use_proxy']) settings.elements[k].checked = data[k];
            for(const k of ['api_id','api_hash','phone']) settings.elements[k].value = '';
            settings.elements.phone.placeholder = data.phone_hint ? '•••• '+data.phone_hint : '+7…';
            settings.elements.api_hash.placeholder = data.configured ? 'Сохранён' : '';
            settings.elements.api_id.placeholder = data.configured ? 'Сохранён' : '';
        }
        begin.hidden = connected;
        sync.hidden = !connected || !data.enabled;
        root.querySelector('[data-action=logout]').hidden = !connected && !verifying;
        login.hidden = !verifying;
        login.elements.credential.type = data.step === 'password' ? 'password' : 'text';
        login.elements.credential.autocomplete = data.step === 'password' ? 'current-password' : 'one-time-code';
        root.querySelector('[data-prompt]').textContent = data.step === 'password' ? 'Пароль двухэтапной проверки Telegram' : 'Код Telegram';
        const states = {expired:'Срок кода истёк', disconnected:'Сеанс не подключён',code:'Введите код Telegram',
            password:'Требуется двухэтапная проверка', connected:'Учётная запись подключена'};
        root.querySelector('[data-state]').textContent = [states[data.step],data.phone_hint && '•••• '+data.phone_hint,
            data.checked && new Date(data.checked*1000).toLocaleString(), data.last].filter(Boolean).join(' · ');
        timer();
    }
    async function run(body, fill=true) {
        if (pending) return;
        pending=true;
        root.setAttribute('aria-busy','true');
        const options = {cache:'no-store', credentials:'same-origin'};
        if (body) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json',
            'X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content}, body:JSON.stringify(body)});
        try {
            const response = await GateBotForms.fetch('/admin/api/system-settings/telegram-channel',options);
            const result = await response.json();
            if (!response.ok) throw Error(result.message || 'Не удалось сохранить параметры');
            data = result;
            retryUntil = Date.now()+1000*data.retry_after;
            note.textContent = body?.action === 'sync' ? 'Проверка запланирована в ближайшие 30 секунд.' : '';
        } catch(error) { note.textContent=error.message; }
        finally {
            pending=false;root.removeAttribute('aria-busy');
            if(data) paint(fill);
        }
    }
    root.addEventListener('toggle',()=>{if(root.open) run();});
    settings.onsubmit = event => {
        event.preventDefault();
        const values = Object.fromEntries(new FormData(settings));
        run({...values, action:'save',revision:data.revision,use_proxy:settings.elements.use_proxy.checked,
            enabled:settings.elements.enabled.checked});
    };
    login.onsubmit = event => {
        event.preventDefault();
        const credential = login.elements.credential.value;
        login.elements.credential.value='';
        run({action:data.step,credential},false);
    };
    for (const button of root.querySelectorAll('[data-action]'))
        button.onclick = () => {if(button.dataset.action !== 'logout' || confirm('Завершить сеанс Telegram для чтения канала?')) run({action:button.dataset.action},false);};
    setInterval(() => { if(root.open) timer(); },1000);
})();
