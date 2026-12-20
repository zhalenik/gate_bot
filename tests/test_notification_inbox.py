"""Personal inbox, explicit changes of client channels and filtered bulk actions."""
import json
from urllib.parse import urlencode

import pytest

from client_notification_admin import ClientNotificationAdmin
from identity_service import IdentityService
from test_client_notification_web import preferences_web
from test_pwa_push import subscription
from test_web_security import web, login, post


INBOX = '/admin/api/notification-inbox'
EVENT = 'client_preferences_changed'


@pytest.fixture
def accounts(preferences_web):
    site, identity = preferences_web
    for actor, phone in [('tenant-a', '+15550120611'), ('tenant-b', '+15550120612'), ('super', '+15550120613')]:
        identity.attach_console_account(actor, phone)
    return site, site.module.product_services()


def inbox_for(site, user='tenant-a'):
    browser = site.app.test_client()
    csrf = login(browser, user)
    return browser, csrf


def test_client_toggles_pending_activation_unsubscribe_and_scope(accounts):
    site, services = accounts
    identity = services.identity
    token = site.token_a
    browser, csrf = inbox_for(site)
    other, _ = inbox_for(site, 'tenant-b')
    owner, _ = inbox_for(site, 'super')
    client = site.app.test_client()
    path = '/preferences/' + token
    proof = client.get(path + '/status').json['csrf_token']

    def save(**channels):
        result = post(client, proof, path, {'enabled': True, 'channels': channels})
        assert result.status_code == 200

    def feed(session=browser):
        return [r['text'] for r in session.get(INBOX+'?event='+EVENT).json['items']]

    save(telegram=True)
    save(telegram=True)
    assert len(feed()) == 1 and 'Ожидают подключения — Telegram Bot' in feed()[0]
    from access_service import AccessService
    access = AccessService(site.links, site.branches, identity=identity)
    assert access.bind_token('telegram', '81342', token)['status'] == 'success'
    assert access.bind_token('telegram', '81342', token)['status'] == 'success'
    assert len(feed()) == 2 and 'Включены — Telegram Bot' in feed()[0]
    assert 'Client A' in feed()[0] and token not in feed()[0]
    assert site.links.get_link(token)['phone'] not in feed()[0]

    save(telegram=False)
    save(telegram=True)
    save(telegram=False)
    assert len(feed()) == 5 and 'Отключены — Telegram Bot' in feed()[0]
    save(telegram=True)
    assert post(client, proof, path, {'enabled': False, 'channels': {'telegram': True}}).status_code == 200
    assert 'отключил все уведомления' in feed()[0] and 'Отключены — Telegram Bot' in feed()[0]
    assert len(feed(owner)) == len(feed()) == 7 and feed(other) == []
    ClientNotificationAdmin(identity).save('tenant-a', token, {'enabled': True, 'channels': {'telegram': True}})
    assert len(feed()) == 7  # The administrator's edit is not attributed to the client.
    assert post(client, proof, '/unsubscribe?token='+token, {}).status_code == 200
    assert len(feed()) == 8 and 'Отключены — Telegram Bot' in feed()[0]
    assert site.links.verify_token(token)
    assert not site.calls


def test_email_and_push_activation_and_only_last_device_disconnect(accounts):
    site, services = accounts
    browser, _ = inbox_for(site)
    identity = services.identity
    sent = []
    identity.sender = lambda *args: sent.append(args) or {'status': 'sent'}
    token = site.token_a
    identity.save_prefs_for_token(token, {'enabled': True, 'email': 'sample@example.invalid', 'channels': {'email': True}})
    identity.verify_email_request(token)
    identity.verify_email(sent[-1][2].rsplit('/', 1)[-1])
    first, second = subscription('first'), subscription('second')
    services.pwa.subscribe(token, first, consent=True)
    services.pwa.subscribe(token, second, consent=True)
    services.pwa.unsubscribe(token, first['endpoint'])
    services.pwa.unsubscribe(token, second['endpoint'])
    entries = browser.get(INBOX+'?event='+EVENT).json['items']
    assert len(entries) == 4
    for row, expected in zip(reversed(entries), ['Ожидают подключения — Email', 'Включены — Email',
                                                   'Включены — Push', 'Отключены — Push']):
        assert expected in row['text']
        assert 'example.invalid' not in row['text'] and 'https://' not in row['text']


