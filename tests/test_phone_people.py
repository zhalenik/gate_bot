"""Cross-branch client identity and native login, with synthetic contacts and an offline sender."""
import hashlib
import re
from types import SimpleNamespace

from access_service import AccessService
from bot_menu import gate_menu, navigation
from bot_state import BotStateStore
from test_branch_hours_web import hours_web
from test_identity_product import identities
from test_web_security import web


def test_verified_person_can_join_both_bots_before_a_branch_exists(identities):
    state=identities
    people=state.service.people
    phone='+15550100412'
    access=AccessService(state.links,state.branches,identity=state.service)
    assert access.bind_verified_phone('telegram','7123',phone)['status']=='success'
    assert access.bind_verified_phone('max','8312',phone)['count']==0
    assert people.contacts(phone)=={'telegram':'7123','max':'8312'}
    assert not access.menu_for_identity('telegram','7123')
    assert not state.service.bot_admin('telegram','7123')
    first=state.links.create_link({'phone':phone,'branch_id':11})
    second=state.links.create_link({'phone':phone,'branch_id':12,'mailing_enabled':False})
    fake=state.links.create_link({'phone':phone,'branch_id':12,'is_temporary':True,'system_phone':True})
    assert set(people.cards(phone))=={first,second}
    assert state.links.get_link(fake)['max_id'] is None
    assert all(state.links.get_link(token)['max_id']=='8312' for token in (first,second))
    assert state.service.prefs_for_token(first)['channels']['telegram']
    assert not state.service.prefs_for_token(second)['enabled']
    assert {str(section['branch_id']) for section in access.menu_for_identity('max','8312')}=={'11','12'}
    assert access.bind_verified_phone('max','8312','+15550100555')['status']=='error'
    state.links.set_user_phone(first,'+15550100666')
    assert first not in people.cards(phone) and state.links.get_link(first)['tg_id'] is None
    other=state.links.create_link({'phone':'+15550100111','branch_id':12})
    assert access.bind_token('telegram','5555',other)['status']=='success'
    assert not people.bot_phone('telegram','5555')
    future=state.links.create_link({'phone':'+15550100111','branch_id':11})
    assert state.links.get_link(future)['tg_id'] is None


def test_native_token_needs_fresh_otp_and_is_revocable_without_affecting_cards(hours_web,monkeypatch):
    identity=hours_web.module.product_services().identity
    sent=[]
    def send(channel, recipient, text, context):
        sent.append(text)
        return {'status':'sent'}
    stamp=[identity.clock()]
    monkeypatch.setattr(identity,'clock',lambda:stamp[0])
    monkeypatch.setattr(identity,'sender',send)
    client=hours_web.app.test_client()
    path='/api/native/v1/auth'
    phone='+15550100412'
    choices={d['kind']:d['version'] for d in client.get(path+'/documents').json['documents']}
    payload={'phone':phone,'documents':choices}
    def challenge():
        response=client.post(path+'/code',json=payload)
        assert response.status_code==202 and response.json['ready']
        otp=re.search(r'\b[0-9]{6}\b',sent[-1]).group()
        return {**payload,'challenge_id':response.json['challenge_id'],'code':otp}
    first=challenge()
    assert client.post(path+'/code',json=payload).status_code==429
    assert client.post(path+'/token',json={**first,'phone':'+15550100777'}).status_code==400
    raw=client.post(path+'/token',json=first).json['access_token']
    assert client.post(path+'/token',json=first).status_code==400
    people=identity.people
    assert people.authenticate(raw)==phone and not people.cards(phone)
    with identity.product.connect() as db:
        stored=db.execute('SELECT token_hash FROM phone_people WHERE phone=?',(phone,)).fetchone()[0]
        assert stored==hashlib.sha256(raw.encode('ascii')).hexdigest()
    assert people.authenticate(stored) is None and people.authenticate_digest(stored)==phone
    stamp[0]+=61
    next_token=client.post(path+'/token',json=challenge()).json['access_token']
    assert not people.authenticate(raw) and not people.authenticate_digest(stored)
    assert client.delete(path+'/token',headers={'Authorization':'Bearer '+raw}).status_code==401
    assert client.delete(path+'/token',headers={'Authorization':'Bearer '+next_token}).status_code==204
    assert not people.authenticate(next_token)


def test_active_branches_use_inline_selection_and_stale_callbacks_recheck(tmp_path):
    sections=[{'branch_id':str(n),'active':True,'branch_name':name,
               'buttons':[{'id':'entry','type':'gate','label':'Въезд'}]} for n,name in ((1,'Бета'),(2,'Альфа'))]
    service=SimpleNamespace(menu_for_identity=lambda *_:sections)
    for platform in ('telegram','max'):
        bot=SimpleNamespace(service=service,workflows=None,state=BotStateStore(tmp_path/'bot.sqlite3'),namespace=platform)
        menu=lambda dest:gate_menu(bot,platform,'123',0,dest,lambda kind,branch,key:kind+':'+branch+':'+key)
        text,rows,_=menu('')
        assert [row[0]['label'] for row in rows[:2]]==['Альфа','Бета']
        assert navigation(rows[0][0]['callback'])==('2',0)
        assert not any(item['callback'].startswith('g:') for row in rows for item in row)
        assert menu('2')[1][0][0]['callback']=='g:2:entry'
        assert menu(None)[1][0][0]['callback']=='g:2:entry'
        sections[1]['active']=False
        assert menu('2')[1][0][0]['callback']=='g:1:entry'
        sections[1]['active']=True
