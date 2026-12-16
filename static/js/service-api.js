(() => {
  const get = id => document.getElementById(id);
  const form = get('apiTokenForm'), output = get('apiTokenValue'), result = get('apiTokenResult'), status = get('apiTokenStatus');
  const headers = {'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content, 'Content-Type': 'application/json'};
  const personal = get('personalTokenForm'), personalValue = get('personalTokenValue');
  const endpoint = (id = '') => form.dataset.api + (id ? '/' + id : '') +
    (form.dataset.branch ? '?branch_id=' + encodeURIComponent(form.dataset.branch) : '');
  const lookup = form.elements.yc_lookup;
  const syncLookup = () => {
    if (!lookup) return;
    lookup.disabled = !form.querySelector('[value=client_lookup]').checked;
    if (lookup.disabled) lookup.checked = false;
  };
  form.addEventListener('change', syncLookup);
  syncLookup();
  personal?.addEventListener('submit',async event => {
    event.preventDefault();
    if (!confirm('Выпустить новый ключ? Прежний ключ этого пользователя перестанет действовать.')) return;
    const submit = event.submitter;
    submit.disabled = true;
    personalValue.value = ''; personalValue.hidden = true;
    try {
      const response = await GateBotForms.fetch('/admin/api/personal-tokens',{method:'POST',headers,body:JSON.stringify({phone:personal.elements.phone.value})});
      const data = await response.json();
      if (!response.ok) throw Error(data.message || 'Не удалось выпустить ключ');
      personalValue.value = data.token; personalValue.hidden = false; personalValue.select();
      get('personalTokenStatus').textContent = 'Скопируйте ключ. Он отображается один раз.';
    } catch (error) { get('personalTokenStatus').textContent = error.message; }
    finally { submit.disabled = false; }
  });
  if (personalValue) window.addEventListener('pagehide',()=>{ personalValue.value=''; personalValue.hidden=true; });
  for (const item of document.querySelectorAll('#apiTokens time')) item.textContent = new Date(item.dateTime).toLocaleString('ru-RU');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const scopes = Array.from(form.querySelectorAll('input[name=scope]:checked'));
    if (!scopes.length) { status.textContent = 'Выберите права токена.'; return; }
    const button = event.submitter; button.disabled = true;
    try {
      const name = form.elements.name.value.trim(), limit = Number(form.elements.rate.value);
      const options = {name, scopes: scopes.map(item => item.value), rate_limit: limit, yc_lookup: !!lookup?.checked};
      const response = await GateBotForms.fetch(endpoint(), {method: 'POST', headers, body: JSON.stringify(options)});
      if (response.status === 409) throw Error('Подключение YCLIENTS изменилось. Обновите страницу.');
      if (!response.ok) throw Error('Не удалось создать токен. Проверьте название, права и лимит.');
      const data = await response.json(), row = document.createElement('tr');
      for (const value of [name, scopes.map(item => item.parentElement.textContent.trim()).join(', '), limit, 0, '—']) {
        const cell = document.createElement('td'); cell.textContent = value; row.append(cell);
      }
      if (lookup && options.scopes.includes('client_lookup')) {
        const label = document.createElement('label'), control = document.createElement('input');
        label.className = 'checkbox-label api-lookup';
        control.type = 'checkbox'; control.setAttribute('role','switch');
        control.dataset.lookup = data.id; control.checked = options.yc_lookup;
        label.append(control, 'Поиск в YCLIENTS'); row.cells[1].append(label);
      }
      const revoke = document.createElement('button'); revoke.type = 'button'; revoke.className = 'btn-danger';
      revoke.dataset.revoke = String(data.id); revoke.textContent = 'Отозвать'; row.insertCell().append(revoke); get('apiTokens').prepend(row);
      output.value = data.token; result.hidden = false; form.hidden = true; output.focus(); output.select();
      status.textContent = 'Токен показывается один раз.';
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  });
  get('apiTokenCopy').onclick = async () => {
    try { await navigator.clipboard.writeText(output.value); status.textContent = 'Токен скопирован.'; }
    catch { output.focus(); output.select(); status.textContent = 'Скопируйте выделенный токен.'; }
  };
  function clearSecret() { output.value = ''; result.hidden = true; form.hidden = false; form.reset(); syncLookup(); status.textContent = ''; }
  get('apiTokenDone').onclick = clearSecret;
  window.addEventListener('pagehide', clearSecret);
  get('apiTokens').addEventListener('change', async event => {
    const control = event.target.closest('[data-lookup]');
    if (!control) return;
    control.disabled = true;
    const label = control.closest('label');
    let message = label.querySelector('[role=status]');
    if (!message) {
      message = document.createElement('small'); message.setAttribute('role','status'); label.append(message);
    }
    message.textContent = '';
    try {
      const response = await GateBotForms.fetch(endpoint(control.dataset.lookup), {method:'PATCH', headers,
        body:JSON.stringify({yc_lookup:control.checked})});
      if (!response.ok) throw Error('Настройка не сохранена. Проверьте подключение YCLIENTS.');
    } catch (error) {
      control.checked = !control.checked; message.textContent = error.message;
    } finally { control.disabled = false; }
  });
  get('apiTokens').addEventListener('click', async event => {
    const button = event.target.closest('[data-revoke]');
    if (!button || !window.confirm('Отозвать этот токен? Интеграция потеряет доступ.')) return;
    button.disabled = true;
    try {
      const response = await GateBotForms.fetch(endpoint(button.dataset.revoke), {method: 'DELETE', headers});
      if (!response.ok) throw Error('Не удалось отозвать токен.');
      button.closest('tr').remove(); clearSecret(); status.textContent = 'Токен отозван.';
    } catch (error) { status.textContent = error.message; button.disabled = false; }
  });
})();