def test_inbox_filter_runs_before_limit_and_selection_is_bound_to_account_and_page(accounts):
    site, services = accounts
    browser, csrf = inbox_for(site)
    other, other_csrf = inbox_for(site, 'tenant-b')
    person = services.identity.web_admin('tenant-a')['person_id']
    stranger = services.identity.web_admin('tenant-b')['person_id']
    payload = services.notifications._encrypt({'text': 'Synthetic'})
    with services.store.connect() as db:
        rows = [(f'older-{i}', person, '12', EVENT, payload, 10, None) for i in range(107)]
        rows += [(f'recent-{i}', person, '12', 'gate_requested', payload, 20, None) for i in range(105)]
        rows += [('past-branch', person, '123', EVENT, payload, 30, None),
                 ('foreign', stranger, '123', EVENT, payload, 30, None),
                 ('global', person, None, 'sms_received', payload, 30, None)]
        db.executemany('INSERT INTO notification_inbox VALUES(?,?,?,?,?,?,?)', rows)
    first = browser.get(INBOX+'?event='+EVENT+'&unread=1').json
    assert first['unread'] == 212 and first['total'] == first['unread_filtered'] == 107
    assert len(first['items']) == 100
    assert 'sms_received' not in {t['event'] for t in first['types']}
    tail = browser.get(INBOX+'?'+urlencode({'event': EVENT, 'unread': 1, 'cursor': first['next_cursor']})).json
    all_items = first['items'] + tail['items']
    assert len({i['id'] for i in all_items}) == len(all_items) == 107 and not tail['next_cursor']
    assert browser.get(INBOX+'?event=sms_received').status_code == 400
    assert browser.get(INBOX+'?cursor='+first['next_cursor']).status_code == 400
    bulk = INBOX+'/bulk'
    selection = {'action': 'delete', 'events': [EVENT], 'unread': True, 'snapshot': first['snapshot']}
    assert browser.post(bulk, json=selection).status_code == 403
    assert post(other, other_csrf, bulk, selection).status_code == 400
    for change in ({'events': []}, {'unread': False}, {'snapshot': 'invalid'}, {'action': 'bogus'}):
        assert post(browser, csrf, bulk, {**selection, **change}).status_code == 400
    for invalid in ([], 1, [None], ['a']*501):
        assert post(browser, csrf, bulk, {'ids': invalid, 'action': 'delete'}).status_code == 400
    for inaccessible in ('past-branch', 'foreign', 'global'):
        assert post(browser, csrf, bulk, {'ids': ['older-1', inaccessible], 'action': 'delete'}).status_code == 404
    assert post(browser, csrf, bulk, {'ids': ['older-1', 'older-1'], 'action': 'read'}).json['changed'] == 1
    services.notifications.event(EVENT, '12', {'event_id': 'later', 'message': 'Новое'})
    assert post(browser, csrf, bulk, selection).json['changed'] == 106
    assert post(browser, csrf, bulk, selection).json['changed'] == 0
    rest = browser.get(INBOX+'?event='+EVENT).json
    assert rest['total'] == 2 and 'Новое' in rest['items'][0]['text']
    assert rest['unread_filtered'] == 1 and rest['unread'] == 106
    assert post(browser, csrf, bulk, {'action':'delete', 'ids':['older-1']}).json['changed'] == 1
    assert other.get(INBOX).json['total'] == 1


def test_upgrade_enables_new_inbox_type_once_without_external_delivery(accounts):
    site, services = accounts
    person = services.identity.web_admin('tenant-a')['person_id']
    old = {'events': {'gate_requested': {'max': True}}, 'active_events': ['gate_requested']}
    with services.store.connect() as db:
        db.execute("DELETE FROM identity_migrations WHERE name='client_preference_events_v1'")
        db.execute("UPDATE notification_preferences SET payload=? WHERE person_id=? AND audience='admin'",
                   (json.dumps(old), person))
    identity = IdentityService(services.store)
    settings = identity.admin_preferences('tenant-a')
    assert set(settings['active_events']) == {'gate_requested', EVENT}
    assert settings['events']['gate_requested']['max'] and not any(settings['events'][EVENT].values())
    identity.save_admin_event('tenant-a', EVENT, False, {})
    assert EVENT not in IdentityService(services.store).admin_preferences('tenant-a')['active_events']
