import os
from threading import Event

import httpx
import pytest

from storage import config
from system_settings_catalog import BY_KEY, encode
from test_system_settings_web import system_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web, login, post
import telegram_proxies as proxy


def test_authenticated_forms_and_atomic_bulk_error():
    authority = 'proxy.invalid:1080'
    compact = authority + ':demo:p@ss:x'
    expected = 'socks5://' + 'demo:p%40ss%3Ax@' + authority
    for value in (compact, 'sock5://' + compact, 'socks5://' + compact, expected):
        assert encode(BY_KEY['TELEGRAM_PROXY_URL'], value) == expected
    assert proxy.parse_lines(compact + '\n[::1]:8080', 'http') == [
        expected.replace('socks5:', 'http:'), 'http://[::1]:8080']
    with pytest.raises(ValueError, match='2') as caught:
        proxy.parse_lines(compact + '\nproxy.invalid:65536:demo:secret-value', 'socks5')
    assert 'secret-value' not in str(caught.value)


def test_probe_restricts_routes_and_distinguishes_indeterminate_http(system_web, monkeypatch):
    class Transport:
        def __init__(self, *, proxy, timeout, trust_env, follow_redirects):
            assert not trust_env and not follow_redirects
            self.url = proxy
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            pass
        def head(self, target):
            assert target == config.TELEGRAM_API_BASE_URL.rstrip('/') + '/'
            if 'down.invalid' in self.url:
                raise httpx.ConnectError('offline')
            if 'unknown.invalid' in self.url:
                return httpx.Response(503)
            return httpx.Response(302)

    monkeypatch.setattr(httpx, 'Client', Transport)
    monkeypatch.setattr(config, 'TELEGRAM_PROXY_URL', '')
    monkeypatch.setattr(proxy, '_route', None)
    monkeypatch.setattr(proxy, '_generation', 0)
    site, _ = system_web
    client = site.app.test_client()
    path = '/admin/api/system-settings/proxies'
    csrf = login(client, 'super')
    listing = post(client, csrf, path, {'action':'add','scheme':'socks5',
                    'lines':'up.invalid:1080\ndown.invalid:1080\nunknown.invalid:1080'}).json
    ids = [row['id'] for row in listing['profiles']]
    response = post(client, csrf, path, {'action':'check_batch','ids':ids})
    assert [response.json['results'][i]['state'] for i in ids] == ['ok','down','unknown']
    arbitrary = 'other.invalid:3128'
    assert post(client, csrf, path, {'action':'check_batch','ids':[arbitrary]}).json['results'][arbitrary] == {'state':'unknown'}
    signal = proxy.TransportStop(Event())
    post(client, csrf, path, {'action':'select','id':ids[2]})
    assert signal.is_set() and proxy.effective_proxy() == 'socks5://unknown.invalid:1080'
    removal = post(client, csrf, path, {'action':'remove_many','ids':[ids[1]]}).json
    assert [r['id'] for r in removal['profiles']] == [ids[0], ids[2]]
    profiles = proxy.Profiles(site.module.product_services().identity)
    monkeypatch.setattr(config, 'TELEGRAM_PROXY_URL', 'socks5://manual.invalid:1080')
    profiles.activate()
    assert proxy.effective_proxy() == config.TELEGRAM_PROXY_URL
    profiles.mutate('select', ids[0])
    profiles.activate()
    assert proxy.effective_proxy() == 'socks5://up.invalid:1080'


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_proxy_editor_mobile_and_partial_check_cleanup(system_web, browser_ui, monkeypatch):
    site, _ = system_web
    page, origin, expect, errors = browser_ui
    monkeypatch.setattr(config, 'TELEGRAM_PROXY_URL', '')
    monkeypatch.setattr(proxy, '_route', None)
    monkeypatch.setattr(proxy, '_generation', 0)
    sign_in(page, origin)
    page.goto(origin+'/admin/system-settings')
    page.set_viewport_size({'width':350, 'height':760})
    page.locator('[data-group="bots"] > summary').click()
    root = page.locator('#proxyProfiles')
    root.locator('summary').click()
    root.get_by_role('button', name='Добавить списком').click()
    dialog = root.locator('dialog')
    lines = dialog.locator('textarea')
    lines.fill('bad.invalid:65537')
    dialog.get_by_role('button', name='Добавить', exact=True).click()
    expect(dialog.locator('[role=alert]')).to_contain_text('1')
    assert lines.get_attribute('aria-invalid') == 'true'
    lines.fill('\n'.join(f'proxy{i}.invalid:1080:demo:fixture' for i in range(9)))
    dialog.get_by_role('button', name='Добавить', exact=True).click()
    expect(dialog).to_be_hidden()
    expect(root.locator('tbody tr')).to_have_count(9)
    assert 'fixture' not in root.locator('tbody').inner_text()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    root.locator('tbody tr').nth(1).get_by_role('button', name='Применить').click()
    expect(root.locator('tbody tr').nth(1)).to_contain_text('Выбран')
    expect(root.locator('tr.proxy-current')).to_contain_text('proxy1.invalid')
    expect(root.locator('[data-current-proxy]')).to_contain_text('proxy1.invalid')
    expect(page.locator('#setting-TELEGRAM_PROXY_URL')).to_have_count(0)

    checked = []
    def mixed_response(route):
        data = route.request.post_data_json if route.request.method == 'POST' else {}
        if data.get('action') != 'check_batch':
            return route.continue_()
        checked.append(data['ids'])
        if len(checked) == 1:
            return route.fulfill(json={'profiles':[]})
        if len(checked) == 2:
            return route.fulfill(status=502, content_type='text/html', body='Offline fixture')
        route.fulfill(json={'results':{item:{'state':'down'} if i == 0 else {'state':'ok','ms':12}
                                      for i,item in enumerate(data['ids'])}})

    page.route('**/api/system-settings/proxies', mixed_response)
    root.get_by_role('button',name='Проверить задержку').click()
    expect(root.locator('[role=status]')).to_contain_text('Не проверены: 6')
    page.once('dialog', lambda confirm:confirm.accept())
    root.get_by_role('button',name='Удалить нерабочие').click()
    expect(root.locator('tbody tr')).to_have_count(8)
    assert len(checked) == 3
    assert not errors and not site.calls
