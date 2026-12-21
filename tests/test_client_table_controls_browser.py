"""Client-table roles and notification modal in Chromium, all sends mocked."""
from registration_samples import agreements
import os
import re
from types import SimpleNamespace

import pytest

from test_client_notification_web import preferences_web
from test_web_security import web,TEST_PASSWORD
from test_ui_browser import browser_ui,sign_in

pytestmark=pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1',reason='Opt-in browser acceptance')


@pytest.fixture
def table_state(preferences_web):
    web,identity=preferences_web;sent=[]
    identity.sender=lambda *args:sent.append(args) or {'status':'sent'}
    return SimpleNamespace(web=web,identity=identity,sent=sent)


def promote_client(state):
    identity,web=state.identity,state.web
    identity.attach_console_account('tenant-a','+15550100611')
    invited=identity.invite('super','12',client_token=web.token_a)
    token=invited['link'].rsplit('/',1)[-1];challenge=identity.request_otp(token,ip='127.0.0.1', documents=agreements(identity))
    code=re.search(r'\b[0-9]{6}\b',state.sent[-1][2]).group()
    identity.accept_invitation(token,challenge['challenge_id'],code,'Client A','client-admin@example.invalid',TEST_PASSWORD, documents=agreements(identity))
    state.sent.clear()


def test_notification_status_icons_modal_scope_connections_and_mobile(table_state,browser_ui,tmp_path):
    state=table_state;web,identity=state.web,state.identity;page,origin,expect,errors=browser_ui
    web.branches.update_settings(12,{'yclients_enabled':False})
    web.links.bind_identity('telegram','81001',token=web.token_a)
    identity.save_prefs_for_token(web.token_a,{'enabled':True,'channels':{'telegram':True}})
    sign_in(page,origin,'tenant-a');page.locator('#searchInput').fill('Client A')
    status=page.locator('#usersTableBody .client-notifications-status')
    expect(status).to_have_attribute('data-active-channels','telegram')
    expect(status.locator('svg')).to_have_attribute('stroke','currentColor')
    bots=page.locator('#usersTableBody [data-label="Боты"]')
    expect(bots.get_by_role('img',name='Telegram')).to_be_visible()
    expect(bots.locator('svg')).to_have_attribute('stroke','currentColor')
    expect(bots.get_by_role('img',name='MAX')).to_have_count(0)
    expect(page.locator('#usersTableBody [data-label="Уведомления"] input[type=checkbox]')).to_have_count(0)
    status.click();modal=page.get_by_role('dialog',name='Уведомления клиента',exact=True)
    expect(modal.get_by_role('switch')).to_have_count(4)
    expect(modal.get_by_role('switch',name='Push',exact=True)).to_be_disabled()
    expect(modal.get_by_role('switch',name='Мессенджеры (сообщение от администратора)',exact=True)).to_have_count(0)
    modal.get_by_role('switch',name='Telegram Bot',exact=True).uncheck();expect(status).to_have_attribute('data-active-channels','')
    modal.get_by_role('switch',name='MAX Bot',exact=True).click()
    modal.get_by_role('button',name='Получить ссылку для клиента',exact=True).click()
    expect(modal.get_by_label('Ссылка для подключения клиента',exact=True)).to_have_value(re.compile(r'https://max\.ru/.*\?start='))
    expect(modal).to_contain_text('в своём аккаунте')
    expect(modal.get_by_role('switch',name='MAX Bot',exact=True)).not_to_be_checked()
    assert page.url.endswith('/admin/users') and not identity.bot_admin('max','81002')
    web.links.bind_identity('max','81002',token=web.token_a)
    modal.get_by_role('button',name='Проверить подключения',exact=True).click()
    expect(modal.get_by_role('switch',name='MAX Bot',exact=True)).to_be_checked()
    expect(status).to_have_attribute('data-active-channels','max')
    expect(status.locator('[title="MAX Bot"] svg')).to_have_attribute('stroke','currentColor')
    expect(modal.locator('.preference-channel-icon svg[stroke="currentColor"]')).to_have_count(4)
    expect(modal.locator('.preference-channel-icon img')).to_have_count(0)
    modal.get_by_role('switch',name='Email',exact=True).click();modal.get_by_label('Email клиента',exact=True).fill('client@example.invalid')
    modal.get_by_role('button',name='Отправить подтверждение',exact=True).click()
    expect(modal).to_contain_text('Письмо принято к отправке')
    assert state.sent[-1][0:2]==('email','client@example.invalid')
    page.set_viewport_size({'width':390,'height':844})
    stop=modal.get_by_role('button',name='Отключить все уведомления')
    expect(stop).to_be_visible()
    first=modal.locator('.preference-channel').first
    assert abs(stop.bounding_box()['width']-first.bounding_box()['width'])<1
    assert stop.evaluate('e=>getComputedStyle(e).borderRadius')==first.evaluate('e=>getComputedStyle(e).borderRadius')
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    page.screenshot(path=str(tmp_path/'client-notification-modal.png'),full_page=True)
    assert web.calls==[] and not errors


