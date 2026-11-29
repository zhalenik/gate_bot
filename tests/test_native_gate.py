import hashlib
import re
import secrets

import pytest

from test_ble_catalog import set_feature
from test_branch_hours_web import hours_web
from test_web_security import web

PATH = '/api/native/v1/gates/open'
BEACON = 'offline-north-01'


def test_gate_indices_survive_reordering_and_retire_on_deletion(monkeypatch):
    import sqlite3
    from contextlib import closing
    from storage import gate_indices as registry
    rows=[{'branch_id':i,'buttons':[{'type':'gate','stable_id':str(i),'phone':'same target'}]} for i in (1,2)]
    monkeypatch.setattr(registry.secrets,'randbelow',lambda _:0)
    with closing(sqlite3.connect(':memory:')) as db:
        before=registry.gate_indices(db,rows)
        assert len(set(before.values()))==2
        assert registry.gate_indices(db,list(reversed(rows)))==before
        db.execute('DELETE FROM gate_indices WHERE branch_id=?',('1',))
        after=registry.gate_indices(db,[{'branch_id':3,'buttons':[{'type':'gate','stable_id':'3'}]}])
        assert after['3','3'] not in before.values()


@pytest.fixture
def native(hours_web,monkeypatch):
    site = hours_web
    services = site.module.product_services()
    services.attach(site.module.access_service)
    from storage import config
    monkeypatch.setattr(config,'GATE_DRY_RUN',False)
    monkeypatch.setattr(config,'CLIENT_OUTBOUND_ENABLED',True)
    def enqueue_fake(phone,**kwargs):
        site.calls.append(phone)
        return {'status':'success','message':'Команда принята','delivery':'queued'}
    monkeypatch.setattr(site.module.access_service,'opener',enqueue_fake)
    phone = site.links.load_links()[site.token_a]['phone']
    credential = 'gbp_' + secrets.token_urlsafe(32)
    services.identity.people.bind_contact('telegram','7654321',phone)
    with services.store.connect() as db:
        db.execute('UPDATE phone_people SET token_hash=? WHERE phone=?',
                   (hashlib.sha256(credential.encode()).hexdigest(),phone))
    services.billing.activate_trial(12)
    set_feature(services,True)
    services.ble.update_inventory('super','create',BEACON,'TESTGATE')
    gate = site.branches.get_branch(12).buttons[0]
    services.ble.update_branch('tenant-a',12,{'action':'bind','bind_code':'TESTGATE','name':'Offline beacon',
                                             'location_id':'gate','stable_id':gate.stable_id,'gate_id':gate.id})
    services.ble.update_branch('tenant-a',12,{'action':'configure','enabled':True})
    client = site.app.test_client()
    def send(key='test-request', data=None):
        return client.post(PATH,json={'Beacon_ID':BEACON} if data is None else data,
                           headers={'Authorization':'Bearer '+credential,'Idempotency-Key':key})
    return site,services,client,credential,send


def test_ble_authorization_idempotency_notifications_and_index(native):
    site,services,client,credential,send = native
    assert client.post(PATH,json={'Beacon_ID':BEACON}).status_code==401
    assert send(data={'Beacon_ID':BEACON,'phone':'untrusted'}).status_code==400
    assert send(data={'Beacon_ID':'x'*81}).status_code==400
    # Sharing a phone does not merge the branch's gate identity or label.
    first=site.branches.get_branch(12).buttons[0]
    other=site.branches.get_branch(123).buttons[0]
    site.branches.update_settings(123,{'buttons':[{'stable_id':other.stable_id,'label':'Shared','type':'gate','phone':first.phone}]})
    assert re.fullmatch('[A-Z0-9]{3}',first.index)
    assert site.branches.get_branch(123).buttons[0].index==other.index!=first.index
    accepted=send()
    assert accepted.status_code==200 and accepted.json['confirmed'] is False
    assert send().json==accepted.json and len(site.calls)==1
    assert send(data={'Beacon_ID':'unknown'}).status_code==409
    services.ble.update_branch('tenant-a',12,{'action':'configure','enabled':False})
    denied=send('another-request')
    assert denied.status_code==403 and len(site.calls)==1
    with services.store.connect() as db:
        notices=[services.notifications._decrypt(row[0])['text'] for row in db.execute(
            "SELECT payload FROM message_outbox WHERE event='ble_result' AND channel='telegram' ORDER BY created")]
    assert notices==[accepted.json['message'],denied.json['message']]
    assert services.identity.people.revoke(credential)
    assert send().status_code==401


