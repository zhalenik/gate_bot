(() => {
  let panel = document.getElementById('person-dashboard');
  let timer, busy = false, unchanged = 0;
  let delay = Number(panel.dataset.delay);
  function schedule() {
    clearTimeout(timer);
    if (delay && !document.hidden) timer = setTimeout(refresh, delay * 1000);
  }
  async function refresh() {
    if (busy || document.hidden || !delay) return;
    busy = true;
    try {
      const state = await GateBotForms.fetch('/person/discovery', {cache: 'no-store'});
      if (state.status === 401) {
        delay = 0;
        return;
      }
      if (!state.ok) throw new Error();
      const result = await state.json();
      if (result.version !== panel.dataset.version) {
        const view = await GateBotForms.fetch('/person', {cache: 'no-store'});
        if (!view.ok) throw new Error();
        const updated = new DOMParser().parseFromString(await view.text(), 'text/html').getElementById('person-dashboard');
        if (!updated) { delay = 0; return; }
        panel.replaceWith(updated);
        panel = updated;
        delay = Number(panel.dataset.delay);
        unchanged = 0;
      } else {
        unchanged++;
        delay = Math.max(result.delay, Math.min(60, 3 * 2 ** Math.floor(unchanged / 5)));
      }
    } catch {
      delay = Math.min(300, Math.max(10, delay * 2));
    } finally {
      busy = false;
      schedule();
    }
  }
  document.addEventListener('visibilitychange', () => {
    clearTimeout(timer);
    if (!document.hidden) refresh();
  });
  schedule();
})();
