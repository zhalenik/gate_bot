// BotFather can have a separate Main Mini App URL pointing at the service root.
// Only forward to our fixed endpoint. The signed launch must stay out of request URLs.
(() => {
  const params = new URLSearchParams(location.hash.slice(1));
  if (params.get('tgWebAppData') && params.has('tgWebAppVersion')) {
    location.replace('/mini/telegram' + location.hash);
  }
})();