@pytest.mark.parametrize('revoke',['token','beacon','phone'])
def test_ble_hardware_guard_checks_again_after_queue_admission(native,revoke,monkeypatch):
    site,services,_,credential,send=native
    access=site.module.access_service
    monkeypatch.setattr(access,'opener',lambda *a,**kw:{'status':'success','delivery':'queued','message':'В очереди'})
    assert send().status_code==200
    with services.store.connect() as db:
        command=db.execute('SELECT command_id FROM access_command_routes').fetchone()[0]
    assert access.authorize_command(command)
    if revoke=='token':
        services.identity.people.revoke(credential)
    elif revoke=='beacon':
        services.ble.update_branch('tenant-a',12,{'action':'configure','enabled':False})
    else:
        with site.links.store.transaction() as links:
            links[site.token_a]['phone']='+15550190000'
    assert not access.authorize_command(command,start=True)
    from native_gate import reconcile_results
    reconcile_results(services.notifications)
    reconcile_results(services.notifications)
    with services.store.connect() as db:
        receipt=db.execute('SELECT result,settled FROM ble_requests').fetchone()
        assert receipt['settled'] and 'cancelled' in receipt['result']
        count=db.execute("SELECT COUNT(*) FROM message_outbox WHERE event='ble_result' AND channel='telegram'").fetchone()[0]
        assert count==(1 if revoke=='phone' else 2)


def test_stalled_request_cannot_dial_after_recovery(native,monkeypatch):
    import native_gate
    site,services,_,_,send=native
    choose=native_gate.choose_route
    def after_timeout(context,phone,beacon):
        with services.store.connect() as db:
            db.execute('UPDATE ble_requests SET created=created-200')
        native_gate.reconcile_results(services.notifications)
        return choose(context,phone,beacon)
    monkeypatch.setattr(native_gate,'choose_route',after_timeout)
    response=send()
    assert response.status_code==503 and response.json['delivery']=='unknown'
    assert send().json==response.json and not site.calls


def test_unrelated_or_guest_beacon_never_uses_another_branches_paid_channels(native):
    from native_gate import choose_route
    site,services,_,_,_=native
    phone='+15550190424'
    services.identity.people.bind_contact('max','91123',phone)
    provider=site.module.product_provider()
    notifications=services.notifications
    def pending(message):
        with services.store.connect() as db:
            rows=db.execute("SELECT * FROM message_outbox WHERE event='ble_result'").fetchall()
            return [(row,notifications._decrypt(row['payload'])) for row in rows
                    if notifications._decrypt(row['payload'])['text']==message]
    assert services.identity.people.cards(phone)=={}
    notifications.beacon_result(phone,None,'First refusal','first-refusal')
    row,payload=pending('First refusal')[0]
    assert row['branch_id'] is None and row['channel']=='max' and notifications._allowed(row,payload)
    guest=site.links.create_link({'branch_id':12,'phone':phone,'is_temporary':True})
    assert notifications._allowed(row,payload)
    token,route,_=choose_route(provider,phone,BEACON)
    assert token==guest and route
    notifications.beacon_result(phone,token,'Guest response','guest-response')
    guest_row,guest_payload=pending('Guest response')[0]
    assert guest_row['branch_id'] is None and guest_payload['beacon_branch']=='12'
    assert notifications._allowed(guest_row,guest_payload)
    unrelated=site.links.create_link({'branch_id':123,'phone':phone})
    assert choose_route(provider,phone,'other-beacon')[0] is None
    notifications.beacon_result(phone,None,'Unknown beacon','unknown-beacon')
    assert [(row['channel'],row['branch_id']) for row,_ in pending('Unknown beacon')]==[('max',None)]
    site.links.set_mailing_enabled(unrelated,False)
    assert not notifications._allowed(row,payload)
    assert notifications._allowed(guest_row,guest_payload)
    services.ble.update_branch('tenant-a',12,{'action':'configure','enabled':False})
    assert choose_route(provider,phone,BEACON)[:2]==(guest,None)
    site.links.create_link({'branch_id':12,'phone':phone,'mailing_enabled':False})
    assert not notifications._allowed(guest_row,guest_payload)
