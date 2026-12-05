(async function () {
  const wait = document.querySelector('#pair-wait');
  if (wait) {
    const status = document.getElementById('pair-status');
    async function poll() {
      try {
        const response = await GateBotForms.fetch(location.pathname, {method: 'POST', body: new FormData(wait)});
        const data = await response.json();
        if (response.ok && data.url) return location.replace(data.url);
        if (!response.ok) {
          status.textContent = data.message || 'Начните вход ещё раз.';
          return;
        }
      } catch {
        status.textContent = 'Ожидаем соединения с GateBot…';
      }
      window.setTimeout(poll, 1800);
    }
    return poll();
  }
  const form = document.querySelector('#handoff');
  const hint = document.querySelector('#handoff-hint');
  const ticket = location.hash.slice(1);
  history.replaceState(null, '', location.pathname);
  if (!/^[a-zA-Z0-9_-]{43}$/.test(ticket)) {
    hint.textContent = 'Ссылка истекла. Откройте личный кабинет из бота ещё раз.';
    return;
  }
  form.elements.ticket.value = ticket;
  try {
    const data = new FormData(form);
    data.set('inspect', '1');
    const response = await GateBotForms.fetch(location.pathname, {method: 'POST', body: data});
    const result = await response.json();
    if (!response.ok) throw new Error(result.message);
    if (result.automatic || result.paired) {
      if (!result.automatic) {
        const approve = document.createElement('input');
        approve.type = 'hidden';
        approve.name = 'approve_only';
        approve.value = '1';
        form.append(approve);
      }
      form.requestSubmit();
      return;
    }
    hint.textContent = 'Открыть профиль с номером ' + result.hint + '?';
    form.querySelector('button').hidden = false;
  } catch (error) {
    hint.textContent = error.message || 'Не удалось проверить ссылку.';
  }
})();
