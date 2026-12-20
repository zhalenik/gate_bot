import os
from threading import Event, Thread
import time

import pytest

import bot_health
from storage import config
from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web


@pytest.mark.parametrize('key,minutes,states,expected', [
    ('telegram', 5, ['error'] * 5 + ['ok'], []),
    ('proxy', 5, ['error'] * 4 + ['ok'] + ['error'] * 7 + ['ok', 'ok'],
     [(600, 'transport_lost'), (720, 'transport_recovered')]),
    ('telegram', 5, ['error', 'delayed'] * 3 + ['ok'],
     [(300, 'transport_lost'), (360, 'transport_recovered')]),
    ('proxy', 1, ['error', 'off', 'error', 'error', 'off', 'ok'], [(180, 'transport_lost')]),
    ('telegram', 0, ['error', 'ok'], [(0, 'transport_lost'), (60, 'transport_recovered')]),
    ('max', 5, ['error', 'ok'], [(0, 'transport_lost'), (60, 'transport_recovered')]),
])
def test_alerts_require_continuous_outage_without_delaying_status(monkeypatch, key, minutes, states, expected):
    import bot_diagnostics
    import max_bot
    import telegram_bot

    class Clock:
        now = 0
        step = 0

        def is_set(self):
            return self.step >= len(states)

        def wait(self, seconds):
            assert bot_health.snapshot()[key]['state'] == states[self.step]
            assert 0 < seconds <= 60
            self.step += 1
            self.now += seconds

    clock = Clock()
    events = []
    monkeypatch.setattr(config, 'TELEGRAM_OUTAGE_DELAY_MINUTES', minutes)
    monkeypatch.setattr(bot_health, '_sample', {})
    monkeypatch.setattr(bot_health, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(bot_health, '_enabled', lambda source: source == key and states[clock.step] != 'off')
    monkeypatch.setattr(bot_health, '_proxy', lambda: {'state':states[clock.step]})
    monkeypatch.setattr(telegram_bot, 'status', lambda: {'ready':True})
    monkeypatch.setattr(max_bot, 'status', lambda: {'ready':True})
    monkeypatch.setattr(bot_diagnostics, 'check_bots', lambda source: {'bots':{source:{
        'status': 'error' if states[clock.step] == 'error' else 'ok',
        'delivery_delayed': states[clock.step] == 'delayed',
    }}})
    bot_health._watch(key, clock, lambda event, branch, payload: events.append((clock.now, event)))
    assert events == expected


def test_slow_provider_cannot_hold_another_sample_or_block_shutdown(monkeypatch):
    import bot_diagnostics
    import telegram_bot
    entered, release, stop = Event(), Event(), Event()
    monkeypatch.setattr(bot_health, '_sample', {})
    monkeypatch.setattr(config, 'BOT_ENABLED', True)
    monkeypatch.setattr(config, 'MAX_BOT_ENABLED', True)
    monkeypatch.setattr(config, 'TELEGRAM_PROXY_URL', '')
    def check(key):
        if key == 'max':
            entered.set()
            release.wait(5)
        return {'bots':{key:{'status':'ok','pending_update_count':2,'delivery_delayed':True}}}
    monkeypatch.setattr(bot_diagnostics, 'check_bots', check)
    monkeypatch.setattr(telegram_bot, 'status', lambda: {'ready':True})
    monitor = Thread(target=bot_health.monitor, args=(stop,), daemon=True)
    monitor.start()
    try:
        assert entered.wait(2)
        until = time.monotonic()+2
        while bot_health.snapshot()['telegram']['state']=='unknown' and time.monotonic()<until:
            time.sleep(.01)
        assert bot_health.snapshot()=={'telegram':{'state':'delayed'},'max':{'state':'unknown'},'proxy':{'state':'off'}}
        stop.set()
        monitor.join(1)
        assert not monitor.is_alive()
    finally:
        stop.set()
        release.set()


def test_bad_proxy_and_stale_sample_are_not_marked_healthy(monkeypatch):
    from unittest.mock import MagicMock
    import httpx
    transport = MagicMock()
    transport.return_value.__enter__.return_value.head.return_value.status_code=403
    monkeypatch.setattr(httpx, 'Client', transport)
    monkeypatch.setattr(config, 'TELEGRAM_PROXY_URL','socks5://proxy.invalid:7890')
    assert bot_health._proxy()=={'state':'error'}
    monkeypatch.setattr(bot_health, '_sample', {'proxy':(bot_health.monotonic()-151, {'state':'ok','ms':23})})
    assert bot_health.snapshot()['proxy']=={'state':'unknown'}


def test_client_views_use_last_healthy_bot_snapshot_independently(hours_web, healthy_bots):
    site = hours_web
    client = site.app.test_client()
    path = '/opn/' + site.token_a
    pwa = '/pwa/' + site.token_a + '/gate'
    for state in ('error', 'unknown', 'queued', 'delayed', 'off'):
        healthy_bots['telegram']['state'] = state
        markup = client.get(path).text
        assert 'id="telegramLink"' not in markup and 'https://t.me/' not in markup
        assert 'id="maxLink"' in markup
    healthy_bots['max']['state'] = 'error'
    markup = client.get(pwa).text
    assert 'class="bot-links"' not in markup and 'Подключите удобный мессенджер' not in markup
    assert 'data-button-id' in markup and 'data-bot-start' not in client.get('/person/login').text
    healthy_bots['telegram']['state'] = 'ok'
    markup = client.get(pwa).text
    assert 'id="maxLink"' not in markup and 'id="telegramLink"' in markup
    login = client.get('/person/login').text
    assert '/person/bot/telegram/start' in login and '/person/bot/max/start' not in login
    assert not site.calls


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1', reason='Opt-in Chromium')
def test_health_markers_fit_authenticated_desktop_and_mobile_header(hours_web,browser_ui,monkeypatch):
    web = hours_web
    web.module.product_services().identity.attach_console_account('tenant-a','+15550100901')
    page, origin, expect, _ = browser_ui
    status = {'telegram':{'state':'ok'},'max':{'state':'delayed'},'proxy':{'state':'ok','ms':1550}}
    monkeypatch.setattr(bot_health, 'snapshot', lambda:status)
    assert web.app.test_client().get('/admin/api/bot-health').status_code != 200
    page.goto(origin+'/admin/login')
    expect(page.locator('[data-bot-health]')).to_have_count(0)
    sign_in(page,origin,'tenant-a')
    for path,width in [('/admin/users',1360),('/admin/users',800),('/admin/users',320),('/office/clients',320),('/office/clients',390)]:
        page.set_viewport_size({'width':width,'height':750})
        page.goto(origin+path)
        badges=page.locator('header [data-bot-health]')
        expect(badges.locator('[data-service=proxy]')).to_contain_text('1550 мс')
        assert badges.evaluate("""el => Array.from(el.querySelectorAll('span, i, small:not(:empty)')).every(x=>{
            const r=x.getBoundingClientRect();
            return r.width>0 && r.height>0 && r.left>=0 && r.right<=innerWidth && r.top>=0 && r.bottom<=innerHeight;
        })"""),(path,width)
        assert badges.evaluate("""el => {
            const header=el.closest('header'), r=header.getBoundingClientRect();
            return r.left>=0 && r.right<=innerWidth+1 && header.scrollWidth<=header.clientWidth+1;
        }"""),(path,width)
