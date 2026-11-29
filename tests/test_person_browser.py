"""Cross-branch registration, consent and a returning visit in an isolated Chromium."""
import os
import re

import pytest

from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui
from test_web_security import web


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_sms_person_dashboard_and_returning_login(hours_web, browser_ui, monkeypatch):
    site = hours_web
    products = site.module.product_services()
    identity = products.identity
    phone = site.links.load_links()[site.token_a]['phone']
    sent = []
    stamp = [identity.clock()]
    monkeypatch.setattr(identity, 'clock', lambda: stamp[0])
    monkeypatch.setattr(identity, 'sender', lambda *args: sent.append(args) or {'status':'sent'})
    page, origin, expect, errors = browser_ui

    def enter_sms():
        page.get_by_role('link', name='Подтвердить номер по SMS').click()
        page.get_by_label('Номер телефона').fill(phone)
        page.get_by_role('button', name='Получить код').click()
        expect(page.get_by_label('Код из SMS')).to_be_visible()
        assert sent[-1][0:2] == ('sms', phone)
        page.get_by_label('Код из SMS').fill(re.search(r'\b\d{6}\b', sent[-1][2]).group())
        page.get_by_role('button', name='Продолжить').click()

    # A branch-specific pass never creates a sitewide authenticated session.
    page.goto(origin + '/opn/' + site.token_a)
    page.goto(origin + '/person')
    expect(page).to_have_url(origin + '/person/login')
    enter_sms()
    expect(page.get_by_role('checkbox')).not_to_be_checked()
    page.get_by_label('Даю согласие на обработку персональных данных').check()
    page.get_by_role('button', name='Создать личный кабинет').click()
    expect(page).to_have_url(origin + '/person')
    header = page.get_by_role('link', name=re.compile('Branch 12 '))
    expect(header).to_have_count(1)
    expect(page.get_by_role('link', name=re.compile('Branch 123'))).to_have_count(0)
    page.get_by_role('link', name='Настроить личный профиль').click()
    expect(page.get_by_label('Имя', exact=True)).to_have_value('Client')
    page.get_by_label('Имя', exact=True).fill('Given')
    page.get_by_role('button', name='Сохранить профиль').click()
    expect(page.get_by_label('Имя', exact=True)).to_have_value('Given')
    page.get_by_role('link', name='Мои пропуска').click()
    header.click()
    expect(page).to_have_url(origin + '/opn/' + site.token_a)
    page.goto(origin + '/person')
    page.get_by_role('button', name='Выйти').click()
    stamp[0] += 61
    enter_sms()
    expect(page).to_have_url(origin + '/person')
    assert len(sent) == 2 and not site.calls and not errors
    with identity.product.connect() as db:
        assert db.execute("SELECT count(*) FROM registration_consent WHERE flow='person_registration' "
                          "AND phone=? AND accepted IS NOT NULL", (phone,)).fetchone()[0] == 1
