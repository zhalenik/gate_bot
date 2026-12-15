import os
import pytest

from test_ui_browser import browser_ui, sign_in
from test_branch_hours_web import hours_web
from test_web_security import web


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_phone_from_contacts_or_local_vcard(hours_web, browser_ui):
    page, origin, expect, errors = browser_ui
    sign_in(page, origin, 'tenant-a')
    page.set_viewport_size({'width':350, 'height':760})
    page.goto(origin+'/admin/temp-link')
    phone = page.locator('#tempPhone')
    page.evaluate("""Object.defineProperty(navigator,'contacts',{value:{select:async (props, options)=>{
      if (props.join() !== 'tel' || options.multiple !== false) throw Error();
      return [{tel:['8 (900) 000-00-01','9000000002']}];
    }}})""")
    page.get_by_role('button', name='Выбрать из контактов').click()
    page.get_by_role('button', name='+79000000002').click()
    expect(phone).to_have_value('+79000000002')
    page.goto(origin+'/admin/add-user')
    page.evaluate("Object.defineProperty(navigator,'contacts',{value:null})")
    page.get_by_role('button', name='Выбрать из контактов').click()
    page.get_by_label('Карточка контакта').set_input_files({
        'name':'sample.vcf', 'mimeType':'text/vcard',
        'buffer':b'BEGIN:VCARD\r\nVERSION:4.0\r\nTEL;TYPE=cell:tel:+70000000123\r\nEND:VCARD\r\n'})
    expect(page.locator('#phone')).to_have_value('+70000000123')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert not errors and not hours_web.calls
