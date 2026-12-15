(() => {
  'use strict';
  const platform = document.querySelector('[data-mini]').dataset.mini;
  const max = platform === 'max';
  let app = max ? window.WebApp : window.Telegram?.WebApp;
  const title = document.querySelector('#mini-title');
  const description = document.querySelector('#mini-description');
  const actions = document.querySelector('#mini-actions');
  const status = document.querySelector('#mini-status');
  let token = '', selected = '', previousState = '', cachedContact = null;
  let scanned = null, working = false;

  async function api(action, body = {}) {
    const headers = {'Content-Type': 'application/json'};
    if (token) headers.Authorization = 'Bearer ' + token;
    if ((action==='contact' || action==='confirm-contact') && body.documents) headers['X-Registration-Proof']=await window.registrationProof('mini_register',token);
    const response = await GateBotForms.fetch('/mini/' + platform + '/api/' + action, {
      method: 'POST', credentials: 'omit', headers, body: JSON.stringify(body)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || 'Запрос не выполнен.');
    return result;
  }
  function report(error) {
    status.textContent = error?.message || 'Действие не выполнено. Попробуйте ещё раз.';
  }
  function button(text, run, primary = false, disabled = false) {
    const element = document.createElement('button');
    element.type = 'button';
    element.className = primary ? 'gate-action' : 'btn-action';
    element.textContent = text;
    element.disabled = disabled;
    element.onclick = async () => {
      if (working) return;
      working = true;
      element.disabled = true;
      status.textContent = '';
      try { await run(); }
      catch (error) { report(error); }
      finally { working = false; element.disabled = disabled; }
    };
    actions.append(element);
  }
  function link(text, url, native = false) {
    const element = document.createElement('a');
    element.textContent = text;
    element.className = 'preferences-link';
    element.href = url;
    element.target = '_blank';
    element.rel = 'noopener noreferrer';
    if (native && app?.openLink) element.onclick = event => {
      event.preventDefault();
      app.openLink(new URL(url, location.origin).href);
    };
    actions.append(element);
  }
  function showWeb(branch) {
    const form = document.getElementById('mini-portal');
    form.elements.mini_session.value = token;
    form.elements.branch.value = branch || '';
    form.target = window.top === window.self ? '_self' : '_blank';
    form.rel = 'noopener';
    form.requestSubmit();
  }
  async function reset() {
    selected = ''; scanned = null; previousState = '';
    await refresh();
  }
  async function contact(state) {
    if (max) {
      const shared = await app.requestContact();
      if (!shared?.hash || !shared.phone) throw new Error('Номер не передан. Вы можете подтвердить его в боте.');
      const result = await api('contact', {contact: shared});
      if (result.consent_required) {
        cachedContact = shared;
        return consent(state);
      }
    } else {
      app.requestContact(ok => {
        if (!ok) return;
        status.textContent = 'Ожидаем подтверждение от Telegram…';
        previousState = '';
        refresh().catch(report);
      });
      return;
    }
    await reset();
  }
  function consent(state) {
    actions.replaceChildren();
    description.textContent = 'Для регистрации прочитайте документы и отметьте оба пункта.';
    const choices=[];
    const versions = {};
    for (const doc of state.documents) {
      versions[doc.kind] = doc.version;
      const label=document.createElement('label'), choice=document.createElement('input');
      choice.type='checkbox'; choice.required=true; choices.push(choice);
      label.append(choice, document.createTextNode(doc.kind==='terms'?' Я принимаю условия Пользовательского соглашения':' Я даю согласие на обработку персональных данных'));
      actions.append(label);
      link(doc.title, new URL(doc.url, location.origin).href, true);
      if(doc.policy) link(doc.policy.title,new URL(doc.policy.url,location.origin).href,true);
    }
    button('Зарегистрироваться', async () => {
      if (!choices.every(choice=>choice.reportValidity())) return;
      if (cachedContact) {
        const contact = cachedContact;
        cachedContact = null;
        try { await api('contact', {contact, documents: versions}); }
        catch (error) { await reset(); throw error; }
      }
      else {
        const result = await api('confirm-contact', {challenge: state.pending.id, documents: versions});
        if (result.pair_url) {
          await reset();
          link('Подтвердить вход на другом устройстве', result.pair_url, true);
          return;
        }
      }
      await reset();
    }, true);
  }
  function registration(state) {
    title.textContent = 'Вход по номеру';
    if (cachedContact || state.pending) return consent(state);
    description.textContent = 'Подтвердите свой номер, чтобы найти пропуска филиалов.';
    if (app?.requestContact && (max || app.isVersionAtLeast('6.9'))) button('Поделиться номером', () => contact(state), true);
    if (state.chat) link('Подтвердить номер в боте', state.chat);
  }
  async function open(action, params) {
    const result = await api(action, {...params, request_id: crypto.randomUUID()});
    status.textContent = result.message;
    previousState = '';
    if (scanned) await qrState();
    else await refresh();
  }
  function showGate(name, wait, run, closed) {
    button(wait ? name + ' · подождите ' + wait + ' с' : name, run, true, !!wait || closed);
  }
  async function qrState(first = false) {
    const response = await api(first ? 'scan' : 'qr-state', scanned);
    scanned.proof = response.proof;
    const state = response.state;
    actions.replaceChildren();
    title.textContent = state.branch_name || 'Ворота';
    description.textContent = state.message || (state.state === 'choose_branch' ? 'Выберите филиал.' :
      state.state === 'active' ? 'Пропуск действует.' : 'Действующего пропуска нет.');
    if (state.state === 'choose_branch') {
      for (const item of state.branches) button(item.name, async () => {
        scanned.branch = item.id;
        await qrState();
      });
    }
    if (state.state === 'active') {
      showGate(state.gate_label, state.retry_after, () => open('qr-open', scanned), false);
    }
    button('К пропускам', reset);
  }
  async function scannedValue(text) {
    let url;
    try { url = new URL(text); } catch (_) {}
    if (!url || url.origin !== location.origin || url.username || url.password ||
        !/^\/gate\/[a-zA-Z0-9_-]{16,64}$/.test(url.pathname)) throw new Error('Нужен QR-код ворот GateBot.');
    scanned = {qr: url.pathname.slice(6)};
    try { await qrState(true); }
    catch (error) { scanned = null; throw error; }
  }
  async function scan() {
    if (max) return scannedValue((await app.openCodeReader(false)).value);
    app.showScanQrPopup({text: 'Наведите камеру на QR-код ворот'}, text => {
      scannedValue(text).catch(report);
      return true;
    });
  }
  async function refresh() {
    if (scanned) return qrState();
    const state = await api('state');
    const fingerprint = JSON.stringify([state, selected]);
    if (previousState === fingerprint) return;
    previousState = fingerprint;
    actions.replaceChildren();
    if (!state.registered) return registration(state);
    title.textContent = 'Мои пропуска';
    const active = state.sections.filter(s => s.active);
    const branch = active.find(s => String(s.branch_id) === selected) || (active.length === 1 ? active[0] : null);
    if (branch) {
      title.textContent = branch.branch_name;
      const closed = branch.access_hours?.open === false;
      description.textContent = closed ? 'Доступ возможен только в рабочие часы.' : 'Выберите ворота для въезда.';
      for (const gate of branch.buttons.filter(item => item.type === 'gate')) {
        showGate(gate.label, branch.retry_after, () => open('open', {branch: String(branch.branch_id), gate: gate.id}), closed);
      }
      button('Страница филиала', () => showWeb(String(branch.branch_id)));
      if (active.length > 1) button('Все филиалы', reset);
    } else {
      description.textContent = active.length ? 'Выберите филиал.' :
        'Сейчас действующих пропусков нет. В день визита вы получите пропуск и уведомление автоматически.';
      for (const entry of (active.length ? active : state.sections)) {
        button(entry.branch_name, async () => {
          if (!entry.active) return showWeb(String(entry.branch_id));
          selected = String(entry.branch_id);
          await refresh();
        });
      }
    }
    if (max ? app.openCodeReader : app?.showScanQrPopup && app.isVersionAtLeast('6.4')) button('Сканировать QR ворот', scan);
    button('Личный кабинет', () => showWeb(null));
  }
  async function launch() {
    // The signed data of a Main Mini App arrives in the URL fragment. It is
    // sufficient for the server to authenticate even when the SDK loads late.
    const raw = !max && new URLSearchParams(location.hash.slice(1)).get('tgWebAppData');
    if (!max && !app) {
      const bridge = document.getElementById('telegram-bridge');
      const loaded = new Promise(resolve => {
        bridge.addEventListener('load', () => {
          app = window.Telegram?.WebApp;
          app?.ready?.();
          app?.expand?.();
          previousState = '';
          resolve();
        }, {once:true});
        bridge.addEventListener('error', resolve, {once:true});
      });
      if (!raw) await Promise.race([loaded, new Promise(resolve => setTimeout(resolve, 6000))]);
    }
    const init = raw || app?.initData;
    if (!init) throw new Error('Для входа откройте мини-приложение в боте GateBot.');
    app?.ready?.();
    app?.expand?.();
    const proof = new URLSearchParams(init).get('hash');
    const key = 'gatebot-mini:' + platform + ':' + proof;
    try { token = sessionStorage.getItem(key) || ''; } catch (_) {}
    if (!token) {
      token = (await api('launch', {init_data: init})).session;
      try { sessionStorage.setItem(key, token); } catch (_) {}
    }
    await refresh();
    let polling = false;
    setInterval(async () => {
      if (document.hidden || working || polling) return;
      polling = true;
      try { await refresh(); } catch (error) { report(error); }
      finally { polling = false; }
    }, 4000);
  }
  launch().catch(error => { description.textContent = ''; report(error); });
})();
