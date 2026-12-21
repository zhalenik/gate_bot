'use strict';

// One set for the pass settings, administrator dialog and client list.
const CLIENT_CHANNEL_TITLES = Object.freeze({
    email:'Email', telegram:'Telegram Bot', max:'MAX Bot',
    messengers:'Мессенджеры (сообщение от администратора)', sms:'СМС', push:'Push'
});
const CLIENT_CHANNEL_PATHS = Object.freeze({
    email:'M6 5h12a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3ZM4 7l8 6 8-6',
    telegram:'M3 10.7 20 4c1-.4 1.6.1 1.4 1.2L18.6 19c-.2 1-1 1.3-1.8.8L10 15l6.5-6-8.6 4.4-4.9-1.5c-.9-.3-.9-.9 0-1.2Z',
    max:'M12 2.5a9.5 9.5 0 1 1-3.9 18.2c-1.2.7-2.7 1-4.2.8 0-2.9-1.4-5.3-1.4-9.5A9.5 9.5 0 0 1 12 2.5Zm0 5a4.5 4.5 0 1 1-2.1 8.5l-1.6.8c-1.7-5.1-.4-9.3 3.7-9.3Z',
    messengers:'M6 13l-3.5 3V6.5A2.5 2.5 0 0 1 5 4h9a2.5 2.5 0 0 1 2.5 2.5V9M12 9h7a2.5 2.5 0 0 1 2.5 2.5V21L18 18h-6a2.5 2.5 0 0 1-2.5-2.5v-4A2.5 2.5 0 0 1 12 9Z',
    sms:'M6 8H3.5a2 2 0 0 0 0 4h1a2 2 0 0 1 0 4H2m7 0V8l3 5 3-5v8m7-8h-2.5a2 2 0 0 0 0 4h1a2 2 0 0 1 0 4H18',
    push:'M6 9a6 6 0 0 1 12 0c0 7 3 7 3 9H3c0-2 3-2 3-9Zm4 12h4'
});

function clientChannelIcon(channel, className, label = '') {
    const icon = document.createElement('span');
    icon.className = className;
    icon.title = label || CLIENT_CHANNEL_TITLES[channel];
    if (label) {
        icon.setAttribute('role','img');
        icon.setAttribute('aria-label',label);
    } else icon.setAttribute('aria-hidden','true');
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns,'svg');
    const size = className === 'client-channel-mini' ? 18 : 21;
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('width',size);
    svg.setAttribute('height',size);
    svg.setAttribute('fill','none');
    svg.setAttribute('stroke','currentColor');
    svg.setAttribute('stroke-width','1.75');
    svg.setAttribute('stroke-linecap','round');
    svg.setAttribute('stroke-linejoin','round');
    const path = document.createElementNS(ns,'path');
    path.setAttribute('d',CLIENT_CHANNEL_PATHS[channel]);
    svg.append(path);
    icon.append(svg);
    return icon;
}
