(() => {
  'use strict';
  const $ = id => document.getElementById('journal' + id);
  const form = $('Filters');
  const field = name => form.elements.namedItem(name);
  const api = '/admin/api/api-events';
  const format = new Intl.DateTimeFormat('ru-RU', {dateStyle:'medium', timeStyle:'medium'});
  const colors = {success:'success', pending:'warning', error:'danger'};
  let state, serial = 0, clearing = false;

  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  function options(name, entries) {
    const select = field(name), previous = select.value;
    select.replaceChildren(select.options[0]);
    for (const [value, label] of Object.entries(entries)) {
      select.add(new Option(name === 'token' ? '#' + value + (label ? ' · ' + label : '') : label, value));
    }
    if (previous && !Object.hasOwn(entries, previous)) select.add(new Option('#' + previous, previous));
    select.value = previous;
  }
  function row(item, data) {
    const article = node('article', null, 'panel');
    article.setAttribute('role','listitem');
    const context = node('div'), source = node('div'), result = node('div');
    context.append(node('strong', item.title), node('small', format.format(item.created * 1000)));
    if (item.request_id) {
      const byId = node('button', 'ID ' + item.request_id, 'journal-id');
      byId.title = 'Показать все этапы запроса';
      byId.type = 'button';
      byId.onclick = () => {
        form.reset();
        field('request_id').value = item.request_id;
        form.requestSubmit();
        form.scrollIntoView({block:'start'});
      };
      context.append(byId);
    }
    if (item.branch_id) source.append(node('strong', data.branches[item.branch_id]));
    if (item.token_id) {
      const name = data.tokens[item.token_id];
      source.append(node('small', 'Ключ #' + item.token_id + (name ? ' · ' + name : '')));
    }
    if (!source.childElementCount) source.append(node('small', 'Без ключа интеграции'));
    result.append(node('span', item.detail, 'badge ' + colors[item.outcome]));
    if (item.status) result.append(node('small', 'HTTP ' + item.status + ' · ' + item.duration_ms + ' мс'));
    article.append(context, source, result);
    return article;
  }
  function query() {
    const values = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
      if (!value) continue;
      if (key === 'start' || key === 'end') {
        const date = new Date(value + 'T00:00:00');
        if (key === 'end') date.setDate(date.getDate()+1);
        values.set(key, String(date.getTime()/1000));
      } else values.set(key, value);
    }
    return values;
  }
  function error(message = '') {
    $('Error').textContent = message;
    $('Error').hidden = !message;
  }
  function invalidate() {
    serial++;
    $('Clear').disabled = $('More').disabled = true;
    $('Count').textContent = 'Примените фильтр';
  }
  async function load(append = false) {
    if (clearing) return;
    GateBotForms.clear(field('end'));
    const params = query();
    if (params.has('start') && params.has('end') && Number(params.get('start')) >= Number(params.get('end'))) {
      GateBotForms.show(field('end'), 'Укажите дату не раньше начала периода.');
      return;
    }
    const filtered = !!params.toString();
    if (append) params.set('before', state.before);
    const current = ++serial;
    $('Count').textContent = 'Загрузка…';
    $('Clear').disabled = $('More').disabled = true;
    error();
    try {
      const response = await fetch(api + '?' + params, {cache:'no-store'});
      if (!response.ok) throw Error();
      const data = await response.json();
      if (serial !== current) return;
      if (!append) {
        $('Items').replaceChildren();
        options('branch', data.branches);
        options('token', data.tokens);
      }
      $('Items').append(...data.items.map(item => row(item, data)));
      // Loading an older page must not extend the selection to newly arrived events.
      state = append ? {...state, before:data.before} : {...data, filtered};
      $('Count').textContent = state.total ? 'Показано ' + $('Items').childElementCount + ' из ' + state.total
                              : filtered ? 'По фильтру событий нет' : 'Пока нет событий';
      $('More').hidden = !state.before;
      $('More').disabled = false;
      $('Clear').textContent = filtered ? 'Удалить по фильтру' : 'Очистить журнал';
      $('Clear').disabled = !state.selection;
    } catch {
      if (current !== serial) return;
      $('Count').textContent = '';
      error('Не удалось загрузить журнал. Обновите страницу.');
    }
  }
  form.addEventListener('input', invalidate);
  form.onsubmit = e => { e.preventDefault(); load(); };
  form.onreset = () => {
    const current = serial;
    setTimeout(() => { if (serial === current) load(); }, 0);
  };
  $('Refresh').onclick = () => load();
  $('More').onclick = () => load(true);
  $('Clear').onclick = () => {
    $('Description').textContent = (state.filtered ? 'Событий по фильтру' : 'Всего событий в журнале') +
      ' — ' + state.total + '. Восстановить записи после удаления не получится.';
    $('Confirmation').showModal();
  };
  $('Cancel').onclick = () => $('Confirmation').close();
  $('Confirm').onclick = async () => {
    if (clearing || $('Clear').disabled) return;
    clearing = $('Confirm').disabled = true;
    $('Cancel').disabled = true;
    try {
      const response = await fetch(api + '/clear', {
        method:'POST', headers:{'Content-Type':'application/json',
          'X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},
        body:JSON.stringify({selection:state.selection})
      });
      if (!response.ok) throw Error();
      await response.json();
      $('Items').replaceChildren();
      clearing = false;
      load();
    } catch {
      error('Не удалось удалить записи. Обновите список и повторите действие.');
    } finally {
      $('Confirmation').close();
      clearing = $('Confirm').disabled = $('Cancel').disabled = false;
    }
  };
  load();
})();
