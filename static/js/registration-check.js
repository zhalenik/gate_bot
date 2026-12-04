'use strict';
window.registrationProof = async function (action, bearer) {
  const box = document.querySelector('[data-browser-check]');
  if (box) box.textContent = 'Проверяем браузер…';
  try {
    if (!window.crypto?.subtle) throw new Error('Для проверки браузера откройте GateBot по HTTPS.');
    const marketplace = action === 'marketplace_sms';
    const url = new URL(marketplace ? '/yclients/marketplace/browser-check' : '/registration/check', location.origin);
    if (marketplace && new URLSearchParams(location.search).has('frame')) url.searchParams.set('frame','1');
    url.searchParams.set('action', action);
    const response = await fetch(url, {cache:'no-store', credentials:bearer?'omit':'same-origin', headers:bearer?{Authorization:'Bearer '+bearer}:{}});
    if (!response.ok) throw new Error('Не удалось получить задание. Повторите попытку.');
    const task = await response.json();
    const encoder = new TextEncoder();
    const target = Uint8Array.from(task.target.match(/../g), value => parseInt(value,16));
    for (let start=0; start < task.limit; start+=128) {
      const results = await Promise.all(Array.from({length:Math.min(128, task.limit-start)},
        (_, offset) => crypto.subtle.digest('SHA-256', encoder.encode(task.salt+':'+(start+offset)))));
      const index = results.findIndex(buffer => new Uint8Array(buffer).every((byte,i)=>byte === target[i]));
      if (index >= 0) {
        if (box) box.textContent = 'Проверка браузера пройдена';
        return task.token+'~'+(start+index);
      }
    }
    throw new Error('Проверку браузера нужно повторить.');
  } catch (error) {
    if (box) box.textContent = error.message;
    throw error;
  }
};
for (const form of document.querySelectorAll('form[data-proof-action]')) {
  let busy = false;
  form.addEventListener('submit',async event => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    try {
      const value = await window.registrationProof(form.dataset.proofAction);
      const proof = document.createElement('input');
      proof.type = 'hidden'; proof.name = 'browser_proof'; proof.value = value;
      form.append(proof);
      HTMLFormElement.prototype.submit.call(form);
    } catch { busy = false; }
  });
  const button = form.querySelector('[data-wait-for-check]');
  if (button && !button.dataset.retry) button.disabled = false;
}
