/* Show the contact action only when the device can supply a phone number. */
(async () => {
  'use strict';
  if (!window.isSecureContext || window.top !== window || typeof navigator.contacts?.select !== 'function') return;
  if (typeof navigator.contacts.getProperties === 'function') {
    try {
      if (!(await navigator.contacts.getProperties()).includes('tel')) return;
    } catch { return; }
  }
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
      field.focus();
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
  async function pick(field) {
    if (!eligible(field)) return;
    GateBotForms.clear(field);
    try {
      const [contact] = await navigator.contacts.select(['tel'], {multiple:false});
      if (contact) choose(field,contact.tel || []);
    } catch (error) {
      if (error.name === 'AbortError') return;
      if (['NotSupportedError', 'SecurityError'].includes(error.name)) {
        observer.disconnect();
        document.querySelectorAll('.contact-entry').forEach(group => {
          const input = group.querySelector('input');
          if (input) group.replaceWith(input);
        });
      }
      field.focus();
    }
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
  const observer = new MutationObserver(records => {
    for (const record of records) for (const element of record.addedNodes) {
      if (element.nodeType !== 1) continue;
      if (element.matches(selector)) enhance(element);
      else element.querySelectorAll(selector).forEach(enhance);
    }
  });
  observer.observe(document.body,{subtree:true,childList:true});
})();
