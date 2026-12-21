"""Offline verification using the production journal and fake DNS, TLS and serial state."""
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import call_verification as calls
from sim800c import CallQueue
from telephony_store import TelephonyStore
from test_service_api import api, web, PHONE


PATH = '/api/v1/calls/verify'
RECEIVER = '+15550100107'
URL = 'https://receiver.example/calls?id=sample'


@pytest.fixture
def receiver(api, monkeypatch):
    resolver = Mock(return_value=[(2, 1, 0, '', ('1.1.1.1', 443))])
    monkeypatch.setattr(calls.socket, 'getaddrinfo', resolver)
    service = api.web.module.product_provider()['call_verification']
    now = [1777000000.]
    service.clock = lambda: now[0]
    driver = SimpleNamespace(port='TEST', last_status={'state':'ok', 'sim':'READY', 'registration':'home',
                                                       'checked_at':calls.iso(now[0])})
    row = {'id':'primary', 'phone':RECEIVER, 'call_enabled':True}
    hardware = CallQueue(devices=[(row, driver)], enabled=True, dry_run=False)
    hardware.monitor_started = True
    service.notices.hardware = hardware
    key, header = api.issue(['call_verification'])
    def create(**changes):
        return api.client.post(PATH, headers=header, json={'phone':PHONE, 'webhook_url':URL, **changes})
    def ring(phone=PHONE, modem='primary', direction='incoming', offset=0):
        journal = TelephonyStore(service.notices.telephony.store.path, modem_id=modem)
        record = journal.add('call', direction, phone=phone, timestamp=calls.iso(now[0]+offset))
        return journal, record
    return SimpleNamespace(service=service, hardware=hardware, driver=driver, create=create, now=now,
                           ring=ring, key=key, resolver=resolver)


def test_authenticated_local_lookup(api):
    path = '/api/v1/branches/12/clients/lookup'
    body = {'phone':'+7 (000) 000-01-01'}
    assert api.client.post(path, json=body).status_code == 401
    _, header = api.issue(['client_lookup'])
    assert api.client.post(PATH, headers=header, json=body).status_code == 403
    assert api.client.post(path, headers=header, json=body).json == {'found':True,'name':'Client A','role':'Клиент'}
    assert api.client.post(path, headers=header, json={'phone':'+70000000202'}).json == {'found':False}
    assert api.client.post(path, headers=header, json={'phone':None}).status_code == 400
    assert api.client.post(path.replace('12','9'), headers=header, json=body).status_code == 404


def test_two_minute_window_and_delayed_caller_id(receiver, monkeypatch):
    r = receiver
    deliver = Mock(return_value=True)
    monkeypatch.setattr(calls, 'send_webhook', deliver)
    result = r.create(reference='order-17')
    assert result.status_code == 202
    data = result.json
    assert data['expires_in'] == 120 and data['modem_phone'] == RECEIVER
    assert r.create().status_code == 409
    with r.service.store.connect() as db:
        raw = db.execute('SELECT payload FROM service_call_checks').fetchone()[0]
        assert URL not in raw and data['webhook_secret'] not in raw and PHONE not in raw
    r.ring(offset=-1)
    r.ring(modem='other')
    r.ring(direction='outgoing')
    r.ring(phone=RECEIVER)
    journal, record = r.ring(phone=None)
    assert not r.service.process_once()
    deliver.assert_not_called()
    journal.update(record, phone=PHONE)
    r.now[0] += 1
    assert r.service.process_once()
    journal.update(record, status='ended')
    assert not r.service.process_once()
    deliver.assert_called_once_with(URL, data['webhook_secret'],
        {'event':'call_received','phone':PHONE,'modem_phone':RECEIVER,'reference':'order-17',
         'received_at':calls.iso(r.now[0]-1),'request_id':data['request_id']})


def call_stages(service, request_id):
    with service.store.connect() as db:
        rows = db.execute("""SELECT result FROM api_events WHERE request_id=?
                             AND operation IN ('verify_call','call_event') ORDER BY id""", (request_id,))
        return [r['result'] for r in rows]


