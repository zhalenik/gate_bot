from storage.sql_documents import migrate_legacy, DocumentStore
from test_web_security import csrf, login, post, web


def test_person_directory_token_and_single_branch_are_scoped(web, tmp_path, monkeypatch):
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    identity = web.module.product_services().identity
    people = identity.people
    phone = web.links.get_link(web.token_a)['phone']
    import legal_documents as legal
    with identity.product.connect() as db:
        docs = {d['kind']:d['version'] for d in legal.current(db,legal.PERSON_DOCS)}
    people.register_contact('telegram', '3216', phone, docs)
    profile = people.profile(phone)
    card = '/admin/people/' + profile['id']
    visitor = web.app.test_client()
    assert visitor.get('/person').location.endswith('/person/login')
    assert visitor.get(card).status_code in (302, 403)
    branch_admin = web.app.test_client()
    login(branch_admin)
    assert branch_admin.get('/admin/people').status_code == 403
    assert branch_admin.get(card).status_code == 403
    assert branch_admin.post(card+'/roles',data={'csrf_token':csrf(branch_admin,'/admin/users'),
                             'branch_id':'12','role':'employee'}).status_code==403
    owner = web.app.test_client()
    owner_csrf = login(owner,'super')
    assert phone in owner.get('/admin/people', query_string={'q':phone}).text
    rendered=owner.get(card).text
    assert '3216' in rendered and '/admin/users#client='+web.token_a in rendered

    # Log in through the same verified person session used by SMS and bot handoffs.
    from person_web import login_person
    with web.app.test_request_context():
        from flask import session
        login_person(phone)
        opaque = session['person_session']
    with visitor.session_transaction() as session:
        session['person_session'] = opaque
    form = csrf(visitor, '/person/profile')
    assert visitor.get('/person/branches/123').status_code == 404
    assert visitor.get('/person/branches/12').location.endswith('/opn/'+web.token_a)
    assert 'Токен для мобильного' not in visitor.get('/person/profile').text
    assert visitor.post('/person/token',data={'csrf_token':form}).status_code == 404
    issue='/admin/api/personal-tokens'
    assert post(branch_admin,csrf(branch_admin,'/admin/users'),issue,{'phone':phone}).status_code==403
    result=post(owner,owner_csrf,issue,{'phone':phone})
    assert result.status_code==201
    token=result.json['token']
    assert people.authenticate(token)==phone
    token_table = owner.get('/admin/service-api').text
    assert card in token_table and phone in token_table and token not in token_table
    assert token not in owner.get(card).text
    assert branch_admin.post(card+'/token/revoke',data={'csrf_token':csrf(branch_admin,'/admin/users')}).status_code==403
    assert owner.post(card+'/token/revoke', data={'csrf_token':owner_csrf}).status_code == 303
    assert people.authenticate(token) is None
    assert visitor.post('/person/logout', data={'csrf_token':form}).status_code == 303
    with visitor.session_transaction() as session:
        session['person_session'] = opaque
    assert visitor.get('/person').location.endswith('/person/login')
    assert not web.calls
