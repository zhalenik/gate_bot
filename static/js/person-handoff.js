(async function () {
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
    const response = await fetch(location.pathname, {method: 'POST', body: data});
    const result = await response.json();
    if (!response.ok) throw new Error(result.message);
    hint.textContent = 'Войти с номером ' + result.hint + '?';
    form.querySelector('button').disabled = false;
  } catch (error) {
    hint.textContent = error.message || 'Не удалось проверить ссылку.';
  }
})();
