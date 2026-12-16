"""Branch controls, delivery priorities and administrative events with offline transports."""
import pytest
import time

from messenger_service import MessengerService
from product_notifications import ProductNotifications
from storage import config
from test_identity_product import identities
from test_client_notification_web import preferences_web
from test_web_security import web, login, post


def test_new_channels_follow_recipient_and_disabled_sms_stays_off(identities,monkeypatch):
    s=identities
    monkeypatch.setattr(config,'YC_PARTNER_TOKEN','offline-partner')
    s.branches.update_settings('11',{'sms_notifications_enabled':True})
    sms=s.links.create_link({'branch_id':11,'phone':'+15550120101'})
    assert s.service.prefs_for_token(sms)['effective_channels']['sms']
    s.service.save_integration('north','11','chatpush',{'token':'offline-chatpush'})
    cp=s.links.create_link({'branch_id':11,'phone':'+15550120102'})
    s.service.save_integration('owner','11','yclients',{'user_token':'offline-yc'})
    yc=s.links.create_link({'branch_id':11,'phone':'+15550120103','id_ycl':19})
    assert all(s.service.prefs_for_token(t)['effective_channels']['messengers'] for t in (cp,yc))
    with s.product.connect() as db:
        service=MessengerService(s.service)
        assert service.plan(db,11,cp)['provider']=='chatpush'
        assert service.plan(db,11,yc)['provider']=='yclients'
    s.branches.update_settings('11',{'sms_notifications_enabled':False})
    s.branches.update_settings('11',{'sms_notifications_enabled':True})
    assert not s.service.prefs_for_token(sms)['channels']['sms']
    assert s.service.prefs_for_token(cp)['channels']['messengers']

    service.save('north','11','sms')
    fresh=s.links.create_link({'branch_id':11,'phone':'+15550120104','id_ycl':20})
    assert s.service.prefs_for_token(fresh)['channels']['messengers']
    assert not s.service.prefs_for_token(fresh)['channels']['sms']
    s.service.save_prefs_for_token(fresh,{'enabled':True,'channels':{'sms':True}})
    notices=ProductNotifications(s.service,s.links,s.branches,s.billing)
    for token in (cp,fresh):
        notices.enqueue({**s.links.load_links()[token],'token':token,'event':'granted'})
    with s.product.connect() as db:
        rows=db.execute('SELECT channel,payload FROM message_outbox WHERE audience="client"').fetchall()
    assert [(row['channel'],notices._decrypt(row['payload'])['token']) for row in rows]==[('sms',fresh)]


def test_events_control_web_and_queued_external_separately(identities,monkeypatch):
    s=identities;sent=[]
    n=ProductNotifications(s.service,s.links,s.branches,s.billing,sender=lambda *args:sent.append(args) or {'status':'accepted'})
    ticket=s.service.issue_bind_ticket('north','telegram')
    s.service.bind_ticket('telegram','71009',ticket)
    s.service.save_admin_preferences('north',{'events':{'gate_requested':{'telegram':True}}})
    n.event('gate_requested','11',{'event_id':'first'})
    s.service.select_admin_events('north',[])
    n.event('gate_requested','11',{'event_id':'second'})
    n.process_once()
    assert not sent
    with s.product.connect() as db:
        person=s.service.web_admin('north')['person_id']
        assert db.execute('SELECT count(*) FROM notification_inbox WHERE person_id=? AND event="gate_requested"',(person,)).fetchone()[0]==1
    s.service.select_admin_events('north',['gate_requested'])
    assert s.service.admin_preferences('north')['events']['gate_requested']['telegram']
    monkeypatch.setattr(config,'CLIENT_OUTBOUND_ENABLED',False)
    monkeypatch.setattr(config,'ADMIN_OUTBOUND_ENABLED',True)
    n.event('gate_requested','11',{'event_id':'third'})
    n.process_once()
    assert [args[0] for args in sent]==['telegram']


