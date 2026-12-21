"""The API journal belongs to the service owner, never to an integration or branch."""
import os
import time

import pytest

import api_events
from test_branch_api import LOCAL, LOOKUP, issue
from test_service_api import api
from test_ui_browser import browser_ui, sign_in
from test_web_security import login, post, web


PAGE = '/admin/api-events'
EVENTS = '/admin/api/api-events'
REVIEWS = '/api/v1/reviews'


def test_journal_scope_metadata_and_filtered_clear_snapshot(api):
    support = api.web.app.test_client()
    csrf = login(support, 'super')
    branch_csrf = login(api.client)
    key, header = issue(api, branch_csrf)
    client = api.client
    assert client.post(LOOKUP, json={'phone': LOCAL}, headers=header).json['found']
    assert client.get(REVIEWS, headers=header).status_code == 403
    assert client.get(REVIEWS).status_code == 401
    assert client.get(PAGE).status_code == 403
    assert client.get('/office/api-events').status_code == 403
    assert client.get(EVENTS).status_code == 403
    assert api.web.app.test_client().get(EVENTS).status_code == 401
    assert 'События API' in support.get(PAGE).text
    assert 'id="journalFilters"' in support.get('/office/api-events').text
    records = support.get(EVENTS)
    values = records.json
    assert values['total'] == 3
    assert [r['status'] for r in values['items']] == [401, 403, 200]
    assert values['items'][2]['result'] == 'found'
    assert values['items'][2]['branch_id'] == '12'
    assert all(value not in records.text for value in (header['Authorization'].split()[1], LOCAL, 'Client A'))
    assert support.get(EVENTS + '?branch=12&token=' + str(key)).json['total'] == 2
    assert support.get(EVENTS + '?request_id=' + values['items'][2]['request_id']).json['total'] == 1
    assert support.get(EVENTS + '?start=300&end=200').status_code == 400
    assert support.get(EVENTS + '?operation=unknown').status_code == 400
    assert support.get(EVENTS + '?unrecognized=0').status_code == 400
    failed = support.get(EVENTS + '?operation=reviews&outcome=error').json
    assert failed['total'] == 2
    selection = {'selection': failed['selection']}
    path = EVENTS + '/clear'
    assert post(client, branch_csrf, path, selection).status_code == 403
    assert support.post(path, json=selection).status_code == 403
    assert post(support, csrf, path, {'selection':'stale'}).status_code == 400
    assert client.get(REVIEWS).status_code == 401
    assert post(support, csrf, path, selection).json == {'cleared': 2}
    remaining = support.get(EVENTS).json
    assert [r['status'] for r in remaining['items']] == [401, 200]
    with api.identity.product.connect() as db:
        assert db.execute('SELECT requests FROM service_api_tokens WHERE id=?', (key,)).fetchone()[0] == 2
        assert not db.execute('SELECT 1 FROM notification_inbox').fetchone()


def test_journal_retention_paging_and_native_events(api, monkeypatch):
    client = api.client
    monkeypatch.setattr(api_events, 'PAGE', 2)
    monkeypatch.setattr(api_events, 'LIMIT', 4)
    assert client.get('/api/native/v1/auth/documents').status_code == 200
    assert client.post('/api/native/v1/gates/open', json={}).status_code == 401
    assert client.get(EVENTS).json['items'][0]['operation'] == 'open_beacon'
    for _ in range(3):
        assert client.get(REVIEWS).status_code == 401
    page = client.get(EVENTS).json
    assert page['total'] == 4 and len(page['items']) == 2
    more = client.get(EVENTS + '?before=' + str(page['before'])).json
    assert more['before'] is None and len(more['items']) == 2
    assert more['items'][-1]['operation'] == 'open_beacon'
    with api.identity.product.connect() as db:
        db.execute('UPDATE api_events SET created=? WHERE id=?', (time.time()-31*86400, page['items'][0]['id']))
    assert client.get(EVENTS).json['total'] == 3
    assert post(client, api.csrf, EVENTS+'/clear', {'selection':page['selection']}).json == {'cleared': 3}
    assert client.get(EVENTS).json['total'] == 0


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in browser acceptance')
def test_api_journal_in_browser(api, browser_ui):
    page, origin, expect, errors = browser_ui
    _, header = api.issue(['reviews'])
    api.client.get(REVIEWS, headers=header)
    api.client.get(REVIEWS)
    sign_in(page, origin)
    page.goto(origin+PAGE)
    rows = page.locator('#journalItems article')
    expect(rows).to_have_count(2)
    page.locator('#journalFilters [name=outcome]').select_option('error')
    page.locator('#journalFilters button[type=submit]').click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text('HTTP 401')
    page.set_viewport_size({'width':350, 'height':740})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#journalClear').click()
    expect(page.locator('#journalConfirmation')).to_be_visible()
    page.locator('#journalConfirm').click()
    expect(page.locator('#journalCount')).to_have_text('По фильтру событий нет')
    page.locator('#journalFilters button[type=reset]').click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text('HTTP 200')
    assert not errors and not api.web.calls
