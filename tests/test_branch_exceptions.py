"""Client-level hours and branch sharing controls, with local fixtures only."""
import os

import pytest

from bot_state import BotStateStore
from bot_workflows import BotWorkflows
from branch_hours import CLOSED_MESSAGE
from desk_bot import client_key
from test_branch_hours import closed
from test_branch_hours_web import hours_web
from test_gate_qr import qr, shared_gate, verify
from test_identity_product import identities, PHONE
from test_native_gate import native
from test_product_integration import product
from test_ui_browser import browser_ui, sign_in
from test_web_security import web, login, post


def test_scoped_settings_and_direct_public_endpoints(hours_web):
    site = hours_web
    client = site.app.test_client()
    csrf = login(client)
    switch = '/admin/api/branches/{}/notification-settings'
    update = '/admin/api/update-user'
    assert post(client,csrf,switch.format(123),{'sharing_enabled':False}).status_code==403
    assert post(client,csrf,switch.format(12),{'sharing_enabled':'false'}).status_code==400
    assert post(client,csrf,update,{'token':site.token_b,'schedule_exempt':True}).status_code==404
    assert post(client,csrf,update,{'token':site.token_a,'schedule_exempt':'true'}).status_code==400
    assert site.branches.get_branch(12).sharing_enabled
    assert post(client,csrf,switch.format(12),{'sharing_enabled':False}).status_code==200
    assert not client.get('/admin/api/branch-settings?branch_id=12').json['settings']['sharing_enabled']
    assert site.branches.get_branch(123).sharing_enabled
    for path in ('/opn/'+site.token_a, '/pwa/'+site.token_a+'/gate'):
        page = client.get(path).get_data(as_text=True)
        assert 'data-desk-share' not in page and 'data-desk-open' in page
    before = site.links.load_links()
    share = '/api/pass/'+site.token_a+'/share'
    assert post(client,csrf,share,{'key':'guest-test','no_phone':True}).status_code==403
    assert site.links.load_links()==before

    closed(site.branches,12)
    status = '/api/access/status'
    assert not post(client,csrf,status,{'token':site.token_a,'schedule_exempt':True}).json['access_hours']['open']
    assert post(client,csrf,update,{'token':site.token_a,'schedule_exempt':True}).status_code==200
    assert client.get('/admin/api/users').json['users'][0]['schedule_exempt']
    assert post(client,csrf,status,{'token':site.token_a}).json['access_hours']['open']
    button_id = site.branches.get_branch(12).buttons[0].id
    assert post(client,csrf,'/open-gate',{'token':site.token_a,'button_id':button_id}).status_code==200
    site.links.revoke_link(site.token_a)
    assert post(client,csrf,'/open-gate',{'token':site.token_a,'button_id':button_id}).status_code==403
    assert len(site.calls)==1


def test_selective_sharing_is_scoped_and_guest_cannot_inherit_it(hours_web):
    site = hours_web
    client = site.app.test_client()
    csrf = login(client)
    site.branches.update_settings(12, {'sharing_enabled':False})
    site.branches.update_settings(123, {'sharing_enabled':False})
    update = '/admin/api/update-user'
    assert post(client,csrf,update,{'token':site.token_b,'sharing_exempt':True}).status_code==404
    assert post(client,csrf,update,{'token':site.token_a,'sharing_exempt':'true'}).status_code==400
    share = '/api/pass/'+site.token_a+'/share'
    request = {'key':'share-selected','no_phone':True}
    assert post(client,csrf,share,{**request,'sharing_exempt':True}).status_code==403
    assert post(client,csrf,update,{'token':site.token_a,'sharing_exempt':True}).status_code==200
    card = next(u for u in client.get('/admin/api/users').json['users'] if u['token']==site.token_a)
    assert card['sharing_exempt'] and not card['branch_sharing_enabled']
    assert not site.links.get_link(site.token_b).get('sharing_exempt')
    for path in ('/opn/'+site.token_a, '/pwa/'+site.token_a+'/gate'):
        assert 'data-desk-share' in client.get(path).text
    assert post(client,csrf,'/api/access/status',{'token':site.token_a}).json['sharing_enabled']
    guest = post(client,csrf,share,request).json['path'].rsplit('/',1)[1]
    assert not client.get('/api/pass/'+guest+'/desk').json['sharing_enabled']
    assert post(client,csrf,'/api/pass/'+guest+'/share',request).status_code==403
    assert post(client,csrf,update,{'token':site.token_a,'sharing_exempt':False}).status_code==200
    assert post(client,csrf,share,request).status_code==403
    assert site.links.verify_token(guest) and not site.calls


