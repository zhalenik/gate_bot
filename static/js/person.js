(() => {
  const button = document.querySelector('[data-resend-at],[data-retry]');
  if (!button) return;
  const label = button.textContent;
  const until = button.dataset.resendAt ? Number(button.dataset.resendAt) * 1000 : Date.now() + Number(button.dataset.retry) * 1000;
  function tick() {
    const seconds = Math.max(0, Math.ceil((until - Date.now()) / 1000));
    button.disabled = seconds > 0;
    button.textContent = seconds ? label + ' · ' + seconds + ' с' : label;
    if (seconds) window.setTimeout(tick, 500);
  }
  tick();
})();