@pytest.mark.parametrize('bridge_first', [True, False])
def test_verified_call_is_archived_without_notifications_in_either_reader_order(api, receiver, monkeypatch, bridge_first):
    r = receiver
    notices = r.service.notices
    api.identity.attach_console_account('super', '+15550100108')
    notices.bridge_telephony()
    publish = Mock(wraps=notices.event)
    monkeypatch.setattr(notices, 'event', publish)
    deliver = Mock(side_effect=[False, True])
    monkeypatch.setattr(calls, 'send_webhook', deliver)
    request_id = r.create().json['request_id']
    r.now[0] += 119
    journal, record_id = r.ring(phone=None)
    r.now[0] += 2
    notices.bridge_telephony()
    assert not r.service.process_once()
    publish.assert_not_called()
    journal.update(record_id, phone=PHONE)
    if bridge_first:
        notices.bridge_telephony()
    assert r.service.process_once()
    notices.bridge_telephony()
    r.now[0] += 4
    assert r.service.process_once()
    journal.update(record_id, status='ended')
    resumed = calls.CallVerification(notices)
    resumed.clock = r.service.clock
    notices.bridge_telephony()
    assert not resumed.process_once()
    publish.assert_not_called()
    assert journal.snapshot()['records'][record_id]['phone'] == PHONE
    assert deliver.call_count == 2 and deliver.call_args.args[2]['request_id'] == request_id
    assert call_stages(resumed, request_id) == ['waiting','matched','retry','delivered']
    with resumed.store.connect() as db:
        for table in ('message_outbox', 'notification_inbox'):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE event='call_received'").fetchone()
    # A new physical call from the same number is unrelated to the completed check.
    r.ring()
    notices.bridge_telephony()
    notices.bridge_telephony()
    publish.assert_called_once()
    assert publish.call_args.args[0] == 'call_received'


def test_unrelated_calls_remain_visible_and_missing_confirmation_expires(receiver, monkeypatch):
    r = receiver
    notices = r.service.notices
    notices.bridge_telephony()
    publish = Mock()
    monkeypatch.setattr(notices, 'event', publish)
    deliver = Mock()
    monkeypatch.setattr(calls, 'send_webhook', deliver)
    request_id = r.create().json['request_id']
    ordinary = [r.ring(offset=-1), r.ring(modem='other'), r.ring(phone=RECEIVER)]
    r.now[0] += 120
    ordinary.append(r.ring())
    notices.bridge_telephony()
    assert not r.service.process_once()
    r.now[0] += calls.CALLER_ID_GRACE
    assert not r.service.process_once()
    notices.bridge_telephony()
    assert {args.args[2]['event_id'] for args in publish.call_args_list} == {key for _,key in ordinary}
    assert call_stages(r.service, request_id) == ['waiting', 'expired']
    deliver.assert_not_called()


def test_serial_ring_then_delayed_clip_to_callback(receiver, monkeypatch):
    from test_sim800c import fake_modem
    import telephony_store
    r = receiver
    deliver = Mock(return_value=True)
    monkeypatch.setattr(calls, 'send_webhook', deliver)
    monkeypatch.setattr(telephony_store, 'stamp', lambda: calls.iso(r.now[0]))
    request_id = r.create().json['request_id']
    modem, serial = fake_modem()
    modem.inbox = TelephonyStore(r.service.notices.telephony.store.path, modem_id='primary')
    modem._open_locked()
    serial.incoming.extend(b'RING\r\n')
    original = serial.read
    def read(count):
        if not serial.incoming and not serial.commands:
            serial.incoming.extend(f'+CLIP: "{PHONE[1:]}",145\r\n'.encode())
        return original(count)
    monkeypatch.setattr(serial, 'read', read)
    modem.poll_events(.1)
    modem.close()
    assert serial.commands == ['ATH']
    assert r.service.process_once()
    assert deliver.call_args.args[2]['request_id'] == request_id