@pytest.mark.parametrize('platform',['telegram','max'])
def test_stale_bot_sharing_and_new_guest_do_not_bypass_controls(product,platform):
    p = product
    if platform=='max':
        p.links.bind_identity(platform,'77',token=p.token)
    p.services.attach(p.access)
    desk = p.services.desk
    flows = BotWorkflows(p.access,BotStateStore(p.root/'exceptions.sqlite3'))
    callback = 'x:share:'+client_key(p.token)
    p.links.update_user(p.token,{'schedule_exempt':True})
    guest = desk.share(p.token,no_phone=True,key='guest-first')['path'].rsplit('/',1)[1]
    stale = flows.action(platform,'77',callback)['actions'][0]['callback']
    p.branches.update_settings(10,{'sharing_enabled':False})
    assert not any(a.get('callback')==callback for a in flows.actions(platform,'77'))
    assert desk.client_view(p.token)['share_delivery'] is False
    for value in (callback,stale):
        with pytest.raises(PermissionError):
            flows.action(platform,'77',value)
    with pytest.raises(PermissionError):
        desk.share(p.token,no_phone=True,key='guest-first')
    p.links.update_user(p.token,{'sharing_exempt':True})
    assert any(a.get('callback')==callback for a in flows.actions(platform,'77'))
    pending = flows.action(platform,'77',callback)['actions'][0]['callback']
    p.links.update_user(p.token,{'sharing_exempt':False})
    with pytest.raises(PermissionError):
        flows.action(platform,'77',pending)
    assert p.links.verify_token(guest)
    gate = p.branches.get_branch(10).buttons[0].id
    closed(p.branches,10)
    assert p.access.open_for_token(guest,gate)['message']==CLOSED_MESSAGE
    assert p.access.menu_for_identity(platform,'77')[0]['access_hours']['open']
    assert p.access.open_for_identity(platform,'77',10,gate)['status']=='success'


def test_coalesced_command_retains_only_the_independently_authorized_card(product):
    p = product
    second = p.links.create_link({'branch_id':10,'phone':'+15550111114','schedule_exempt':True})
    gate = p.branches.get_branch(10).buttons[0].id
    for key,token in [('ordinary',p.token),('exception',second)]:
        assert p.access.open_for_token(token,gate,request_id=key)['status']=='success'
    assert len(p.calls)==1
    closed(p.branches,10)
    with p.services.store.connect() as db:
        command = db.execute('SELECT id FROM hardware_commands').fetchone()[0]
    assert p.access.authorize_command(command)
    with p.services.store.connect() as db:
        assert dict(db.execute('SELECT id,status FROM gate_requests'))=={'ordinary':'cancelled','exception':'queued'}
    p.links.update_user(second,{'schedule_exempt':False})
    assert not p.access.authorize_command(command,start=True)
    assert p.services.billing.subscription_view(10)['reserved']==0


