"""A phone owns the personal profile while each branch retains its own pass and roles."""
import re

import pytest

import legal_documents as legal
from registration_samples import agreements
from test_identity_product import identities, PASSWORD


def test_assigning_directory_roles_reuses_card_invitation_and_checks_actor(identities):
    s=identities
    people=s.service.people
    who=people.profile(s.links.get_link('example-client')['phone'])
    with pytest.raises(PermissionError):
        people.assign_branch_role('north',who['id'],'11','employee')
    for _ in range(2):
        people.assign_branch_role('owner',who['id'],'11','employee')
    assert s.links.get_link('example-client')['client_role']=='employee'
    assert [c['token'] for c in people.profile_by_id(who['id'])['cards']]==['example-client']
    first=people.assign_branch_role('owner',who['id'],'11','admin')
    repeated=people.assign_branch_role('owner',who['id'],'11','admin')
    assert repeated['existing'] and repeated['invitation_id']==first['invitation_id'] and len(s.sent)==1
    with s.product.connect() as db:
        invite=db.execute('SELECT client_token,state FROM identity_invitations WHERE id=?',(first['invitation_id'],)).fetchone()
        assert tuple(invite)==('example-client','pending')
    s.links.toggle_user_access('example-client',False)
    with pytest.raises(ValueError,match='блокировку'):
        people.assign_branch_role('owner',who['id'],'11','guest')


def test_directory_sorts_across_pages_and_shows_actual_client_channels(identities):
    s=identities
    people=s.service.people
    for tail,name in [('61','Zulu'),('62','Alpha'),('63','Middle')]:
        token=s.links.create_link({'branch_id':12,'phone':'+155501004'+tail,'user_name':'Sort '+name})
        if name=='Alpha':
            s.links.bind_identity('telegram','79211',token=token)
            s.service.save_prefs_for_token(token,{'enabled':True,'channels':{'telegram':True}})
            p=people.profile('+155501004'+tail)
            assert p['cards'][0]['channels']['telegram']
            assert not p['cards'][0]['channels']['max']
    assert [people.directory('sort',1,start,sort='name',direction='asc')[0]['last_name']
            for start in range(3)]==['Alpha','Middle','Zulu']
    assert people.directory('sort',1,0,sort='name',direction='desc')[0]['last_name']=='Zulu'


def documents(identity):
    with identity.product.connect() as db:
        return {d['kind']:d['version'] for d in legal.current(db,legal.PERSON_DOCS)}


def test_web_consent_after_phone_proof_and_returning_login(identities):
    s=identities
    people=s.service.people
    phone='+15550100412'
    def login():
        challenge=people.request_login_code(phone,'local')['challenge_id']
        code=re.search(r'\b[0-9]{6}\b',s.sent[-1][2]).group()
        return challenge,code
    challenge,code=login()
    pending=people.complete_login(phone,challenge,code)
    with pytest.raises(ValueError):
        people.complete_login(phone,challenge,code)
    assert not people.is_registered(phone)
    with pytest.raises(ValueError):
        people.finish_registration(pending['registration_ticket'],{})
    assert people.finish_registration(pending['registration_ticket'],documents(s.service))==phone
    with pytest.raises(ValueError):
        people.finish_registration(pending['registration_ticket'],documents(s.service))
    raw=people.issue_personal_token(phone)
    s.clock[0]+=61
    assert people.complete_login(phone,*login())==phone
    assert people.authenticate(raw)==phone
    profile=people.profile(phone)
    assert profile['branches']==[] and profile['token_hint']==raw[-6:]
    assert profile['id']==people.token_list()[0]['id']
    assert people.revoke_personal_token(phone) and people.authenticate(raw) is None
    with s.product.connect() as db:
        assert db.execute('SELECT count(*) FROM registration_consent WHERE phone=? AND accepted IS NOT NULL',(phone,)).fetchone()[0]==1