def test_timeout_revocation_and_retry_survive_restart(api, receiver, monkeypatch):
    r = receiver
    deliver = Mock(return_value=False)
    monkeypatch.setattr(calls, 'send_webhook', deliver)
    assert r.create().status_code == 202
    r.now[0] += 120
    r.ring()
    assert not r.service.process_once()
    r.now[0] += 1
    r.driver.last_status['checked_at'] = calls.iso(r.now[0])
    data = r.create(webhook_secret='private-synthetic-test-key').json
    assert 'webhook_secret' not in data
    r.now[0] += 119
    r.ring()
    r.now[0] += 2
    resumed = calls.CallVerification(r.service.notices)
    resumed.clock = r.service.clock
    assert resumed.process_once()
    assert not resumed.process_once()
    r.now[0] += 4
    assert resumed.process_once()
    assert deliver.call_args_list[0] == deliver.call_args_list[1]
    assert deliver.call_args.args[2]['request_id'] == data['request_id']
    assert api.client.delete('/admin/api/service-tokens/'+str(r.key),headers={'X-CSRF-Token':api.csrf}).status_code == 204
    r.now[0] += 17
    assert not resumed.process_once()


def test_webhook_address_and_hardware_checks(receiver):
    r = receiver
    for url in ['http://receiver.example','https://localhost/','https://127.0.0.1/','https://user@receiver.example',
                'https://receiver.example:8443/', URL+'#x', 'https://receiver.example//other.invalid']:
        assert r.create(webhook_url=url).status_code == 400
    r.hardware.dry_run = True
    assert r.create().status_code == 503
    r.hardware.dry_run = False
    r.hardware.running['primary'] = {}
    assert r.create().status_code == 503
    r.hardware.running.clear()
    r.driver.last_status['registration'] = 'searching'
    assert r.create().status_code == 503
    r.resolver.return_value.append((2,1,0,'',('10.0.0.1',443)))
    assert r.create().status_code == 400


def test_callback_signed_exact_bytes_pinned_https_no_redirect(receiver, monkeypatch):
    from unittest.mock import MagicMock
    pool = MagicMock()
    request = pool.return_value.__enter__.return_value.request
    request.return_value.status = 302
    monkeypatch.setattr(calls.urllib3,'HTTPSConnectionPool',pool)
    event = {'request_id':'test','event':'call_received'}
    assert not calls.send_webhook(URL,'test',event)
    assert pool.call_args.args == ('1.1.1.1',)
    assert pool.call_args.kwargs['server_hostname'] == pool.call_args.kwargs['assert_hostname'] == 'receiver.example'
    params = request.call_args.kwargs
    assert request.call_args.args == ('POST','/calls?id=sample') and not params['redirect']
    assert json.loads(params['body']) == event
    assert params['headers']['X-GateBot-Signature'] == 'sha256='+hmac.new(b'test',params['body'],hashlib.sha256).hexdigest()


def test_code_templates_all_routes_and_default(api, monkeypatch):
    import service_api
    from message_templates import verification_code
    _, header = api.issue(['system_sms','branch_sms','branch_chatpush','branch_yclients'])
    send = Mock(return_value={'status':'accepted'})
    monkeypatch.setattr(api.identity, '_send', send)
    monkeypatch.setattr(service_api,'qr_settings',lambda *args:{'available':True})
    monkeypatch.setattr(service_api, 'claim_phone', lambda *args:0)
    def submit(path, template):
        return api.client.post('/api/v1/'+path, headers=header, json={'phone':PHONE,'template':template})
    for invalid in ['no code','{code!s}', '{code}{branch_name.foo}', '{other}{code}', 7]:
        assert submit('codes/sms',invalid).status_code == 400
    send.assert_not_called()
    for channel in ('sms','chatpush','yclients'):
        response = submit('branches/12/codes/'+channel,'WIFI {branch_name}: {code}')
        assert response.status_code == 200 and send.call_args.args[2] == 'WIFI Branch 12: '+response.json
    response = submit('codes/sms','   ')
    assert send.call_args.args[2] == verification_code(response.json)
    response = submit('codes/sms','{branch_name}: {code}')
    assert send.call_args.args[2] == 'GateBot: '+response.json
