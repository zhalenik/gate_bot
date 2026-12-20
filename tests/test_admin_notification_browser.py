"""Offline browser acceptance of selected versus actually connected channels."""
import os

import pytest

from test_ui_browser import browser_ui, sign_in
from test_web_security import web


pytestmark = pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS') != '1',
                                reason='Opt-in browser acceptance')


def test_event_filter_read_all_and_branch_pause_across_client_pages(web, browser_ui, tmp_path, monkeypatch):
    from storage import config
    from storage.sql_documents import DocumentStore, migrate_legacy
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    monkeypatch.setattr(config,'CLIENT_OUTBOUND_ENABLED',True)
    services = web.module.product_services()
    services.identity.attach_console_account('tenant-a','+15550300101')
    page, origin, expect, _ = browser_ui
    sign_in(page, origin, 'tenant-a')
    page.goto(origin+'/admin/notification-settings')
    check = page.locator('input[name=quota_warning]')
    check.uncheck()
    page.get_by_role('button',name='Сохранить',exact=True).click()
    expect(page.locator('#identityNotice')).to_contain_text('сохранены')
    page.reload()
    expect(check).not_to_be_checked()
    check.check()
    page.get_by_role('button',name='Сохранить',exact=True).click()
    expect(page.locator('#identityNotice')).to_contain_text('сохранены')
    services.notifications.event('quota_warning','12',{'event_id':'browser-quota','quota':100,'spent':81})
    page.goto(origin+'/admin/notifications')
    expect(page.locator('#readAllNotifications')).to_be_visible()
    page.locator('#readAllNotifications').click()
    expect(page.locator('#readAllNotifications')).to_be_disabled()
    page.reload()
    page.locator('#showUnreadNotifications').click()
    expect(page.get_by_text('Всё прочитано',exact=True)).to_be_visible()
    page.goto(origin+'/admin/client-notices')
    switch = page.get_by_role('switch')
    expect(switch).to_be_checked()
    switch.click()
    expect(switch).not_to_be_checked()
    for path in ('/preferences/'+web.token_a,'/pwa/'+web.token_a+'/preferences'):
        page.goto(origin+path)
        expect(page.locator('#clientMailingState')).to_have_text('Уведомления отключены администратором')
        expect(page.locator('#clientChannel-email')).to_be_disabled()
    page.goto(origin+'/admin/users')
    page.get_by_role('button',name='Уведомления: Client A',exact=True).click()
    expect(page.locator('.client-notifications-modal')).to_contain_text('Уведомления отключены администратором')
    expect(page.locator('#admin-client-channel-email')).to_be_disabled()
    page.goto(origin+'/admin/client-notices')
    page.get_by_role('switch').click()
    for cabinet in ('admin','office'):
        page.set_viewport_size({'width':350,'height':760})
        page.goto(origin+'/'+cabinet+'/client-notices')
        expect(page.get_by_role('heading',name='Рассылка клиентам')).to_be_visible()
        expect(page.locator('.delivery-journal')).to_have_count(0)
        page.get_by_role('link',name='Очередь и история').click()
        assert '/'+cabinet+'/client-delivery' in page.url
        expect(page.get_by_role('heading',name='Очередь отправки уведомлений')).to_be_visible()
        expect(page.locator('.notice-editor')).to_have_count(0)
        page.get_by_role('link',name='Показать очередь').click()
        expect(page.locator('.delivery-filter [aria-current]')).to_have_text('В очереди')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.get_by_role('link',name='Настроить рассылку').click()
        expect(page.get_by_role('switch')).to_be_checked()
    page.goto(origin+'/preferences/'+web.token_a)
    expect(page.locator('#clientChannel-email')).to_be_enabled()


