"""Cross-branch registration, consent and a returning visit in an isolated Chromium."""
import os
import re

import pytest

import legal_documents as legal
import person_crm_discovery as discovery
from storage import config
from test_branch_hours_web import hours_web
from test_ui_browser import browser_ui, sign_in
from test_web_security import web


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_salon_discovery_updates_an_open_dashboard_and_excludes_other_people(hours_web, browser_ui, monkeypatch):
    identity = hours_web.module.product_services().identity
    phone, other = '+15550100956', '+15550100957'
    monkeypatch.setattr(config, 'YCLIENTS_ENABLED', True)
    with identity.product.connect() as db:
        versions = {d['kind']:d['version'] for d in legal.current(db,legal.PERSON_DOCS)}
        identity.people.register_contact('telegram','821',phone,versions)
        db.execute('DELETE FROM person_crm_discovery WHERE phone=?',(phone,))
        db.executemany('INSERT INTO person_crm_discovery(phone,branch,due) VALUES(?,?,0)',[(phone,'12'),(other,'123')])
    assert hours_web.app.test_client().get('/person/discovery').status_code == 401
    page, origin, expect, _ = browser_ui
    ticket = identity.person_bots.handoff('telegram','821').split('#')[1]
    page.goto(origin+'/person/bot/enter#'+ticket)
    page.get_by_role('button',name='Продолжить').click()
    expect(page.get_by_text('Ищем ваши салоны…')).to_be_visible()
    with identity.product.connect() as db:
        discovery.apply_matches(db,phone,'12',{'id':215,'name':'Synthetic visitor'},None)
        db.execute('DELETE FROM person_crm_discovery WHERE phone=?',(phone,))
    expect(page.get_by_role('heading',name='Synthetic visitor')).to_be_visible(timeout=10000)
    expect(page.get_by_role('link',name=re.compile('Branch 12 '))).to_have_count(1)
    expect(page.locator('#person-dashboard')).to_have_attribute('data-delay','0')
    assert page.request.get(origin+'/person/discovery?phone='+other).json()['state'] == 'done'
    with identity.product.connect() as db:
        db.execute('INSERT INTO person_crm_discovery VALUES(?,?,?,1)',(phone,'123',identity.clock()+600))
    retry = page.request.get(origin+'/person/discovery').json()
    assert retry['state'] == 'deferred' and retry['delay'] >= 600
    assert set(retry) == {'state','version','delay'}


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1', reason='Opt-in Chromium')
def test_directory_opens_the_selected_branch_card(hours_web,browser_ui):
    site=hours_web
    people=site.module.product_services().identity.people
    client=site.links.get_link(site.token_a)
    owner=people.profile(client['phone'])
    page,origin,expect,_=browser_ui
    sign_in(page,origin)
    page.goto(origin+'/admin/people/'+owner['id'])
    page.locator('a[href="/admin/users#client='+site.token_a+'"]').click()
    expect(page.get_by_text('Редактировать пользователя',exact=True)).to_be_visible()
    expect(page.locator('.modal input[type=tel]')).to_have_value(client['phone'])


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
    assert all(not choice.is_checked() for choice in page.get_by_role('checkbox').all())
    for choice in page.locator('[data-document-kind]').all(): choice.check()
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
    page.get_by_role('link', name='‹ Личный кабинет').click()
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
                          "AND phone=? AND accepted IS NOT NULL", (phone,)).fetchone()[0] == 2