def test_admin_badge_edit_revoke_and_last_admin_guard(table_state,browser_ui):
    state=table_state;web,identity=state.web,state.identity;page,origin,expect,errors=browser_ui
    promote_client(state)
    sign_in(page,origin);page.locator('#searchInput').fill('Client A')
    expect(page.locator('#usersTableBody .client-role-badge')).to_have_text('Администратор')
    page.locator('#usersTableBody .client-name-link').click()
    modal=page.get_by_role('dialog',name='Редактировать пользователя',exact=True)
    roles=modal.get_by_label('Роль',exact=True)
    expect(roles).to_have_value('admin')
    roles.select_option('employee')
    page.once('dialog',lambda dialog:dialog.accept())
    modal.get_by_role('button',name='Сохранить',exact=True).click()
    expect(page.locator('#usersTableBody .client-role-badge')).to_have_text('Сотрудник')
    assert web.token_a in web.links.load_links() and not identity.client_admin_state('super',web.token_a)['is_admin']
    page.locator('#searchInput').fill('+15550100611')
    expect(page.locator('#usersTableBody .client-role-badge')).to_contain_text('единственный')
    expect(page.locator('#usersTableBody [aria-label=Удалить]')).to_be_disabled()
    page.locator('#usersTableBody .client-name-link').click()
    expect(page.get_by_label('Роль',exact=True)).to_be_disabled()
    assert web.calls==[] and state.sent==[] and not errors


def test_deleting_admin_warns_and_revokes_role_together(table_state,browser_ui):
    state=table_state;web,identity=state.web,state.identity;page,origin,expect,errors=browser_ui
    promote_client(state);person_id=identity.client_admin_state('super',web.token_a)['person_id']
    sign_in(page,origin);page.locator('#searchInput').fill('Client A')
    page.locator('#usersTableBody [aria-label=Удалить]').click()
    modal=page.get_by_role('dialog',name='Удалить пользователя?',exact=True)
    expect(modal).to_contain_text('Это администратор филиала')
    expect(modal).to_contain_text('отзовёт его права администратора')
    modal.get_by_role('button',name='Удалить',exact=True).click()
    expect(page.locator('#usersTableBody tr')).to_have_count(0)
    assert web.token_a not in web.links.load_links()
    assert not any(row['person_id']==person_id and row['status']=='active' for row in identity.list_admins('super','12'))
    assert web.calls==[] and state.sent==[] and not errors


def test_selected_clients_and_role_filter(web,browser_ui):
    page,origin,expect,errors=browser_ui
    web.links.set_access_expires(web.token_a, 1)
    sign_in(page,origin)
    rows=page.locator('#usersTableBody tr')
    expect(rows).to_have_count(2)
    temp = rows.get_by_role('button',name='Временный',exact=True)
    expect(temp).to_be_visible()
    assert temp.evaluate('el => getComputedStyle(el).backgroundColor') == 'rgb(218, 239, 255)'
    choose = rows.first.locator('.client-pick input')
    assert choose.evaluate('el => getComputedStyle(el).appearance') == 'auto'
    assert rows.first.locator('.client-pick').bounding_box()['width'] < 50
    rows.first.locator('.client-role-badge').click()
    expect(page.locator('#filterRole')).to_have_value('client')
    page.get_by_label('Выбрать всех клиентов в выборке').check()
    toolbar = page.locator('#clientSelection')
    for width in (1100, 390):
        page.set_viewport_size({'width':width,'height':840})
        left, right = toolbar.locator('#clientBulkPass').bounding_box(), toolbar.locator('#clientBulkDelete').bounding_box()
        assert right['x'] >= left['x'] + left['width'] + 8 or right['y'] >= left['y'] + left['height'] + 8
    page.set_viewport_size({'width':1100,'height':840})
    rows.first.locator('.btn-pass').click()
    dialog=page.get_by_role('dialog',name='Управление пропуском')
    expect(dialog).to_contain_text('клиентам: 2')
    for width in (390, 350, 1100):
        page.set_viewport_size({'width':width,'height':840})
        assert dialog.locator('.modal-buttons button').evaluate_all("""controls=>{
            const height=controls[0].getBoundingClientRect().height;
            return controls.length>2 && controls.every(button=>
                Math.abs(button.getBoundingClientRect().height-height)<1 &&
                button.scrollWidth<=button.clientWidth+1 && button.scrollHeight<=button.clientHeight+1);
        }""")
    dialog.get_by_role('button',name='Заблокировать',exact=True).click()
    expect(page.locator('#usersTableBody .btn-pass-blocked')).to_have_count(2)
    page.get_by_label('Выбрать всех клиентов в выборке').check()
    rows.last.get_by_label('Удалить',exact=True).click()
    dialog=page.get_by_role('dialog',name='Удалить выбранных клиентов?')
    expect(dialog).to_contain_text('К удалению: 2')
    dialog.get_by_role('button',name='Удалить',exact=True).click()
    expect(rows).to_have_count(0)
    assert not web.calls and not errors