def test_inbox_filter_selection_and_delete_on_desktop_and_in_office(web, browser_ui, tmp_path, monkeypatch):
    from storage.sql_documents import DocumentStore, migrate_legacy
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    services = web.module.product_services()
    services.identity.attach_console_account('tenant-a', '+15550300108')
    kinds = ['quota_warning', 'quota_exhausted', 'client_preferences_changed']
    services.identity.select_admin_events('tenant-a', kinds)
    for kind in kinds:
        services.notifications.event(kind, '12', {'event_id':kind, 'message':kind})
    page, origin, expect, _ = browser_ui
    sign_in(page, origin, 'tenant-a')
    page.goto(origin+'/admin/notifications')
    rows = page.locator('#notificationList article')
    expect(rows).to_have_count(3)

    def apply_filter(*events):
        page.locator('#notificationFilter').click()
        picker = page.get_by_role('dialog', name='Типы событий')
        expect(picker).to_be_visible()
        for event in events:
            picker.locator('input[value="' + event + '"]').check()
        assert picker.evaluate('node => node.scrollWidth <= node.clientWidth')
        picker.get_by_role('button', name='Применить').click()
        expect(page.locator('#notificationChips button')).to_have_count(len(events))

    apply_filter('quota_warning', 'client_preferences_changed')
    expect(rows).to_have_count(2)
    expect(page.locator('#readAllNotifications')).to_be_hidden()
    rows.filter(has_text='quota_warning').get_by_role('checkbox').check()
    page.get_by_role('button', name='Прочитать выбранное').click()
    expect(page.locator('#notificationCount')).to_have_text('2')
    page.locator('#showUnreadNotifications').click()
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text('client_preferences_changed')
    page.locator('#selectAllNotifications').check()
    page.locator('#readSelectedNotifications').click()
    expect(rows).to_have_count(0)
    expect(page.locator('#notificationCount')).to_have_text('1')

    page.set_viewport_size({'width':350, 'height':760})
    page.goto(origin+'/office/notifications')
    expect(rows).to_have_count(3)
    apply_filter('quota_warning', 'client_preferences_changed')
    expect(rows).to_have_count(2)
    page.locator('#selectAllNotifications').check()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#deleteSelectedNotifications').click()
    dialog = page.get_by_role('dialog', name='Удалить события?')
    expect(dialog).to_contain_text('(2)')
    dialog.get_by_role('button', name='Отмена').click()
    expect(rows).to_have_count(2)
    page.locator('#deleteSelectedNotifications').click()
    services.notifications.event('quota_warning', '12', {'event_id':'after-selection','message':'Новое событие'})
    dialog.get_by_role('button', name='Удалить', exact=True).click()
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text('Новое событие')
    page.locator('#notificationFilter').click()
    page.locator('#resetNotificationFilter').click()
    expect(rows).to_have_count(2)
    expect(rows.filter(has_text='quota_exhausted')).to_have_count(1)
    assert web.calls == []


def test_unbound_max_preference_is_honest_and_survives_save(web, browser_ui, tmp_path, monkeypatch):
    from storage.sql_documents import DocumentStore, migrate_legacy

    page, origin, expect, errors = browser_ui
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path / 'admins.json'))
    identity = web.module.product_services().identity
    identity.attach_console_account('super', '+15550300303')
    identity.save_admin_preferences('super', {'events': {'sms_received': {'max': True}}})
    sign_in(page, origin)
    page.goto(origin + '/admin/notification-settings')
    card = page.locator('#adminNotificationChannels [data-channel=max]')
    expect(card).to_contain_text('Аккаунт не подключён')
    expect(card.get_by_role('button', name='Подключить MAX')).to_be_visible()
    expect(page.locator('[name=sms_received_max]')).to_be_checked()
    expect(page.locator('[name=sms_received_max]')).to_be_disabled()
    expect(page.locator('[name=quota_warning_telegram]')).to_be_disabled()
    expect(page.locator('#adminNotificationUnavailable')).to_contain_text('MAX')
    page.get_by_role('button', name='Сохранить', exact=True).click()
    expect(page.locator('#identityNotice')).to_contain_text('нужно завершить подключение')
    assert identity.admin_preferences('super')['events']['sms_received']['max'] is True

    ticket = identity.issue_bind_ticket('super', 'max')
    identity.bind_ticket('max', '92', ticket)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(card).to_contain_text('Аккаунт подключён')
    expect(card.get_by_role('button', name='Подключить MAX')).to_be_hidden()
    expect(page.locator('#adminNotificationUnavailable')).to_be_hidden()
    expect(page.locator('[name=sms_received_max]')).to_be_checked()
    expect(page.locator('[name=sms_received_max]')).to_be_enabled()
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    switch=page.locator('[name=sms_received]')
    row=switch.locator('xpath=ancestor::tr')
    expect(row.locator('td').first).to_be_hidden()
    assert switch.bounding_box()['width']>=38
    with page.expect_response(lambda r: r.url.endswith('/notification-settings/sms_received') and r.request.method=='POST'):
        switch.uncheck()
    expect(switch).to_be_enabled()
    expect(switch).not_to_be_checked()
    assert 'sms_received' not in identity.admin_preferences('super')['active_events']
    assert not any(identity.admin_preferences('super')['events']['sms_received'].values())
    switch.click()
    dialog=page.get_by_role('dialog',name='Входящие SMS')
    expect(dialog).to_be_visible()
    dialog.get_by_label('MAX',exact=True).check()
    dialog.get_by_role('button',name='Сохранить',exact=True).click()
    expect(dialog).not_to_be_visible()
    page.reload()
    expect(switch).to_be_checked()
    row.get_by_role('button',name='Входящие SMS').click()
    expect(dialog.get_by_label('MAX',exact=True)).to_be_checked()
    dialog.get_by_role('button',name='Отмена').click()
    assert web.calls == []


