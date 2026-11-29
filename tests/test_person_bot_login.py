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
    assert auth.callback(platform, uid, payload).get('message')
    return payload


def test_consent_only_for_verified_contact_current_actor_and_document(identities):
    service = identities.service
    phone = '+15550100888'
    auth = service.person_bots
    view = auth.own_contact('max', '52', phone)
    callback = view['actions'][-1]['callback']
    assert not service.people.contacts(phone) and not service.people.is_registered(phone)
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
        assert db.execute('SELECT count(*) FROM registration_consent WHERE phone=? AND flow="person_registration"',(phone,)).fetchone()[0] == 1


def test_browser_pair_is_bound_to_original_browser_account_and_code(hours_web,monkeypatch):
    app = hours_web.app
    auth = hours_web.module.product_services().identity.person_bots
    phone = '+15550100661'
    first, stranger = app.test_client(), app.test_client()
    xsrf = csrf(first, '/person/login')
    assert first.post('/person/bot/max/start').status_code == 403
    assert first.post('/person/bot/max/start',data={'csrf_token':xsrf}).status_code == 303
    with first.session_transaction() as s:
        pair = s['person_bot_pair']
    assert phone not in pair['url'] and auth.start('max','72',pair['ticket'])
    assert auth.registered_phone('max','72') is None
    ask = auth.own_contact('max','72',phone)
    reply = auth.callback('max','72',ask['actions'][-1]['callback'])
    code = re.search('[0-9]{6}', reply['message']).group()
    assert stranger.post('/person/bot/wait',data={'csrf_token':csrf(stranger,'/person/login'),'code':code}).status_code == 400
    assert first.post('/person/bot/wait',data={'csrf_token':xsrf,'code':code}).location.endswith('/person')
    assert first.get('/person').status_code == 200
    assert first.post('/person/bot/wait',data={'csrf_token':xsrf,'code':code}).status_code==400
    xsrf = csrf(first, '/person')
    assert first.post('/person/bot/telegram/start',data={'csrf_token':xsrf}).status_code == 303
    with first.session_transaction() as s:
        pair = s['person_bot_pair']
    code = re.search('[0-9]{6}',auth.start('telegram','77',pair['ticket'])).group()
    assert auth.registered_phone('telegram','77') is None
    assert first.post('/person/bot/wait',data={'csrf_token':xsrf,'code':code}).location.endswith('/person/profile')
    assert auth.registered_phone('telegram','77') == phone
    handoff = auth.handoff('telegram','77').split('#')[1]
    xsrf = csrf(stranger,'/person/bot/enter')
    for _ in range(2):
        assert stranger.post('/person/bot/enter',data={'csrf_token':xsrf,'inspect':'1','ticket':handoff}).json['hint'].endswith('0661')
    assert stranger.post('/person/bot/enter',data={'csrf_token':xsrf,'ticket':handoff}).status_code == 303
    assert stranger.post('/person/bot/enter',data={'csrf_token':xsrf,'ticket':handoff}).status_code == 400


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
        return client.post(path+'/api/'+action,headers=headers,json=data)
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
    assert not hours_web.calls
    assert call('scan',qr='not-a-gate').status_code==400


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
