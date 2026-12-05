for (const form of document.querySelectorAll('[data-bot-start]')) {
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('button');
    if (button.disabled) return;
    button.disabled = true;
    // Reserve the messenger window during the tap. Browsers can block a
    // window created after an asynchronous request has already returned.
    const messenger = window.open('about:blank', '_blank');
    if (messenger) messenger.opener = null;
    try {
      const response = await GateBotForms.fetch(form.action, {
        method: 'POST', body: new FormData(form), headers: {Accept: 'application/json'}
      });
      if (!response.ok) throw new Error();
      const pair = await response.json();
      if (messenger) messenger.location.replace(pair.url);
      location.assign(pair.wait);
    } catch {
      messenger?.close();
      // The regular form also works without popups and renders server errors.
      form.submit();
    }
  });
}
