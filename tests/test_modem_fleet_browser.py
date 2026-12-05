"""Optional offline browser roundtrip of modem cards and journal filtering."""
import os

import pytest

from telephony_store import TelephonyStore
from test_system_settings_web import system_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web


@pytest.mark.skipif(os.getenv('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')
def test_branch_button_order_and_setup_guide(web, browser_ui):
    page, origin, expect, _ = browser_ui
    sign_in(page, origin, 'tenant-a')
    page.goto(origin+'/admin/settings#tour')
    tour = page.get_by_role('dialog', name='Разрешите звонки от GateBot')
    expect(tour).to_be_visible()
    tour.get_by_role('button', name='Далее').click()
    page.get_by_role('button', name='Закрыть', exact=True).click()
    page.locator('#addSettingsButton').click()
    rows = page.locator('#settingsButtons tr')
    new = rows.nth(1)
    expect(new.locator('[data-field=label]')).to_have_value('Ворота')
    new.locator('[data-field=type]').select_option('admin')
    expect(rows.last.locator('[data-field=label]')).to_have_value('Администратор')
    rows.last.locator('[data-field=type]').select_option('gate')
    new.locator('[data-field=label]').fill('Второй въезд')
    new.locator('[data-field=phone]').fill('+15550104040')
    existing_id = rows.first.get_attribute('data-stable-id')
    action = new.get_by_role('button', name='Переместить выше')
    expect(rows.first.get_by_role('button', name='Переместить выше')).to_be_disabled()
    expect(rows.last.get_by_role('button', name='Переместить выше')).to_be_disabled()
    expect(page.get_by_text('Индекс ·', exact=False)).to_have_count(0)
    for width in (1140, 390):
        page.set_viewport_size({'width':width,'height':840})
        arrow, select = action.bounding_box(), new.locator('[data-field=type]').bounding_box()
        assert abs(arrow['y'] - select['y']) < 2
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    action.click()
    expect(rows.first.locator('[data-field=label]')).to_have_value('Второй въезд')
    rows.first.get_by_role('button', name='Переместить ниже').press('Enter')
    expect(new.locator('[data-field=label]')).to_have_value('Второй въезд')
    new.get_by_role('button', name='Переместить выше').click()
    expect(rows.last.locator('[data-field=type]')).to_have_value('admin')
    page.locator('#saveSettingsButton').click()
    expect(page.get_by_text('Настройки филиала сохранены', exact=True)).to_be_visible()
    page.reload()
    expect(rows.first.locator('[data-field=label]')).to_have_value('Второй въезд')
    assert rows.nth(1).get_attribute('data-stable-id') == existing_id


@pytest.mark.skipif(os.getenv('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')
def test_saved_modems_and_filtered_calls(system_web, browser_ui):
    page,origin,expect,errors = browser_ui
    first = TelephonyStore()
    second = TelephonyStore(first.store.path,modem_id='b'*32,modem_name='Линия 2')
    first.add('call','incoming',phone='1234567',status='ended')
    second.add('call','incoming',phone='1234568',status='ended')
    sign_in(page,origin)
    page.goto(origin+'/admin/system-settings')
    page.locator('[data-group=hardware] > summary').click()
    page.locator('#modemSettings summary').click()
    cards = page.locator('#modemCards fieldset')
    expect(cards).to_have_count(1)
    cards.first.locator('[name=port]').fill('COM4')
    page.locator('#modemAdd').click()
    cards.last.locator('[name=name]').fill('Линия 2')
    cards.last.locator('[name=port]').fill('COM5')
    cards.last.locator('[name=call_enabled]').uncheck()
    page.locator('#modemSave').click()
    expect(page.locator('#modemSettingsNotice')).to_contain_text('Модемы сохранены')
    page.reload()
    page.locator('[data-group=hardware] > summary').click()
    page.locator('#modemSettings summary').click()
    expect(cards).to_have_count(2)
    expect(cards.last.locator('[name=call_enabled]')).not_to_be_checked()
    page.goto(origin+'/admin/telephony')
    page.locator('#modeCalls').click()
    expect(page.locator('#callList .call-row')).to_have_count(2)
    page.locator('#telephonyModem').select_option('b'*32)
    expect(page.locator('#callList .call-row')).to_have_count(1)
    expect(page.locator('#callList')).to_contain_text('Линия 2')
    assert not errors
