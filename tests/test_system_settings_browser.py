"""Synthetic Chromium flow through restart-only system settings and shared SMTP."""
import os
from pathlib import Path
import pytest

from test_ui_browser import browser_ui,sign_in
from test_web_security import web
from test_system_settings_web import system_web
from storage import config


pytestmark=pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')


@pytest.mark.parametrize('bad_url', ['incomplete', 'http://example.invalid'])
def test_invalid_saved_value_is_reported_at_its_control(system_web, browser_ui, bad_url):
    _, store = system_web
    page, origin, expect, errors = browser_ui
    sign_in(page, origin)
    page.goto(origin+'/admin/system-settings')
    search = page.locator('#systemSettingsSearch')
    search.fill('TELEGRAM_API_BASE_URL')
    field = page.locator('#setting-TELEGRAM_API_BASE_URL')
    field.fill(bad_url)
    # Save while the field is outside the current search results.
    search.fill('REQUESTS_CA_BUNDLE')
    page.locator('#systemSettingsSave').click()
    expect(field).to_be_focused()
    expect(field).to_have_attribute('aria-invalid','true')
    problem = page.locator('[data-key="TELEGRAM_API_BASE_URL"] .field-feedback')
    expect(problem).to_be_visible()
    assert problem.get_attribute('id') in field.get_attribute('aria-describedby').split()
    field.fill('')
    expect(problem).to_have_count(0)
    assert store.read()['revision'] == '0' and not errors


def test_restart_feedback_waits_for_a_new_runtime(system_web, browser_ui, monkeypatch):
    from uuid import uuid4
    import runtime_control
    page, origin, expect, errors = browser_ui
    sign_in(page, origin)
    page.goto(origin+'/admin/system-settings')
    monkeypatch.setattr(runtime_control,'_restart',lambda:None)
    page.once('dialog',lambda dialog:dialog.accept())
    page.locator('#systemSettingsRestart').click()
    notice = page.locator('#systemSettingsNotice')
    expect(notice).to_contain_text('Ожидаем запуска')
    expect(page.locator('#systemSettingsRestart')).to_be_disabled()
    monkeypatch.setattr(runtime_control,'INSTANCE_ID',uuid4().hex)
    expect(notice).to_contain_text('GateBot перезапущен',timeout=12000)
    expect(page.locator('#systemSettingsRestart')).to_be_enabled()
    assert not errors


def test_production_sms_visibility_and_polling_secret_rotation(system_web,browser_ui,monkeypatch):
    web,store=system_web
    page,origin,expect,errors=browser_ui
    for env in (config.SYSTEM_BASE_ENVIRONMENT,config.SYSTEM_ACTIVE_ENVIRONMENT):
        monkeypatch.setitem(env,'GATEBOT_ENV','production')
    sign_in(page,origin)
    page.goto(origin+'/admin/system-settings')
    search=page.locator('#systemSettingsSearch')
    search.fill('GATEBOT_ENV')
    env=page.locator('#setting-GATEBOT_ENV')
    expect(env).to_have_value('production')
    expect(page.locator('#setting-DEV_REGISTRATION_SMS_PHONE')).to_have_count(0)
    env.select_option('development')
    search.fill('DEV_REGISTRATION_SMS_PHONE')
    expect(page.locator('#setting-DEV_REGISTRATION_SMS_PHONE')).to_be_visible()
    search.fill('GATEBOT_ENV')
    env.select_option('production')
    search.fill('DEV_REGISTRATION_SMS_PHONE')
    expect(page.locator('#setting-DEV_REGISTRATION_SMS_PHONE')).to_be_hidden()
    search.fill('TELEGRAM_WEBHOOK_SECRET')
    page.once('dialog',lambda dialog:dialog.accept())
    page.get_by_role('button',name='Сгенерировать секрет').click()
    expect(page.locator('#systemSettingsNotice')).to_contain_text('для следующего запуска')
    assert store.read()['values']['TELEGRAM_WEBHOOK_SECRET'] not in page.content()
    assert not errors and not web.calls


