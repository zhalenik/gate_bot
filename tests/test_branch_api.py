"""Authentication at both the cabinet and server API edges. All transports stay offline."""
import os
import sqlite3
from unittest.mock import Mock

import pytest

from storage import config
from storage.sql_documents import DocumentStore, migrate_legacy, read_document, write_document
from test_service_api import api
from test_ui_browser import browser_ui, sign_in
from test_web_security import login, post, web
from yclients_api import YClientsError


MANAGE = '/admin/api/branch-tokens'
LOOKUP = '/api/v1/clients/lookup'
LOCAL = '+70000000101'
OTHER = '+70000000202'


def test_legacy_token_migration_preserves_owner_scope_and_counters():
    from service_api import prepare
    with sqlite3.connect(':memory:') as db:
        db.execute("""CREATE TABLE service_api_tokens (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, digest TEXT UNIQUE, scopes TEXT,
          rate_limit INTEGER, created REAL, requests INTEGER, last_used REAL)""")
        db.execute("INSERT INTO service_api_tokens VALUES (1,'old','test','reviews',20,10,7,30)")
        prepare(db)
        prepare(db)
        assert db.execute('SELECT digest,scopes,requests,branch_id,yc_lookup FROM service_api_tokens').fetchone() == (
            'test','reviews',7,None,0)


def issue(api, csrf, scopes=('client_lookup',), **extra):
    response = post(api.client, csrf, MANAGE, {'name':'Branch key','scopes':list(scopes), **extra})
    assert response.status_code == 201
    return response.json['id'], {'Authorization':'Bearer ' + response.json['token']}


def test_branch_api_is_scoped_in_both_directions(api):
    client = api.client
    root_id, root = api.issue(['client_lookup'])
    assert client.get('/admin/branch-api').status_code == 200
    assert client.get('/admin/branch-api?branch_id=12').status_code == 200
    csrf = login(client)
    options = {'name':'Key','scopes':['client_lookup']}
    assert client.post(MANAGE,json=options).status_code == 403
    assert post(client,csrf,MANAGE+'?branch_id=123',options).status_code == 403
    assert post(client,csrf,MANAGE,{**options,'branch_id':'123'}).status_code == 400
    assert post(client,csrf,MANAGE,{**options,'scopes':['reviews']}).status_code == 400
    assert post(client,csrf,MANAGE,{**options,'yc_lookup':True}).status_code == 409
    identifier, auth = issue(api, csrf)
    page = client.get('/admin/branch-api')
    assert 'Branch key' in page.text and 'name="yc_lookup"' not in page.text
    assert auth['Authorization'].split()[1] not in page.text
    assert client.get('/admin/branch-api?branch_id=123').status_code == 403
    assert client.post(LOOKUP,json={'phone':LOCAL}).status_code == 401
    assert client.post(LOOKUP,headers=root,json={'phone':LOCAL}).status_code == 403
    assert client.post(LOOKUP,headers=auth,json={'phone':OTHER}).json == {'found':False}
    assert client.post(LOOKUP,headers=auth,json={'phone':OTHER,'branch_id':'123'}).status_code == 400
    assert client.post(LOOKUP+'?branch_id=123',headers=auth,json={'phone':OTHER}).status_code == 400
    assert client.post(LOOKUP,headers=auth,json={'phone':LOCAL}).json == dict(found=True,name='Client A',role='Клиент')
    assert client.post('/api/v1/messages',headers=auth,json={}).status_code == 403
    for path in ('branches/123/clients/lookup','branches/12/clients/lookup','codes/sms','calls/verify'):
        assert client.post('/api/v1/'+path,headers=auth,json={'phone':OTHER}).status_code == 403
    assert client.get('/api/v1/reviews',headers=auth).status_code == 403
    other = login(client,'tenant-b')
    assert 'Branch key' not in client.get('/admin/branch-api').text
    for token_id in (root_id,identifier):
        url = MANAGE+'/'+str(token_id)
        client.delete(url,headers={'X-CSRF-Token':other})
        assert client.patch(url,json={'yc_lookup':False},headers={'X-CSRF-Token':other}).status_code == 404
    assert client.post('/api/v1/branches/12/clients/lookup',headers=root,json={'phone':LOCAL}).json['found']
    assert client.post(LOOKUP,headers=auth,json={'phone':LOCAL}).json['found']
    client.delete(MANAGE+'/'+str(identifier),headers={'X-CSRF-Token':login(client)})
    assert client.post(LOOKUP,headers=auth,json={'phone':LOCAL}).status_code == 401