@pytest.mark.parametrize('shared',[False,True])
def test_exempt_qr_first_visit_and_revocation(qr,shared):
    closed(qr.base.branches,11)
    if shared:
        shared_gate(qr)
        closed(qr.base.branches,12)
        qr.base.links.create_link({'branch_id':12,'phone':PHONE})
    qr.base.links.update_user('example-client',{'schedule_exempt':True})
    state = qr.svc.state(qr.raw)
    assert state['state']=='closed' and state['can_check_exemption']
    assert qr.svc.request_code(qr.raw,'+15550100900','visitor')['state']=='closed'
    assert not qr.base.sent
    device = verify(qr)
    assert qr.svc.state(qr.raw,device)['branch_id']=='11'
    mini = qr.svc.mini_device(qr.raw,PHONE)
    assert qr.svc.state(qr.raw,mini)['state']=='active'
    assert qr.svc.open(qr.raw,device,'authorized-qr-12345')['status']=='success'
    qr.base.links.update_user('example-client',{'schedule_exempt':False})
    assert qr.svc.state(qr.raw,device)['state']=='closed'
    assert qr.svc.state(qr.raw,mini)['state']=='closed'
    assert len(qr.calls)==1


def test_ble_uses_the_same_exception_and_rechecks_at_start(native):
    site,services,_,_,send = native
    closed(site.branches,12)
    assert send('closed').status_code==403
    site.links.update_user(site.token_a,{'schedule_exempt':True})
    assert send('exempt').status_code==200
    with services.store.connect() as db:
        command = db.execute('SELECT id FROM hardware_commands').fetchone()[0]
    assert site.module.access_service.authorize_command(command)
    site.links.update_user(site.token_a,{'schedule_exempt':False})
    assert not site.module.access_service.authorize_command(command,start=True)


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')
def test_controls_in_browser_and_pwa(hours_web,browser_ui):
    site = hours_web
    page,origin,expect,_ = browser_ui
    closed(site.branches,12)
    sign_in(page,origin,'tenant-a')
    page.locator('#usersTableBody .client-name-link').first.click()
    expect(page.locator('[name=sharing_exempt]')).to_have_count(0)
    page.get_by_label('Доступ вне зависимости от расписания').check()
    with page.expect_response('**/admin/api/update-user') as saved:
        page.get_by_role('button',name='Сохранить',exact=True).click()
    assert saved.value.status==200
    page.goto(origin+'/admin/settings#notifications')
    # Before the settings request completes the disabled switch is unchecked.
    # Playwright's uncheck() would therefore finish without sending a change.
    sharing = page.locator('#settingsSharing')
    expect(sharing).to_be_enabled()
    expect(sharing).to_be_checked()
    with page.expect_response('**/branches/12/notification-settings') as saved:
        sharing.uncheck()
    assert saved.value.status==200
    page.reload()
    expect(sharing).to_be_enabled()
    expect(sharing).not_to_be_checked()
    page.goto(origin+'/pwa/'+site.token_a+'/gate')
    expect(page.locator('[data-desk-share]')).to_have_count(0)
    expect(page.locator('.button-gate')).to_be_enabled()
    page.locator('[data-desk-open]').click()
    expect(page.locator('[data-desk-open-chat]')).to_be_visible()
    page.goto(origin+'/admin/users')
    page.locator('#usersTableBody .client-name-link').first.click()
    page.get_by_label('Разрешить делиться ссылкой',exact=True).check()
    with page.expect_response('**/admin/api/update-user') as saved:
        page.get_by_role('button',name='Сохранить',exact=True).click()
    assert saved.value.status==200
    page.goto(origin+'/opn/'+site.token_a)
    expect(page.locator('[data-desk-share]')).to_be_visible()
    gate = site.branches.get_branch(12).buttons[0]
    services = site.module.product_services()
    qr = services.provider(site.auth,site.module.access_service)['gate_qr']
    raw = qr.admin_view('tenant-a','12',gate.stable_id,'create')['url'].rsplit('/',1)[1]
    page.goto(origin+'/gate/'+raw)
    expect(page.locator('#qrPhoneForm')).to_be_hidden()
    page.get_by_role('button',name='У меня есть доступ вне расписания').click()
    expect(page.locator('#qrPhoneForm')).to_be_visible()
    assert not site.calls