def test_system_settings_edit_restart_status_secret_retention_and_mobile(system_web,browser_ui):
    web,store=system_web;page,origin,expect,errors=browser_ui
    sign_in(page,origin)
    assert page.goto(origin+'/admin/system-settings').status==200
    expect(page.locator('[data-shared-header]')).to_have_count(1)
    expect(page.locator('#systemSettingsSave')).to_be_enabled()
    form=page.locator('.system-settings-editor')
    assert page.locator('#systemSettingsGroups > details > summary').all_text_contents() == ['Уведомления','Аппаратные средства','Чат-боты','CRM','Разработка']
    assert set(page.locator('[data-group=bots] [data-block] > summary').all_text_contents()) == {'Telegram Bot','MAX Bot'}
    assert page.locator('#systemSettingsGroups summary, #systemSettingsGroups summary strong').evaluate_all("""items => {
        const first = getComputedStyle(items[0]);
        return items.every(item => {
            const style = getComputedStyle(item);
            return style.fontSize === first.fontSize && style.fontWeight === '700';
        });
    }""")
    assert page.locator('[data-group=yclients] [data-block=block-schedule]').count()==1
    hardware=page.locator('[data-block=block-hardware]')
    expect(hardware.locator('summary')).to_have_text('Настройки аппаратных вызовов и СМС')
    assert hardware.locator('[name=SIM800_PORT],[name=SIM800_BAUDRATE],[name=SIM800_COMMAND_TIMEOUT]').count()==0
    assert hardware.locator('[name=SIM800_CALL_DURATION]').count()==1
    assert page.locator('.settings-workspace').evaluate("""main => {
        const color = getComputedStyle(main).color;
        return ['h1','.page-description','.form-hint','summary','label','small','input','#systemSettingsSave']
          .every(selector => getComputedStyle(main.querySelector(selector)).color === color);
    }""")
    assert abs(form.bounding_box()['width']-page.locator('.settings-workspace .admin-content').evaluate("e=>e.clientWidth-parseFloat(getComputedStyle(e).paddingLeft)-parseFloat(getComputedStyle(e).paddingRight)")) < 2
    page.locator('#systemSettingsGroups').evaluate("groups=>groups.querySelectorAll('[data-group],[data-block]').forEach(el=>el.open=true)")
    page.locator('#setting-PORT').scroll_into_view_if_needed()
    expect(page.locator('#systemSettingsSave')).to_be_in_viewport()
    page.get_by_label('Порт веб-сервера',exact=True).fill('6799')
    page.locator('#systemSettingsSearch').fill('BOT_TOKEN')
    page.get_by_label('Токен Telegram Bot',exact=True).fill('browser-synthetic-token')
    with page.expect_response(lambda response:response.url.endswith('/admin/api/system-settings') and response.request.method=='POST') as saved:
        page.locator('#systemSettingsSave').click()
    assert saved.value.status==200 and 'browser-synthetic-token' not in saved.value.text()
    expect(page.locator('#systemSettingsNotice')).to_contain_text('после перезапуска')
    expect(page.get_by_label('Токен Telegram Bot',exact=True)).to_have_value('')
    assert store.read()['values']['BOT_TOKEN']=='browser-synthetic-token'
    page.locator('#systemSettingsSearch').fill('PORT')
    expect(page.get_by_label('Порт веб-сервера',exact=True)).to_have_value('6799')
    expect(page.locator('[data-key=PORT]')).to_contain_text('Сейчас: 5000')
    page.locator('#systemSettingsSearch').fill('')
    page.locator('#systemSmtp > summary').click()
    expect(page.locator('#smtpForm')).to_be_visible()
    expect(page.locator('#smtpForm button[type=submit]')).to_be_enabled()
    page.locator('#composePreview').locator('..').locator('summary').click()
    page.get_by_role('button',name='Сформировать YAML').click()
    expect(page.locator('#composeText')).to_be_visible()
    assert 'services:' in page.locator('#composeText').input_value()
    screenshots=Path.cwd()/'private'/'browser-checks';screenshots.mkdir(parents=True,exist_ok=True)
    page.screenshot(path=str(screenshots/'system-settings-desktop.png'))
    page.set_viewport_size({'width':390,'height':844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(screenshots/'system-settings-mobile.png'))
    sign_in(page,origin,'tenant-a')
    expect(page.locator('a[href="/admin/system-settings"]')).to_have_count(0)
    assert page.goto(origin+'/admin/system-settings').status==403
    assert web.calls==[] and not errors


def test_session_rotation_preserves_unsaved_smtp_form(system_web,browser_ui):
    web,store=system_web
    page,origin,expect,errors=browser_ui
    sign_in(page,origin)
    page.goto(origin+'/admin/system-settings')
    smtp=page.locator('#smtpForm')
    page.locator('#systemSmtp > summary').click()
    expect(smtp.get_by_role('button',name='Сохранить')).to_be_enabled()
    sender=smtp.locator('input[name=from_name]')
    previous=sender.input_value()
    sender.fill('Тестовый отправитель')
    page.locator('#systemSettingsSearch').fill('SECRET_KEY')
    page.locator('[data-rotate=session]').click()
    expect(page.locator('#systemSettingsNotice')).to_contain_text('SMTP')
    expect(sender).to_have_value('Тестовый отправитель')
    assert store.read()['revision']=='0'
    page.locator('#systemSettingsRestart').click()
    expect(page.locator('#systemSettingsNotice')).to_contain_text('несохранённые изменения')
    page.locator('#systemSettingsSearch').fill('')
    sender.fill(previous)
    page.locator('#systemSettingsSearch').fill('SECRET_KEY')
    page.once('dialog',lambda dialog:dialog.accept())
    with page.expect_response(lambda r:r.url.endswith('/rotate/session')) as response:
        page.locator('[data-rotate=session]').click()
    assert response.value.ok and store.read()['revision']!='0'
    assert not web.calls and not errors


def test_official_com_url_and_legacy_invalid_fields_can_be_opened_and_fixed(system_web,browser_ui,monkeypatch):
    web,store=system_web;page,origin,expect,errors=browser_ui
    for environment in (config.SYSTEM_BASE_ENVIRONMENT,config.SYSTEM_ACTIVE_ENVIRONMENT):
        monkeypatch.setitem(environment,'YC_BASE_URL','https://api.yclients.com/api/v1')
        monkeypatch.setitem(environment,'GATEBOT_TIMEZONE','Legacy/Unknown')
        monkeypatch.setitem(environment,'PORT','legacy-not-a-number')
    sign_in(page,origin)
    assert page.goto(origin+'/admin/system-settings').status==200
    expect(page.locator('#systemSettingsSave')).to_be_enabled()
    expect(page.locator('#setting-YC_BASE_URL')).to_have_value('https://api.yclients.com/api/v1')
    expect(page.locator('#systemSettingsState')).to_contain_text('Проверьте параметры: 2')
    expect(page.locator('#setting-PORT')).to_have_value('legacy-not-a-number')
    expect(page.locator('#setting-PORT')).to_have_attribute('aria-invalid','true')
    page.locator('#setting-PORT').fill('6798')
    page.locator('#setting-GATEBOT_TIMEZONE').fill('Europe/Moscow')
    with page.expect_response(lambda response:response.url.endswith('/admin/api/system-settings') and response.request.method=='POST') as saved:
        page.locator('#systemSettingsSave').click()
    assert saved.value.status==200
    expect(page.locator('#systemSettingsNotice')).to_contain_text('после перезапуска')
    assert store.read()['values']['PORT']=='6798'
    page.reload()
    expect(page.locator('#setting-PORT')).to_have_value('6798')
    expect(page.locator('[data-key=PORT]')).to_contain_text('текущего запуска')
    assert config.SYSTEM_ACTIVE_ENVIRONMENT['PORT']=='legacy-not-a-number'
    assert web.calls==[] and not errors
