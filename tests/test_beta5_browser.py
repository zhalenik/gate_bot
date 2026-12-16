import os

import pytest

from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web

pytestmark = pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1', reason='Opt-in Chromium')


def test_pass_links_survive_status_refresh_and_slash_inserts_tag(hours_web, browser_ui, healthy_bots):
    site = hours_web
    page, origin, expect, errors = browser_ui
    with page.expect_response(lambda response:'/api/access/status' in response.url and response.ok):
        page.goto(origin+'/opn/'+site.token_a)
    for selector, host in [('#telegramLink','t.me'),('#maxLink','max.ru')]:
        expect(page.locator(selector)).to_be_visible()
        assert page.locator(selector).get_attribute('href').startswith('https://'+host+'/')
        assert site.token_a in page.locator(selector).get_attribute('href')
    sign_in(page, origin, 'tenant-a')
    page.goto(origin+'/admin/client-notices')
    page.get_by_text('Пропуск стал доступен',exact=True).last.click()
    form = page.locator('form[data-pass-templates]').first
    email = form.locator('textarea[name=tpl_email]')
    email.fill('/')
    form.get_by_role('button',name='Ссылка на пропуск').click()
    expect(email).to_have_value('{link}')
    form.get_by_role('button',name='Сохранить шаблоны').click()
    assert site.branches.load_branches()['12']['notice_templates']['access_granted']['email']=='{link}'
    assert not errors


def test_notification_editor_mobile_and_field_error(hours_web, browser_ui):
    page, origin, expect, errors = browser_ui
    sign_in(page, origin)
    page.set_viewport_size({'width':350,'height':760})
    page.goto(origin+'/admin/client-notices?branch_id=12')
    branch = page.locator('.notice-branch')
    assert branch.evaluate("form => form.querySelector('button').getBoundingClientRect().top - form.querySelector('select').getBoundingClientRect().bottom") >= 12
    editor = page.locator('.notice-event').first
    editor.locator('summary').click()
    email = editor.locator('textarea[name=tpl_email]')
    email.fill('Истекает ')
    editor.get_by_role('button',name='Вставить тег · Email').click()
    editor.get_by_role('button',name='Истекает',exact=True).click()
    expect(email).to_have_value('Истекает {expires_at}')
    editor.get_by_role('button',name='Сохранить шаблоны').click()
    expect(editor.locator('[role=alert]')).to_contain_text('{link}')
    email.fill('{link} {expires_at}')
    editor.get_by_role('button',name='Сохранить шаблоны').click()
    expect(editor.locator('[role=status]')).to_be_visible()
    expect(email).to_have_value('{link} {expires_at}')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth') and not errors
