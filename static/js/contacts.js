/* Only the chosen number enters the form. Contact files never leave this page. */
(() => {
  'use strict';
  const selector = 'input[type=tel], input[data-phone]';
  const normalize = window.GateBotPhone.normalize;
  const eligible = field => field.isConnected && !field.matches(':disabled,[readonly],[hidden]');
  function use(field, number) {
    if (!eligible(field)) return;
    field.value = number;
    field.dispatchEvent(new Event('input', {bubbles:true}));
    field.dispatchEvent(new Event('change', {bubbles:true}));
  }
  function dialog(title) {
    const modal = document.createElement('dialog');
    modal.className = 'contact-sheet';
    modal.setAttribute('aria-label', title);
    const heading = document.createElement('h2');
    heading.textContent = title;
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn-action';
    cancel.textContent = 'Отмена';
    cancel.onclick = () => modal.close();
    const list = document.createElement('div');
    modal.append(heading,list,cancel);
    document.body.append(modal);
    modal.onclose = () => modal.remove();
    modal.showModal();
    return {modal,list};
  }
  function choose(field, numbers) {
    const values = [...new Set(numbers.map(normalize).filter(value => /^\+[1-9]\d{6,14}$/.test(value)))];
    if (!values.length) {
      GateBotForms.show(field, 'В контакте нет подходящего номера телефона.');
    } else if (values.length === 1) {
      use(field,values[0]);
    } else {
      const {modal,list} = dialog('Выберите номер');
      for (const number of values) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn-action';
        button.textContent = number;
        button.onclick = () => { modal.close(); use(field,number); };
        list.append(button);
      }
    }
  }
  function filePicker(field) {
    const {modal,list} = dialog('Телефон из контактов');
    const hint = document.createElement('p');
    hint.textContent = 'Этот браузер не открывает адресную книгу. Выберите сохранённую карточку контакта (.vcf). Файл обрабатывается на устройстве.';
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.vcf,text/vcard,text/x-vcard';
    input.setAttribute('aria-label','Карточка контакта');
    list.append(hint,input);
    input.onchange = async () => {
      const file = input.files[0];
      if (!file) return;
      try {
        if (file.size > 256 * 1024) throw Error();
        const text = (await file.text()).replace(/\r?\n[ \t]/g, '');
        if (!modal.open) return;
        const values = [];
        for (const line of text.split(/\r\n?|\n/)) {
          const match = /^(?:[\w-]+\.)?TEL(?:;[^:]*)?:(?:tel:)?([^;]+)/i.exec(line);
          if (match) values.push(match[1]);
        }
        if (values.length > 50) throw Error();
        modal.close();
        choose(field, values);
      } catch {
        input.value = '';
        GateBotForms.show(input, 'Не удалось прочитать файл. Выберите карточку одного контакта до 256 КБ.');
      }
    };
  }
  async function pick(field) {
    if (!eligible(field)) return;
    GateBotForms.clear(field);
    if (window.isSecureContext && window.top === window && navigator.contacts?.select) {
      try {
        const [contact] = await navigator.contacts.select(['tel'], {multiple:false});
        if (contact) choose(field,contact.tel || []);
        return;
      } catch (error) {
        if (error.name === 'AbortError' || error.name === 'NotAllowedError') return;
      }
    }
    filePicker(field);
  }
  function enhance(input) {
    if (input.closest('.contact-entry') || !input.isConnected) return;
    const group = document.createElement('span');
    group.className = 'contact-entry';
    const button = document.createElement('button');
    button.type = 'button';
    button.title = 'Выбрать из контактов';
    button.setAttribute('aria-label',button.title);
    button.innerHTML = '<svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><rect x="4" y="2.5" width="17" height="19" rx="4"/><path d="M2 8h4m-4 8h4m3 1c.8-4 7.2-4 8 0"/><circle cx="13" cy="9" r="2.6"/></svg>';
    button.onclick = event => {event.preventDefault(); pick(input);};
    input.before(group);
    group.append(input, button);
  }
  document.querySelectorAll(selector).forEach(enhance);
  // Client cards, invites and gates are built after the initial page load.
  new MutationObserver(records => {
    for (const record of records) for (const element of record.addedNodes) {
      if (element.nodeType !== 1) continue;
      if (element.matches(selector)) enhance(element);
      else element.querySelectorAll(selector).forEach(enhance);
    }
  }).observe(document.body,{subtree:true,childList:true});
})();
