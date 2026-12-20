"""Pass management through the shared Telegram / MAX dialogue, offline."""
from datetime import timedelta

import pytest

from bot_state import BotStateStore
from bot_workflows import BotWorkflows
from test_product_integration import product
from timeutil import now, parse_datetime


@pytest.fixture
def flows(product):
    return BotWorkflows(product.access, BotStateStore(product.root / 'pass-dialogs.sqlite3'))


def button(view, label):
    return next(row['callback'] for row in view['actions'] if row['label'] == label)


def test_max_contact_temporary_then_manual_permanent_reuses_card(product, flows):
    identity = product.services.identity
    identity.bind_ticket('max', '91', identity.issue_bind_ticket('branchtest', 'max'))
    actor = ('max', '91')
    phone = '+79000000000'
    assert flows.handle_contact(*actor, phone, 'Ирина') is None
    flows.action(*actor, 'x:issue:10')
    choices = flows.handle_contact(*actor, '8 (900) 000-00-00', 'Ирина')
    flows.action(*actor, button(choices, 'Временный'))
    for invalid in ('0', '1.5', '366'):
        retry = flows.message(*actor, invalid)
        assert not any(a['callback'].startswith('x:confirm:') for a in retry['actions'])
    start = now()
    confirm = flows.message(*actor, '3')
    assert not product.links.get_users_by_phone(phone)
    flows.action(*actor, confirm['actions'][0]['callback'])
    (token, card), = product.links.get_users_by_phone(phone)
    assert card['user_name'] == 'Ирина' and not card['is_temporary']
    assert start + timedelta(days=3) <= parse_datetime(card['access_expires']) <= now() + timedelta(days=3)

    flows.action(*actor, 'x:issue:10')
    choices = flows.message(*actor, '9000000000')
    confirm = flows.action(*actor, button(choices, 'Постоянный'))
    flows.action(*actor, confirm['actions'][0]['callback'])
    (same_token, updated), = product.links.get_users_by_phone(phone)
    assert same_token == token and updated['user_name'] == 'Ирина'
    assert updated['access_expires'] is None and product.links.verify_token(token)


def test_one_time_grant_changes_only_selected_branch_and_preserves_client(product, flows):
    actor = ('telegram', '91')
    phone = product.links.get_link(product.token)['phone']
    other = product.links.create_link({'branch_id': 20, 'phone': phone, 'user_name': 'South'})
    product.branches.update_settings(10, {'pass_duration_hours': 5})
    flows.action(*actor, 'x:issue:10')
    choices = flows.message(*actor, phone.lstrip('+'))
    start = now()
    confirm = flows.action(*actor, button(choices, 'Разовый'))
    result = flows.action(*actor, confirm['actions'][0]['callback'])
    assert '/opn/' + product.token in result['text']
    assert len(product.links.get_users_by_phone(phone)) == 2
    assert product.links.get_link(other)['access_expires'] is None
    card = product.links.verify_token(product.token)
    assert card['user_name'] == 'Client' and card['tg_id'] == '77' and not card['is_temporary']
    assert start + timedelta(hours=5) <= parse_datetime(card['access_expires']) <= now() + timedelta(hours=5)


def test_pass_lists_recheck_scope_and_revoke_only_the_current_grant(product, flows):
    actor = ('telegram', '91')
    with pytest.raises(PermissionError):
        flows.action(*actor, 'x:passes:permanent:20:0')
    product.links.create_link({'branch_id': 10, 'user_name': 'Expired', 'phone': '+70000000124'},
                              expires_at=now() - timedelta(days=1))
    product.links.create_link({'branch_id': 20, 'user_name': 'Foreign', 'phone': '+70000000125'}, expires_days=2)
    product.links.set_access_expires(product.token, 1)
    phone = product.links.get_link(product.token)['phone']

    def open_card():
        view = flows.action(*actor, 'x:passes:temp:10:0')
        assert not any('Expired' in a['label'] or 'Foreign' in a['label'] for a in view['actions'])
        row = next(a for a in view['actions'] if 'Client' in a['label'])
        card = flows.action(*actor, row['callback'])
        revoke = button(card, 'Отозвать пропуск')
        for callback in (row['callback'], revoke):
            assert phone[1:] not in callback and product.token not in callback
            assert len(callback.encode()) <= 64
        return revoke

    stale = open_card()
    product.links.set_access_expires(product.token, 2)
    with pytest.raises(ValueError):
        flows.action(*actor, stale)
    assert product.links.verify_token(product.token)
    revoke = open_card()
    flows.action(*actor, revoke)
    assert product.links.verify_token(product.token) is None
    assert product.links.get_link(product.token)['user_name'] == 'Client'
    with pytest.raises(ValueError):
        flows.action(*actor, revoke)
    view = flows.action(*actor, 'x:passes:temp:10:0')
    assert not any('Client' in a['label'] for a in view['actions'])


def test_admin_losing_role_cannot_use_an_open_pass_card(product, flows):
    actor = ('telegram', '91')
    menu = flows.action(*actor, 'x:passes:permanent:10:0')
    client = next(a['callback'] for a in menu['actions'] if 'Client' in a['label'])
    revoke = button(flows.action(*actor, client), 'Отозвать пропуск')
    with product.auth.store.transaction() as admins:
        admins['branchtest']['disabled'] = True
    with pytest.raises(PermissionError):
        flows.action(*actor, revoke)
    assert product.links.verify_token(product.token)


def test_upgrading_a_guest_keeps_the_person_but_not_the_shared_url(product, flows):
    actor = ('telegram', '91')
    phone = '+70000000016'
    old = product.links.create_guest(product.branches.get_branch(10), phone, name='Вера', email='guest@example.org')
    person = product.links.get_link(old)['person_id']
    flows.action(*actor, 'x:issue:10')
    choices = flows.message(*actor, phone)
    review = flows.action(*actor, button(choices, 'Постоянный'))
    receipt = flows.action(*actor, review['actions'][0]['callback'])
    (token, card), = product.links.get_users_by_phone(phone)
    assert product.links.get_link(old) is None and product.links.guest_pass_removed(old)
    assert token != old and receipt['text'].endswith('/opn/' + token)
    assert card['person_id'] == person and card['email'] == 'guest@example.org'
    assert not card['is_temporary'] and card['access_expires'] is None


def test_client_added_while_entering_name_is_not_duplicated_or_overwritten(product, flows):
    actor = ('telegram', '91')
    phone = '+70000000018'
    flows.action(*actor, 'x:issue:10')
    choices = flows.message(*actor, phone)
    flows.action(*actor, button(choices, 'Постоянный'))
    review = flows.message(*actor, 'Новый клиент')
    product.links.create_link({'branch_id': 10, 'phone': phone, 'user_name': 'Запись из кабинета'}, expires_days=2)
    with pytest.raises(ValueError):
        flows.action(*actor, review['actions'][0]['callback'])
    (_, card), = product.links.get_users_by_phone(phone)
    assert card['user_name'] == 'Запись из кабинета' and card['access_expires']
