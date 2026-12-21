"""Private browser/bot exchanges and signed Mini App launches with offline transports."""
import hashlib
import hmac
import json
import os
import re
from urllib.parse import urlencode

import pytest

import legal_documents as legal
from mini_apps import max_contact
from storage import config
from test_branch_hours_web import hours_web
from test_identity_product import identities
from test_ui_browser import browser_ui
from test_web_security import csrf, web


def proof(token, uid, stamp):
    data = {'user': json.dumps({'id': uid}), 'auth_date': str(int(stamp)), 'query_id': 'test-launch'}
    secret = hmac.digest(b'WebAppData', token.encode(), 'sha256')
    data['hash'] = hmac.new(secret, '\n'.join(k+'='+data[k] for k in sorted(data)).encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def submit_contact(auth, platform, uid, phone):
    view = auth.own_contact(platform, uid, phone)
    payload = view['actions'][-1]['callback']
    second = auth.callback(platform, uid, payload)
    payload = second['actions'][-1]['callback']
    assert auth.callback(platform, uid, payload).get('message')
    return payload


def test_consent_only_for_verified_contact_current_actor_and_document(identities):
    service = identities.service
    phone = '+15550100888'
    auth = service.person_bots
    view = auth.own_contact('max', '52', phone)
    callback = view['actions'][-1]['callback']
    assert not service.people.contacts(phone) and not service.people.is_registered(phone)
    auth.callback('max', '52', callback.replace('person:agree:', 'person:terms:'))
    assert not service.people.is_registered(phone)
    auth.callback('max', '53', callback)
    assert not service.people.is_registered(phone)
    with service.product.connect() as db:
        legal.publish(db,'person-privacy','updated.txt','Новая редакция.'.encode(),'test')
    auth.callback('max', '52', callback)
    assert not service.people.is_registered(phone)
    payload = submit_contact(auth, 'max','52',phone)
    assert auth.registered_phone('max','52') == phone
    assert 'устарел' in auth.callback('max','52',payload)['message']
    assert 'actions' not in auth.own_contact('telegram','56',phone)
    with service.product.connect() as db:
        assert db.execute('SELECT count(*) FROM registration_consent WHERE phone=? AND flow="person_registration"',(phone,)).fetchone()[0] == 2


def test_browser_pair_needs_own_contact_consent_and_actor_approval(hours_web):
    app = hours_web.app
    auth = hours_web.module.product_services().identity.person_bots
    phone = hours_web.links.get_link(hours_web.token_a)['phone']
    first, phone_browser, stranger = (app.test_client() for _ in range(3))
    xsrf = csrf(first, '/person/from/' + hours_web.token_a)
    assert 'Регистрация' in first.get('/person/from/' + hours_web.token_a).text
    assert first.post('/person/bot/max/start').status_code == 403
    assert first.post('/person/bot/max/start', data={'csrf_token':xsrf}).status_code == 303
    with first.session_transaction() as s:
        pair = s['person_bot_pair']
    assert first.get('/person/bot/qr.png').mimetype == 'image/png'
    assert stranger.get('/person/bot/qr.png').status_code == 404
    assert phone not in pair['url'] and auth.start('max','72',pair['ticket'])['request_contact']
    with pytest.raises(ValueError):
        auth.start('max','73',pair['ticket'])
    with pytest.raises(ValueError):
        auth.own_contact('max','72','+15550100951')
    ask = auth.own_contact('max','72',phone)
    view = auth.callback('max','72',ask['actions'][-1]['callback'])
    assert not auth.registered_phone('max','72')
    view = auth.callback('max','72',view['actions'][-1]['callback'])
    ticket = view['actions'][0]['url'].split('#')[1]
    poll = lambda: first.post('/person/bot/wait', data={'csrf_token':xsrf})
    assert poll().status_code == 202
    params = {'csrf_token':csrf(phone_browser,'/person/bot/enter'), 'ticket':ticket}
    assert not phone_browser.post('/person/bot/enter',data={**params,'inspect':'1'}).json['automatic']
    assert poll().status_code == 202
    assert 'Вход подтверждён' in phone_browser.post('/person/bot/enter',data={**params,'approve_only':'1'}).text
    assert phone_browser.get('/person').status_code == 302
    assert poll().json['url'] == '/person'
    assert first.get('/person').status_code == 200 and stranger.get('/person').status_code == 302
    assert phone_browser.post('/person/bot/enter',data=params).status_code == 400
    assert 'Вход в личный кабинет' in stranger.get('/person/from/' + hours_web.token_a).text

    # Linking another messenger still requires that messenger owner to share the same phone.
    xsrf = csrf(first, '/person/profile')
    assert first.post('/person/bot/telegram/start',data={'csrf_token':xsrf}).status_code == 303
    with first.session_transaction() as s:
        pair = s['person_bot_pair']
    assert auth.start('telegram','77',pair['ticket'])['request_contact']
    with pytest.raises(ValueError):
        auth.own_contact('telegram','77','+15550100771')
    entry = auth.own_contact('telegram','77',phone)['actions'][0]['url'].split('#')[1]
    assert first.post('/person/bot/enter',data={'csrf_token':xsrf,'ticket':entry,'inspect':'1'}).json['automatic']
    assert first.post('/person/bot/enter',data={'csrf_token':xsrf,'ticket':entry}).status_code == 303
    assert auth.registered_phone('telegram','77') == phone


@pytest.mark.parametrize('platform',['max','telegram'])
def test_mini_launch_proofs_are_fresh_actor_scoped_and_single_use(hours_web,monkeypatch,platform):
    service = hours_web.module.product_services().identity
    token = 'example-mini-' + platform
    monkeypatch.setattr(config,'MAX_BOT_TOKEN' if platform=='max' else 'BOT_TOKEN',token)
    client = hours_web.app.test_client(use_cookies=False)
    path = '/mini/'+platform
    assert client.get(path).status_code == 200
    assert 'frame-ancestors https://web.' in client.get(path).headers['Content-Security-Policy']
    raw = proof(token,71,service.clock())
    for bad in (raw+'&user=other', raw.replace('71','81'), proof(token,71,service.clock()-600), proof('other',71,service.clock())):
        assert client.post(path+'/api/launch',json={'init_data':bad}).status_code == 403
    response = client.post(path+'/api/launch',json={'init_data':raw})
    headers = {'Authorization':'Bearer '+response.json['session']}
    assert client.post(path+'/api/launch',json={'init_data':raw}).status_code == 400
    def call(action, **data):
        from registration_samples import registration_proof
        proof_headers = registration_proof(client,'mini_register',headers) if data.get('documents') else {}
        return client.post(path+'/api/'+action,headers={**headers,**proof_headers},json=data)
    state=call('state').json
    assert not state['registered'] and call('web').status_code == 403
    phone = '+15550100862'
    documents = {d['kind']: d['version'] for d in state['documents']}
    if platform == 'max':
        stamp=str(int(service.clock()))
        message = f'authDate={stamp}\nphone={phone[1:]}\nuserId=71'.encode()
        proof_data = {'phone':phone, 'authDate':stamp, 'hash':hmac.new(token.encode(),message,hashlib.sha256).hexdigest()}
        assert call('contact',contact=proof_data).json['consent_required']
        with pytest.raises(PermissionError):
            max_contact(proof_data,'72',service.clock())
        assert call('contact',contact=proof_data,documents=documents).json['registered']
    else:
        assert call('confirm-contact',challenge='no',documents=documents).status_code == 400
        service.person_bots.own_contact(platform,'71',phone)
        pending = call('state').json['pending']
        assert call('confirm-contact',challenge=pending['id'],documents=documents).json['registered']
    assert call('state').json['registered'] and '/person/bot/enter#' in call('web').json['url']
    assert call('open',branch='12',gate='example',request_id='test-command-synthetic').status_code == 403
    portal = {'mini_session':headers['Authorization'].split()[1]}
    assert client.post(path+'/portal',data=portal).status_code == 403
    assert client.post(path+'/portal',data=portal,headers={'Origin':'https://other.invalid'}).status_code == 403
    normal = hours_web.app.test_client()
    result = normal.post(path+'/portal',data=portal,headers={'Sec-Fetch-Site':'same-origin'})
    assert result.status_code == 303 and result.location.endswith('/person')
    assert normal.get('/person').status_code == 200
    assert normal.post(path+'/portal',data={**portal,'branch':'12'},headers={'Sec-Fetch-Site':'same-origin'}).status_code == 403
    assert not hours_web.calls
    assert call('scan',qr='not-a-gate').status_code==400


def test_telegram_inline_contact_keeps_the_browser_pair_confirmation(hours_web,monkeypatch):
    from registration_samples import registration_proof
    identity = hours_web.module.product_services().identity
    auth = identity.person_bots
    token = 'example-mini-login'
    monkeypatch.setattr(config,'BOT_TOKEN',token)
    monkeypatch.setattr(config,'BOT_USERNAME','example_bot')
    pair = auth.new_pair('telegram',None)
    assert auth.start('telegram','733',pair['ticket'])['request_contact']
    auth.own_contact('telegram','733','+15550100924')
    client = hours_web.app.test_client(use_cookies=False)
    path = '/mini/telegram/api/'
    launch = client.post(path+'launch',json={'init_data':proof(token,733,identity.clock())})
    headers = {'Authorization':'Bearer '+launch.json['session']}
    pending = client.post(path+'state',headers=headers,json={}).json['pending']
    accepted = client.post(path+'confirm-contact',headers={**headers,**registration_proof(client,'mini_register',headers)},
                           json={'documents':pending['versions'],'challenge':pending['id']})
    assert accepted.json['registered']
    assert auth.finish_pair(pair,None) is None
    ticket = accepted.json['pair_url'].split('#')[1]
    auth.read_handoff(ticket,consume=True)
    assert auth.finish_pair(pair,None)=='+15550100924'


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_desktop_bot_login_updates_original_tab_after_phone_scan(hours_web, browser_ui, healthy_bots):
    page, origin, expect, _ = browser_ui
    auth = hours_web.module.product_services().identity.person_bots
    phone = hours_web.links.get_link(hours_web.token_a)['phone']
    submit_contact(auth, 'telegram', '88', phone)
    page.context.route('https://t.me/**', lambda route: route.fulfill(status=200, body='Synthetic messenger'))
    page.goto(origin+'/person/from/'+hours_web.token_a)
    with page.context.expect_page() as popup:
        page.get_by_role('button', name='Войти через Telegram').click()
    expect(page).to_have_url(origin+'/person/bot/wait')
    url = page.get_by_role('link', name='Открыть Telegram').get_attribute('href')
    expect(popup.value).to_have_url(url)
    expect(page.get_by_role('img', name='QR-код для входа через Telegram на телефоне')).to_be_visible()
    auth_link = auth.start('telegram', '88', url.split('start=')[1])['actions'][0]['url']
    handset = page.context.browser.new_context()
    try:
        scan = handset.new_page()
        scan.goto(origin+'/person/bot/enter#'+auth_link.split('#')[1])
        expect(scan.get_by_role('heading', name='Вход подтверждён')).to_be_visible()
        expect(page).to_have_url(origin+'/person')
        expect(page.get_by_role('heading', name='Мои салоны')).to_be_visible()
    finally:
        handset.close()


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_telegram_main_app_launch_at_root_without_query_id_or_external_sdk(hours_web, browser_ui, monkeypatch):
    site = hours_web
    identity = site.module.product_services().identity
    phone = site.links.get_link(site.token_a)['phone']
    site.links.toggle_user_access(site.token_a,True)
    submit_contact(identity.person_bots, 'telegram', '88', phone)
    token = 'browser-example-telegram'
    monkeypatch.setattr(config,'BOT_TOKEN',token)
    page, origin, expect, _ = browser_ui
    page.route('https://telegram.org/**',lambda route:route.abort())
    data = {'user':json.dumps({'id':88}), 'auth_date':str(int(identity.clock())), 'chat_type':'sender',
            'chat_instance':'-901234', 'start_param':'main'}
    secret = hmac.digest(b'WebAppData',token.encode(),'sha256')
    data['hash'] = hmac.new(secret,'\n'.join(k+'='+data[k] for k in sorted(data)).encode(),hashlib.sha256).hexdigest()
    fragment = urlencode({'tgWebAppData':urlencode(data),'tgWebAppVersion':'9.0','tgWebAppPlatform':'android'})
    page.goto(origin+'/#'+fragment)
    expect(page.get_by_role('heading',name='Branch 12',exact=True)).to_be_visible()
    assert page.url.startswith(origin+'/mini/telegram#')
    page.set_viewport_size({'width': 360, 'height': 780})
    assert page.locator('#mini-actions').evaluate('''box => {
        const buttons = [...box.querySelectorAll('button')];
        return buttons.length > 0 && buttons.every(node =>
            Math.abs(node.getBoundingClientRect().width - box.getBoundingClientRect().width) <= 1);
    }''')
    assert not site.calls
    assert site.app.test_client().get('/mini/telegram/').status_code==200


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
@pytest.mark.parametrize('platform', ['telegram', 'max'])
def test_embedded_menu_and_scanner_in_browser(hours_web, browser_ui, monkeypatch, platform):
    site = hours_web
    identity = site.module.product_services().identity
    phone = site.links.get_link(site.token_a)['phone']
    site.links.toggle_user_access(site.token_a,True)
    submit_contact(identity.person_bots, platform, '88', phone)
    token = 'browser-example-' + platform
    monkeypatch.setattr(config,'MAX_BOT_TOKEN' if platform=='max' else 'BOT_TOKEN',token)
    page, origin, expect, _ = browser_ui
    qr = site.module.product_provider()['gate_qr']
    gate = site.branches.get_branch(12).buttons[0]
    raw = qr.admin_view('super','12',gate.stable_id,'create')['url'].rsplit('/',1)[1]
    script = ('const bridge={initData:'+json.dumps(proof(token,88,identity.clock()))+',isVersionAtLeast:()=>true,'
              'openCodeReader:async()=>({value:'+json.dumps(origin+'/gate/'+raw)+'}),'
              'showScanQrPopup:(options,callback)=>callback('+json.dumps(origin+'/gate/'+raw)+')};'
              + ('window.WebApp=bridge;' if platform=='max' else 'window.Telegram={WebApp:bridge};'))
    page.route('https://st.max.ru/**' if platform=='max' else 'https://telegram.org/**',
               lambda route:route.fulfill(status=200,content_type='text/javascript',body=script))
    page.goto(origin+'/mini/'+platform)
    expect(page.get_by_role('heading',name='Branch 12',exact=True)).to_be_visible()
    expect(page.get_by_role('button',name='Страница филиала')).to_be_visible()
    page.get_by_role('button',name='Сканировать QR ворот').click()
    expect(page.get_by_text('Пропуск действует.')).to_be_visible()
    assert not site.calls
    page.get_by_role('button',name='Въезд',exact=True).click()
    expect(page.locator('#mini-status')).to_contain_text('Command accepted')
    assert len(site.calls)==1
    page.get_by_role('button', name='К пропускам').click()
    page.get_by_role('button', name='Страница филиала').click()
    expect(page).to_have_url(origin+'/opn/'+site.token_a)
    page.goto(origin+'/mini/'+platform)
    page.get_by_role('button', name='Личный кабинет').click()
    expect(page).to_have_url(origin+'/person')
    expect(page.get_by_role('heading', name='Мои салоны')).to_be_visible()
