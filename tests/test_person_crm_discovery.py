from unittest.mock import Mock

from link_manager import access_is_active
from person_crm_discovery import process_next
from storage import config
from storage.sql_documents import read_document, write_document
from test_person_profiles import documents
from test_yclients_client_sync_jobs import queued
from yclients_client_sync import YClientsClientSync


def directory(state, monkeypatch):
    crm = Mock(spec=['find_clients_by_phone', 'staff_for_branch'])
    sync = YClientsClientSync(state.identity, state.branches, crm=crm)
    state.jobs.sync = sync
    monkeypatch.setattr(state.identity, 'integration_credentials',
                        lambda *_: {'partner_token':'test-partner', 'user_token':'test-user'})
    return crm


def test_external_registration_matches_each_salon_without_a_pass_or_overwriting_profile(queued, monkeypatch):
    s = queued
    phone = '+15550100190'
    people = s.identity.people
    crm = directory(s, monkeypatch)
    people.register_contact('max', '7701', phone, documents(s.identity))
    people.update_profile(phone, first_name='Личное', last_name='Имя', email='profile@example.invalid')
    crm.find_clients_by_phone.side_effect = [
        [{'id':10, 'phone':phone, 'name':'Из салона', 'email':'crm@example.invalid'}],
        [{'id':21, 'phone':phone}, {'id':22, 'phone':phone}],
    ]
    crm.staff_for_branch.side_effect = [
        [{'id':'41', 'phone':phone, 'name':'Сотрудник'}],
        [{'id':'51', 'phone':phone}, {'id':'51', 'phone':'+15550100199'}],
    ]
    # The globally disabled integration leaves its queued work for a later enabled cycle.
    monkeypatch.setattr(config, 'YCLIENTS_ENABLED', False)
    process_next(s.jobs)
    crm.find_clients_by_phone.assert_not_called()
    monkeypatch.setattr(config, 'YCLIENTS_ENABLED', True)
    for _ in range(3):
        process_next(s.jobs)
    assert [c.args for c in crm.find_clients_by_phone.call_args_list] == [('11',phone),('12',phone)]
    assert [c.args for c in crm.staff_for_branch.call_args_list] == [('11',),('12',)]
    cards = list(people.cards(phone).values())
    assert len(cards)==1
    card = cards[0]
    assert (card['branch_id'],card['id_ycl'],card['yc_staff_id'],card['client_role'])==(11,10,'41','employee')
    assert card['gate_access'] is False and not access_is_active(card)
    assert (card['user_name'],card['email'],card['max_id'])==('Личное Имя','profile@example.invalid','7701')
    people.register_contact('max','7701',phone)
    process_next(s.jobs)
    assert crm.staff_for_branch.call_count==2


def test_discovery_preserves_block_and_skips_a_branch_disabled_during_read(queued, monkeypatch):
    s = queued
    phone = '+15550100290'
    crm = directory(s, monkeypatch)
    monkeypatch.setattr(config, 'YCLIENTS_ENABLED', True)
    token = s.links.create_link({'branch_id':11, 'phone':phone, 'admin_blocked':True, 'mailing_enabled':False})
    people = s.identity.people
    people.register_contact('telegram','7702',phone,documents(s.identity))
    def clients(branch, target):
        assert s.product.current_connection() is None
        if branch=='12':
            with s.product.connect() as db:
                branches = read_document(db, 'branches.json')
                branches[branch]['enabled'] = False
                write_document(db, 'branches.json', branches)
        return [{'id':74, 'phone':target, 'name':'Имя CRM'}]
    crm.find_clients_by_phone.side_effect=clients
    crm.staff_for_branch.return_value=[]
    for _ in range(3):
        process_next(s.jobs)
    crm.staff_for_branch.assert_called_once_with('11')
    assert set(people.cards(phone))=={token}
    card=people.cards(phone)[token]
    assert card['admin_blocked'] and not access_is_active(card) and card['id_ycl']==74
    assert people.profile(phone)['first_name']=='Имя'
    # A branch-pass registration uses its already known card and does not search unrelated salons.
    people.register_contact('max','7703','+15550100291',documents(s.identity),discover=False)
    process_next(s.jobs)
    assert crm.find_clients_by_phone.call_count==2