@pytest.mark.parametrize('username', ['super', 'tenant-a'])
def test_profile_email_connects_in_card_and_disconnected_switches_preserve_choices(web, browser_ui, tmp_path, monkeypatch, username):
    from storage.sql_documents import DocumentStore, migrate_legacy

    page, origin, expect, errors = browser_ui
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path / 'admins.json'))
    identity = web.module.product_services().identity
    phone = web.links.load_links()[web.token_a]['phone']
    if username != 'super':
        identity.attach_console_account(username, phone, client_token=web.token_a)
    identity.admin_email(username, 'profile@example.invalid')
    identity.save_admin_preferences(username, {'events': {'gate_requested': {'email': True, 'max': True}}})
    ticket = identity.issue_bind_ticket(username, 'telegram')
    identity.bind_ticket('telegram', '92', ticket)
    sign_in(page, origin, username)
    page.goto(origin + '/admin/notification-settings')

    email_card = page.locator('#adminNotificationChannels [data-channel=email]')
    expect(page.locator('#adminNotificationChannels .stat-card')).to_have_count(4)
    expect(page.get_by_role('heading', name='Email для уведомлений')).to_have_count(0)
    expect(email_card).to_contain_text('profile@example.invalid')
    expect(email_card).to_contain_text('Адрес подключён')
    expect(email_card.get_by_role('button', name='Изменить email')).to_be_visible()
    expect(page.locator('[name=gate_requested_email]')).to_be_checked()
    expect(page.locator('[name=gate_requested_email]')).to_be_enabled()
    expect(page.locator('[name=gate_requested_telegram]')).to_be_enabled()
    expect(page.locator('[name=gate_requested_max]')).to_be_disabled()

    # An in-card email edit must keep an unsaved event choice in the table.
    # A slow refresh started before the edit must not restore the previous address.
    page.evaluate("""() => {
        const previous = JSON.parse(document.getElementById('identityBootstrap').textContent).data.preferences;
        const originalFetch = window.fetch;
        window.fetch = (url, options) => {
            if (url === '/admin/api/identity/notification-settings' && (!options?.method || options.method === 'GET')) {
                return new Promise(resolve => {
                    window.releaseConnectionRefresh = () => {
                        window.fetch = originalFetch;
                        resolve(new Response(JSON.stringify({preferences: previous}), {status: 200, headers: {'Content-Type': 'application/json'}}));
                    };
                });
            }
            return originalFetch(url, options);
        };
        window.dispatchEvent(new Event('focus'));
    }""")
    page.locator('[name=gate_error_telegram]').check()
    email_card.get_by_role('button', name='Изменить email').click()
    expect(email_card.get_by_label('Email', exact=True)).to_have_value('profile@example.invalid')
    email_card.get_by_label('Email', exact=True).fill('edited@example.invalid')
    email_card.get_by_role('button', name='Сохранить email', exact=True).click()
    expect(page.locator('#identityNotice')).to_contain_text('Email сохранён')
    page.evaluate('window.releaseConnectionRefresh()')
    expect(email_card).to_contain_text('edited@example.invalid')
    expect(page.locator('[name=gate_error_telegram]')).to_be_checked()
    assert web.links.load_links()[web.token_a]['email'] == ('' if username=='super' else 'edited@example.invalid')
    expect(page.locator('[name=gate_requested_email]')).to_be_enabled()

    # Clear only the email contact, preserve the disabled selected event on save.
    email_card.get_by_role('button', name='Изменить email').click()
    email_card.get_by_label('Email', exact=True).fill('')
    email_card.get_by_role('button', name='Сохранить email', exact=True).click()
    expect(email_card.get_by_role('button', name='Подключить Email')).to_be_visible()
    expect(page.locator('[name=gate_requested_email]')).to_be_disabled()
    expect(page.locator('[name=gate_requested_email]')).to_be_checked()
    page.get_by_role('button', name='Сохранить', exact=True).click()
    expect(page.locator('#identityNotice')).to_contain_text('Настройки сохранены')
    saved = identity.admin_preferences(username)
    assert saved['email'] == '' and saved['channels']['email'] is False
    assert saved['events']['gate_requested']['email'] is True
    assert saved['events']['gate_requested']['max'] is True
    assert saved['events']['gate_error']['telegram'] is True

    email_card.get_by_role('button', name='Подключить Email').click()
    email_card.get_by_label('Email', exact=True).fill('restored@example.invalid')
    email_card.get_by_role('button', name='Отмена', exact=True).click()
    expect(page.locator('#adminNotificationEmailForm')).to_be_hidden()
    assert web.links.load_links()[web.token_a]['email'] == ''
    email_card.get_by_role('button', name='Подключить Email').click()
    email_card.get_by_label('Email', exact=True).fill('restored@example.invalid')
    email_card.get_by_role('button', name='Сохранить email', exact=True).click()
    expect(page.locator('[name=gate_requested_email]')).to_be_enabled()
    expect(page.locator('[name=gate_requested_email]')).to_be_checked()
    page.reload()
    expect(email_card).to_contain_text('restored@example.invalid')
    expect(page.locator('[name=gate_requested_email]')).to_be_enabled()
    page.set_viewport_size({'width': 390, 'height': 844})
    email_card.get_by_role('button', name='Изменить email').click()
    expect(email_card.get_by_label('Email', exact=True)).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(tmp_path / ('notification-channels-' + username + '.png')), full_page=True)
    assert web.calls == []