def test_directory_data_yields_to_person_fields_in_present_and_future_branches(identities):
    s=identities
    people=s.service.people
    phone='+15550100412'
    a=s.links.create_link({'branch_id':11,'phone':phone,'user_name':'Первое Имя','email':'directory@example.invalid'})
    b=s.links.create_link({'branch_id':12,'phone':phone})
    assert s.links.get_link(b)['email']=='directory@example.invalid'
    assert not s.service.prefs_for_token(b)['email_verified']
    with pytest.raises(ValueError):
        people.register_contact('telegram','71234',phone,None)
    assert not people.contacts(phone)
    people.register_contact('telegram','71234',phone,documents(s.service))
    people.register_contact('max','61234',phone,None)
    profile=people.profile(phone)
    assert profile['first_name']=='Первое' and profile['last_name']=='Имя'
    assert len(profile['branches'])==2 and not profile['admin_roles']
    assert [s.links.get_link(t)['tg_id'] for t in (a,b)]==['71234']*2
    people.update_profile(phone,first_name='Моё',last_name='Имя',email='own@example.invalid')
    s.links.reconcile_appointments(12,{'108':{'id':108,'phone':phone,'name':'Другое Имя','email':'crm@example.invalid'}})
    for token in (a,b):
        assert s.links.get_link(token)['user_name']=='Моё Имя' and s.links.get_link(token)['email']=='own@example.invalid'
    people.request_email_verification(phone)
    ticket=s.sent[-1][2].rsplit('/',1)[1]
    assert people.confirm_email(ticket) and not people.confirm_email(ticket)
    future=s.links.create_link({'branch_id':12,'phone':phone})
    newer=s.links.get_link(future)
    assert (newer['user_name'],newer['email'],newer['tg_id'],newer['max_id'])==('Моё Имя','own@example.invalid','71234','61234')
    assert s.service.prefs_for_token(future)['effective_channels']['email']
    assert people.profile_by_id(people.directory(query='моё')[0]['id'])['phone']==phone
    s.links.set_user_phone(future,'+15550100413')
    moved=s.links.get_link(future)
    assert not (moved['tg_id'] or moved['max_id'] or moved['email'] or moved['user_name'])
    assert not s.service.prefs_for_token(future)['email_verified']


def test_admin_without_automatic_pass_survives_startup(identities):
    s=identities
    phone='+15550100412'
    invite=s.service.invite('owner','11',phone=phone,grant_client_pass=False)['link'].rsplit('/',1)[1]
    editions=agreements(s.service)
    otp=s.service.request_otp(invite,ip='local',documents=editions)
    code=re.search(r'\b[0-9]{6}\b',s.sent[-1][2]).group()
    result=s.service.accept_invitation(invite,otp['challenge_id'],code,'Руководитель','role@example.invalid',PASSWORD,documents=editions)
    assert s.service.web_admin(result['username'])['branch_ids']==['11']
    s.service.import_legacy()
    profile=s.service.people.profile(phone)
    assert profile['branches']==[]
    assert profile['admin_roles']==[{'branch_id':'11','name':'North','role':'admin'}]
    s.links.create_link({'branch_id':12,'phone':phone})
    assert [branch['role'] for branch in s.service.people.profile(phone)['branches']]==['client']
    with pytest.raises(PermissionError):
        s.service.invite(result['username'],'12',phone=phone)


def test_first_appointment_notifies_an_already_registered_person(identities, monkeypatch):
    import link_manager
    s=identities
    phone='+15550100412'
    s.service.people.register_contact('max','61234',phone,documents(s.service))
    events=[]
    monkeypatch.setattr(link_manager,'_notify_hook',events.append)
    s.links.reconcile_appointments(12,{'108':{'id':108,'phone':phone,'name':'Клиент'}})
    assert len(events)==1
    assert events[0]['event']=='granted' and events[0]['max_id']=='61234' and events[0]['mailing_enabled']
    assert s.service.prefs_for_token(events[0]['token'])['effective_channels']['max']


def test_verified_phone_supersedes_unrelated_links_and_prevents_later_rebinding(identities):
    from access_service import AccessService
    s=identities
    access=AccessService(s.links,s.branches,identity=s.service)
    phone='+15550100412'
    other=s.links.create_link({'branch_id':12,'phone':'+15550100413'})
    own=s.links.create_link({'branch_id':11,'phone':phone})
    assert access.bind_token('max','4211',other)['status']=='success'
    assert access.bind_token('max','4212',own)['status']=='success'
    s.service.people.register_contact('max','4211',phone,documents(s.service))
    assert s.links.get_link(own)['max_id']=='4211' and not s.links.get_link(other)['max_id']
    assert not access.menu_for_identity('max','4212')
    assert [r['branch_id'] for r in access.menu_for_identity('max','4211')]==['11']
    assert access.bind_token('max','4211',other)['status']=='error'
    s.links.set_user_phone(own,'+15550100414')
    assert not access.menu_for_identity('max','4211')