def test_branch_journal_scope_content_pause_and_resume(preferences_web,monkeypatch):
    web,identity=preferences_web
    n=web.module.product_services().notifications
    browser=web.app.test_client();csrf=login(browser,'tenant-a')
    page='/admin/client-notices'
    with n.store.connect() as db:
        for branch,message,token in [('12','Branch example',web.token_a),('123','Other example',web.token_b)]:
            n._enqueue('snapshot:'+branch,'client','access_granted',branch,'email','sample@example.invalid',
                       {'token':token,'text':message+' /opn/'+token},db)
    settings=browser.get(page)
    assert settings.status_code==200 and 'Шаблоны уведомлений' in settings.text
    assert 'Branch example' not in settings.text and 'История отправки' not in settings.text
    journal='/admin/client-delivery'
    view=browser.get(journal)
    assert view.status_code==200 and 'Branch example' in view.text and 'Other example' not in view.text
    assert 'Очередь отправки уведомлений' in view.text and 'История отправки' in view.text
    assert 'Шаблоны уведомлений' not in view.text and 'Очистить очередь' not in view.text
    assert web.token_a in view.text and web.token_b not in view.text
    assert browser.get(journal+'?branch_id=123').status_code==403
    assert browser.get(page+'?branch_id=123').status_code==403
    def toggle(branch,enabled):
        return browser.post(page,data={'csrf_token':csrf,'branch_id':branch,'enabled':enabled})
    assert toggle('123','0').status_code==403
    before=identity.prefs_for_token(web.token_a)
    assert toggle('12','0').status_code==302
    after=identity.prefs_for_token(web.token_a)
    assert not after['delivery_enabled'] and after['channels']==before['channels']
    with pytest.raises(PermissionError):
        identity.save_prefs_for_token(web.token_a,{'enabled':False,'channels':{}})
    assert n.send('email','example@example.invalid','test',{'event':'manual_pass','branch_id':'12'})['code']=='outbound_disabled'
    assert toggle('12','1').status_code==302
    assert identity.prefs_for_token(web.token_a)['delivery_enabled']
    monkeypatch.setattr(config,'CLIENT_OUTBOUND_ENABLED',False)
    assert not identity.prefs_for_token(web.token_a)['delivery_enabled']
    assert identity.prefs_for_token(web.token_a)['channels']==before['channels']


def test_read_all_limited_to_current_account(preferences_web):
    web,identity=preferences_web
    n=web.module.product_services().notifications
    browser=web.app.test_client()
    with n.store.connect() as db:
        for name,branch in [('tenant-a','12'),('tenant-b','123')]:
            person=identity.web_admin(name)['person_id']
            if not person:
                identity.attach_console_account(name,'+15550120'+('101' if branch=='12' else '102'))
                person=identity.web_admin(name)['person_id']
            db.execute('INSERT INTO notification_inbox VALUES(?,?,?,?,?,1,NULL)',(name,person,branch,'gate_requested',n._encrypt({'text':'Offline notice'})))
    csrf=login(browser,'tenant-a')
    assert post(browser,csrf,'/admin/api/notification-inbox/read-all',{}).status_code==200
    with n.store.connect() as db:
        assert db.execute('SELECT read_at FROM notification_inbox WHERE id="tenant-a"').fetchone()[0]
        assert not db.execute('SELECT read_at FROM notification_inbox WHERE id="tenant-b"').fetchone()[0]


def test_queue_ttl_survives_pause_and_rechecks_at_modem(identities, monkeypatch):
    s = identities
    notices = ProductNotifications(s.service, s.links, s.branches, s.billing, sender=s.service.sender)
    stamp = time.time()
    with s.product.connect() as db:
        old = notices._enqueue('old', 'client', 'access_granted', '11', 'sms', 'test',
                               {'text':'old'}, db, created=stamp - 7201)
        young = notices._enqueue('young', 'desk_reply', 'desk_reply', '11', 'max', 'test',
                                 {'text':'young'}, db, created=stamp - 60)
    s.branches.update_settings('11', {'client_notifications_enabled':False})
    for globally_enabled in (False, True):
        monkeypatch.setattr(config, 'CLIENT_OUTBOUND_ENABLED', globally_enabled)
        notices.process_once()
        with s.product.connect() as db:
            states = dict(db.execute('SELECT id,state FROM message_outbox WHERE id IN (?,?)',(old,young)))
            assert states == {old:'expired',young:'pending'}
    s.branches.update_settings('11', {'client_notifications_enabled':True})
    assert not notices._authorize_queued_sms('test',{'queued_at':stamp-7201,'event':'manual_pass'})
    assert not s.sent


def test_queue_controls_scoped_and_event_selection(preferences_web):
    from notification_policy import queue_policy
    web, identity = preferences_web
    notices = web.module.product_services().notifications
    browser = web.app.test_client()
    csrf = login(browser,'tenant-a')
    url = '/admin/client-notices'
    def save(action, **fields):
        destination = '/admin/client-delivery' if action == 'clear_queue' else url
        return browser.post(destination, data={'csrf_token':csrf,'action':action,**fields})
    assert save('queue_policy',minutes='5').status_code==403
    assert save('clear_queue',confirm='all').status_code==403
    assert browser.post(url, data={'csrf_token':csrf, 'action':'clear_queue'}).status_code==403
    assert save('events',branch_id='123').status_code==403
    assert save('events',branch_id='12',events=['desk_reply']).status_code==302
    with notices.store.connect() as db:
        hidden = notices._enqueue('hidden','client','access_granted','12','email','test',{'text':'test'},db)
        pending = notices._enqueue('pending','desk_reply','desk_reply','12','telegram','test',{'text':'test'},db)
        other = notices._enqueue('other','client','access_granted','123','email','test',{'text':'test'},db)
        admin = notices._enqueue('admin','admin','access_changed','12','email','test',{'text':'test'},db)
        assert not db.execute('SELECT 1 FROM message_outbox WHERE id=?',(hidden,)).fetchone()
    csrf = login(browser,'super')
    assert save('queue_policy',minutes='0').status_code==400
    assert save('queue_policy',minutes='10',events=['ble_result','desk_reply']).status_code==302
    assert save('clear_queue').status_code==400
    assert 'Очистить очередь во всех филиалах' in browser.get('/admin/client-delivery').text
    assert save('clear_queue',confirm='all').status_code==302
    with notices.store.connect() as db:
        assert queue_policy(db)['minutes']==10
        states=dict(db.execute('SELECT id,state FROM message_outbox WHERE id IN (?,?,?)',(pending,other,admin)))
        assert states=={pending:'cancelled',other:'cancelled',admin:'pending'}
        replay=notices._enqueue('pending','desk_reply','desk_reply','12','telegram','test',{'text':'test'},db)
        assert db.execute('SELECT state FROM message_outbox WHERE id=?',(replay,)).fetchone()[0]=='cancelled'
    assert not notices._authorize_queued_sms('test',{'event':'manual_pass','queued_at':time.time()})


