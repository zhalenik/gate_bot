import os
import pytest

from test_ui_browser import browser_ui, sign_in
from test_branch_hours_web import hours_web
from test_web_security import web


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_phone_from_native_picker_or_manual_entry(hours_web, browser_ui):
    page, origin, expect, errors = browser_ui
    sign_in(page, origin, 'tenant-a')
    page.set_viewport_size({'width':350, 'height':760})
    page.add_init_script("""Object.defineProperty(navigator,'contacts',{value:location.pathname === '/admin/temp-link'
      ? {getProperties:async()=>['tel'],select:async (props, options)=>{
      if (props.join() !== 'tel' || options.multiple !== false) throw Error();
      return [{tel:['8 (900) 000-00-01','9000000002']}];
    }} : undefined})""")
    page.goto(origin+'/admin/temp-link')
    phone = page.locator('#tempPhone')
    page.get_by_role('button', name='Выбрать из контактов').click()
    page.get_by_role('button', name='+79000000002').click()
    expect(phone).to_have_value('+79000000002')
    page.goto(origin+'/admin/add-user')
    expect(page.get_by_role('button', name='Выбрать из контактов')).to_have_count(0)
    expect(page.locator('.contact-entry, .contact-sheet')).to_have_count(0)
    page.locator('#phone').fill('8 000 000 01 23')
    page.locator('#phone').blur()
    expect(page.locator('#phone')).to_have_value('+70000000123')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors and not hours_web.calls
