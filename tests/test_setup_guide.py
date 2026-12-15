"""Publication, authorization and browser playback with synthetic cabinets."""
import os

import pytest

from test_ui_browser import browser_ui, sign_in
from test_web_security import login, post, web

API = '/admin/api/setup-guide'
EDITOR = '/admin/setup-guide'


def test_guide_publication_and_scopes(web):
    client = web.app.test_client()
    assert client.get(API).status_code == 401
    token = login(client)
    assert client.get(EDITOR).status_code == 403
    original = client.get(API).json
    assert len(original['steps']) == 4 and original['revision'] == 0
    assert post(client, token, API, original).status_code == 403
    token = login(client, 'super')
    assert client.get(EDITOR).status_code == 200
    assert client.post(API, json=original).status_code == 403
    step = {**original['steps'][0], 'title':'<strong>Текст</strong>', 'endpoint':'/admin/users'}
    guide = {**original, 'steps':[step]*123}
    for bad in [{'endpoint':'https://example.test'}, {'endpoint':'/admin/logout'}, {'endpoint':'/admin/system-settings'},
                {'arrow':'bad'}, {'x':-1}, {'y':101}, {'x':True}, {'title':'  '}, {'text':'a'*2001}]:
        assert post(client, token, API, dict(guide, steps=[{**step, **bad}])).status_code == 400
    assert client.get(API).json == original
    assert post(client, token, API, guide).json == {'revision':1}
    assert '<strong>Текст</strong>' not in client.get(EDITOR).text
    assert post(client, token, API, original).status_code == 409
    login(client, 'tenant-b')
    assert client.get(API).json == dict(guide, revision=1)


def test_guide_omits_inapplicable_pages(web):
    web.branches.update_settings(12, {'yclients_enabled':False, 'sms_notifications_enabled':False})
    client = web.app.test_client()
    token = login(client, 'super')
    guide = client.get(API).json
    guide['steps'] = [dict(guide['steps'][0],endpoint=path) for path in
                      ['/admin/integrations', '/admin/settings#appearance', '/admin/users']]
    assert post(client, token, API, guide).status_code == 200
    login(client)
    assert [step['endpoint'] for step in client.get(API).json['steps']] == ['/admin/users']


def test_guide_destinations_are_cabinet_pages(web, tmp_path, monkeypatch):
    from storage.sql_documents import DocumentStore, migrate_legacy
    from setup_guide import PAGES
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    client = web.app.test_client()
    login(client)
    for path in PAGES:
        page = client.get(path.split('#')[0])
        assert page.status_code == 200 and 'branch-setup-guide.js' in page.text, path


@pytest.mark.skipif(os.getenv('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')
def test_editor_preview_and_branch_playback(web, browser_ui):
    page, origin, expect, errors = browser_ui
    with web.auth.store.transaction() as admins:
        admins['tenant-a'].update(person_id='new-admin', offer_setup_tour=True)
    sign_in(page, origin)
    page.goto(origin+EDITOR)
    page.locator('#guideAdd').click()
    page.locator('#guideTitle').fill('Посмотрите клиентов')
    page.locator('#guideText').fill('Текст <i>подсказки</i>')
    page.locator('#guidePage').select_option('/admin/users')
    page.locator('[data-arrow-choice=bottom-right]').click()
    stage = page.locator('#guideStage')
    preview = stage.locator('.branch-tour')
    expect(preview).to_have_attribute('data-arrow','bottom-right')
    stage.scroll_into_view_if_needed()
    box = stage.bounding_box()
    preview.hover()
    page.mouse.down()
    page.mouse.move(box['x'] + box['width'] * .25, box['y'] + box['height'] * .25, steps=4)
    page.mouse.up()
    assert int(page.locator('#guideX').input_value()) < 30
    assert int(page.locator('#guideY').input_value()) < 30
    for _ in range(4):
        page.locator('[data-move="-1"]').click()
    page.locator('#guideSave').click()
    expect(page.locator('#guideStatus')).to_have_text('Гид сохранён')
    page.reload()
    expect(page.locator('#guideTitle')).to_have_value('Посмотрите клиентов')
    page.set_viewport_size({'width':350, 'height':760})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.set_viewport_size({'width':1360, 'height':900})
    page.context.clear_cookies()
    sign_in(page, origin, 'tenant-a')
    dialog = page.locator('dialog.branch-tour')
    dialog.get_by_role('button', name='Начать').click()
    expect(dialog).to_contain_text('Текст <i>подсказки</i>')
    assert dialog.locator('i').count() == 0
    expect(dialog).to_have_attribute('data-arrow','bottom-right')
    placed = dialog.bounding_box()
    assert 0 < placed['x'] < 390 and 0 < placed['y'] < 310
    dialog.get_by_role('button',name='Далее').click()
    expect(dialog).to_contain_text('Разрешите звонки')
    expect(page.locator('[data-branch-tab=phones]')).to_have_attribute('aria-selected','true')
    dialog.get_by_role('button',name='Назад').click()
    expect(dialog).to_contain_text('Посмотрите клиентов')
    page.set_viewport_size({'width':350, 'height':760})
    assert dialog.evaluate("el => getComputedStyle(el, '::before').display") == 'none'
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    dialog.get_by_role('button',name='Закрыть').click()
    page.reload()
    expect(dialog).to_have_count(0)
    assert not errors