def test_delivery_filters_include_direct_notices_and_preserve_scope_in_office(preferences_web):
    web, identity = preferences_web
    identity.attach_console_account('tenant-a', '+15550100901')
    notices = web.module.product_services().notifications
    with notices.store.connect() as db:
        notices._enqueue('desk', 'desk_reply', 'desk_reply', '12', 'telegram', 'test',
                         {'text':'Waiting for Telegram'}, db)
        notices._enqueue('admin', 'admin', 'access_changed', '12', 'email', 'test',
                         {'text':'Internal notification'}, db)
        for key, branch, state in [('foreign','123','queued'), ('waiting','12','queued'), ('broken','12','failed')]:
            payload = notices._encrypt({'text':'Direct ' + key, 'target':'test'})
            db.execute('INSERT INTO message_effects VALUES(?,?,NULL,1)', (key, state))
            db.execute('INSERT INTO client_direct_notices VALUES(?,?,"sms",?,1)', (key, branch, payload))
    browser = web.app.test_client()
    csrf = login(browser, 'tenant-a')
    for cabinet in ('admin', 'office'):
        journal = '/' + cabinet + '/client-delivery'
        waiting = browser.get(journal + '?status=waiting')
        assert waiting.status_code == 200 and '<strong>2</strong>' in waiting.text
        assert 'Waiting for Telegram' in waiting.text and 'Direct waiting' in waiting.text
        assert all(text not in waiting.text for text in ('Internal notification','Direct foreign','Direct broken'))
        errors = browser.get(journal + '?status=errors')
        assert 'Direct broken' in errors.text and 'Direct waiting' not in errors.text
        assert browser.get(journal + '?status=invalid').status_code == 400
        assert browser.get(journal + '?branch_id=123').status_code == 403
    settings = '/office/client-notices'
    assert 'Шаблоны уведомлений' in browser.get(settings).text
    assert browser.post(settings, data={'csrf_token':csrf,'branch_id':'123','enabled':'0'}).status_code == 403
    saved = browser.post(settings, data={'csrf_token':csrf,'branch_id':'12','enabled':'0'})
    assert saved.status_code == 302 and saved.location.startswith(settings)
    assert 'Рассылка филиала приостановлена' in browser.get('/office/client-delivery').text
    assert not web.calls


@pytest.mark.parametrize(('user','phone'), [('north','+15550100888'),('owner','+15550100999')])
def test_same_bot_recipient_admin_events_and_branch_channels_stay_independent(identities,user,phone):
    s=identities
    bot_id='71020'
    s.service.bind_ticket('telegram',bot_id,s.service.issue_bind_ticket(user,'telegram'))
    if user=='north':
        first=next(token for token,card in s.links.load_links().items() if card.get('phone')==phone)
    else:
        first=s.links.create_link({'branch_id':11,'phone':phone})
    second=s.links.create_link({'branch_id':12,'phone':phone})
    s.links.bind_identity('telegram',bot_id,token=second)
    s.service.save_prefs_for_token(first,{'enabled':False,'channels':{}})
    s.service.save_prefs_for_token(second,{'enabled':True,'channels':{'telegram':True}})
    s.service.save_admin_preferences(user,{'events':{'gate_requested':{'telegram':True}}})
    assert s.service.prefs_for_token(second)['effective_channels']['telegram']
    assert not s.service.prefs_for_token(first)['effective_channels']['telegram']
    assert any(r['target']==bot_id for r in s.service.contacts_for_admin_events('11','gate_requested'))
    assert any(r['target']==bot_id for r in s.service.contacts_for_admin_events('12','gate_requested')) == (user=='owner')
    s.service.save_admin_preferences(user,{'events':{'gate_requested':{'telegram':False}}})
    assert not any(r['target']==bot_id for r in s.service.contacts_for_admin_events('11','gate_requested'))
    assert s.service.prefs_for_token(second)['effective_channels']['telegram']