def test_crm_lookup_is_optional_scoped_and_staff_has_precedence(api,monkeypatch):
    monkeypatch.setattr(config,'YCLIENTS_ENABLED',True)
    api.identity.save_integration('super',12,'yclients',{'user_token':'synthetic-user','partner_token':'synthetic-partner'})
    directory = Mock()
    directory.staff_for_branch.return_value = [{'phone':LOCAL,'name':'Also staff'}]
    directory.find_clients_by_phone.return_value = [{'phone':OTHER,'name':'CRM contact'}]
    api.web.module.product_services().yclients_client_sync.crm = directory
    csrf = login(api.client)
    assert 'name="yc_lookup"' in api.client.get('/admin/branch-api').text
    identifier, auth = issue(api,csrf,yc_lookup=True)
    def lookup(phone):
        return api.client.post(LOOKUP,headers=auth,json={'phone':phone})
    assert lookup(LOCAL).json == dict(found=True,name='Client A',role='Сотрудник')
    assert lookup(OTHER).json == dict(found=True,name='CRM contact',role='Клиент')
    directory.staff_for_branch.assert_called_with('12')
    directory.find_clients_by_phone.assert_called_once_with('12', OTHER)
    directory.staff_for_branch.side_effect = YClientsError('offline')
    assert lookup(OTHER).status_code == 503
    assert api.client.patch(MANAGE+'/'+str(identifier),json={'yc_lookup':False},
                            headers={'X-CSRF-Token':csrf}).status_code == 204
    assert lookup(OTHER).json == {'found':False}
    with api.identity.product.connect() as db:
        links = read_document(db,'links.json')
        links[api.web.token_a]['client_role'] = 'employee'
        write_document(db,'links.json',links)
    assert lookup(LOCAL).json['role'] == 'Сотрудник'
    assert directory.staff_for_branch.call_count == 3


def test_delivery_uses_configured_phone_service_only(api,monkeypatch):
    csrf = login(api.client)
    _, auth = issue(api,csrf,['messages_send'])
    send = Mock(return_value={'status':'accepted'})
    monkeypatch.setattr(api.identity,'sender',send)
    def call(path, **body):
        return api.client.post('/api/v1/'+path,headers=auth,json=body)
    assert call('clients/lookup',phone=LOCAL).status_code == 403
    assert call('messages',phone=OTHER,text='test').status_code == 409
    api.identity.save_integration('tenant-a',12,'chatpush',{'token':'synthetic-token'})
    assert call('messages',phone=OTHER,text='test',channel='sms').status_code == 400
    assert call('messages',phone=OTHER,text=' ').status_code == 400
    send.assert_not_called()
    assert call('messages',phone=OTHER,text='test').json == {'status':'accepted'}
    assert send.call_args.args[:3] == ('chatpush', OTHER, 'test')
    assert send.call_args.args[3]['branch_id'] == '12'
    assert call('codes',phone=OTHER).status_code == 429
    monkeypatch.setattr('messenger_service.PHONE_SERVICES',{'chatpush':'synthetic_transport'})
    code = call('codes',phone=LOCAL,template='{branch_name} / {code}').json
    assert len(code)==6 and code.isdigit()
    assert send.call_args.args[:3] == ('synthetic_transport',LOCAL,'Branch 12 / '+code)
    api.identity.set_delivery_service('tenant-a',12,'disabled',{})
    assert call('messages',phone=OTHER,text='test').status_code == 409
    assert send.call_count == 2


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')
def test_branch_api_in_browser(web,browser_ui,tmp_path,monkeypatch):
    migrate_legacy(tmp_path,activate=True)
    monkeypatch.setattr(web.auth,'store',DocumentStore(tmp_path/'admins.json'))
    monkeypatch.setattr(config,'YCLIENTS_ENABLED',True)
    web.module.product_services().identity.save_integration('super',12,'yclients',
        {'user_token':'synthetic-user','partner_token':'synthetic-partner'})
    page, origin, expect, errors = browser_ui
    sign_in(page,origin,'tenant-a')
    page.goto(origin+'/admin/branch-api')
    page.get_by_label('Название интеграции').fill('Branch reader')
    toggle = page.locator('[name=yc_lookup]')
    expect(toggle).to_be_disabled()
    page.locator('input[value=client_lookup]').check()
    toggle.check()
    page.get_by_role('button',name='Создать токен').click()
    expect(page.locator('#apiTokenValue')).to_be_visible()
    page.get_by_role('button',name='Готово').click()
    page.reload()
    saved = page.locator('[data-lookup]')
    expect(saved).to_be_checked()
    saved.uncheck()
    expect(saved).to_be_enabled()
    page.reload()
    expect(saved).not_to_be_checked()
    page.set_viewport_size({'width':350,'height':760})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.once('dialog',lambda dialog:dialog.accept())
    page.get_by_role('button',name='Отозвать').click()
    expect(page.locator('#apiTokens tr')).to_have_count(0)
