"""Document publication, version changes during SMS verification and proof."""
from io import BytesIO
import os
import re

import pytest
import legal_documents as legal

from legal_documents import publish
from registration_samples import agreements
from test_identity_product import identities, PASSWORD, PHONE
from test_ui_browser import browser_ui
from test_web_security import web, login


def test_registration_challenge_is_single_use_and_bound_to_browser_and_action(web, tmp_path, monkeypatch):
    from registration_samples import registration_proof
    from storage.sql_documents import DocumentStore, migrate_legacy
    from test_web_security import csrf
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    svc = web.module.product_services().identity
    data = {'branch_name':'Demo', 'name':'Demo owner', 'phone':PHONE, 'yclients_enabled':False,
            'documents':agreements(svc)}
    browser, other = web.app.test_client(), web.app.test_client()
    xsrf = csrf(browser, '/register-branch')
    proof = registration_proof(browser, 'branch')
    def post(client, token, headers):
        return client.post('/register-branch', json=data, headers={'X-CSRF-Token':token, **headers})
    assert post(browser, xsrf, {}).status_code == 400
    assert post(other, csrf(other,'/register-branch'), proof).status_code == 400
    assert post(browser, xsrf, registration_proof(browser, 'person_sms')).status_code == 400
    assert post(browser, xsrf, proof).status_code == 200
    assert post(browser, xsrf, proof).status_code == 400


def test_new_password_policy_and_historical_login():
    from admin_auth import AdminAuth
    from werkzeug.security import generate_password_hash
    AdminAuth.validate_new_password('Пример1!')
    for bad in ('Qq1!', 'example1!', 'EXAMPLE1!', 'Example!!', 'Example12', 'Example1 '):
        with pytest.raises(ValueError):
            AdminAuth.validate_new_password(bad)
    assert AdminAuth.verify_password('legacy', generate_password_hash('legacy'))


def test_new_person_emits_one_owner_notice_across_messengers(identities):
    from product_notifications import ProductNotifications
    state = identities
    service = state.service
    owner = service.web_admin('owner')['person_id']
    notices = ProductNotifications(service, state.links, state.branches, state.billing)
    service.event_sink = notices.event
    service.bind_ticket('max', '80999', service.issue_bind_ticket('owner','max'))
    service.save_admin_preferences('owner', {'events':{'person_registered':{'max':True}}})
    with state.product.connect() as db:
        docs = {d['kind']:d['version'] for d in legal.current(db, legal.PERSON_DOCS)}
    service.people.register_contact('telegram', '70888', PHONE, docs)
    service.people.register_contact('max', '70889', PHONE, None)
    with state.product.connect() as db:
        assert [r[0] for r in db.execute("SELECT person_id FROM notification_inbox WHERE event='person_registered'")] == [owner]
        assert [r[0] for r in db.execute("SELECT channel FROM message_outbox WHERE event='person_registered'")] == ['max']


def test_updated_defaults_preserve_uploaded_editions_and_old_proofs(identities, monkeypatch):
    with identities.product.connect() as db:
        old = publish(db,'client-privacy','client-privacy.txt',b'Previous bundled edition','GateBot')
        digest = db.execute('SELECT digest FROM registration_documents WHERE id=?',(old,)).fetchone()[0]
        monkeypatch.setitem(legal.PREVIOUS_DEFAULTS,'client-privacy',{digest})
        custom = publish(db,'admin-privacy','custom.txt',b'Owner edition','owner')
        legal.setup(db)
        current = legal.current(db,('client-privacy','admin-privacy'))
        assert current[0]['version']!=old and current[1]['version']==custom
        assert db.execute('SELECT content FROM registration_documents WHERE id=?',(old,)).fetchone()[0]==b'Previous bundled edition'
        legal.setup(db)
        assert current==legal.current(db,('client-privacy','admin-privacy'))


def test_current_editions_are_bound_to_the_verified_challenge(identities):
    state = identities
    identity = state.service
    raw = identity.register_branch('98', 'Branch', 'Owner', PHONE)['registration_token']
    first = agreements(identity)
    for invalid in (None, {}, {'terms':first['terms']}, {**first,'terms':True}):
        with pytest.raises(ValueError):
            identity.request_otp(raw, registration=True, documents=invalid)
    assert not state.sent
    challenge = identity.request_otp(raw, registration=True, documents=first)['challenge_id']
    code = re.search(r'\b\d{6}\b', state.sent[-1][2]).group()
    with state.product.connect() as db:
        old = db.execute('SELECT content FROM registration_documents WHERE id=?', (first['terms'],)).fetchone()[0]
        updated = publish(db, 'terms', 'terms.txt', b'Updated service rules', 'owner')
        assert updated != first['terms']
    second = agreements(identity)
    for value in (first, second):
        with pytest.raises(ValueError):
            identity.complete_registration(raw, challenge, code, 'owner@example.invalid', PASSWORD, documents=value)
    assert state.branches.get_branch('98') is None
    state.clock[0] += 61
    challenge = identity.request_otp(raw, registration=True, documents=second)['challenge_id']
    code = re.search(r'\b\d{6}\b', state.sent[-1][2]).group()
    with pytest.raises(ValueError):
        identity.complete_registration(raw, challenge, 'bad', 'owner@example.invalid', PASSWORD, documents=second)
    with state.product.connect() as db:
        assert not db.execute('SELECT 1 FROM registration_consent WHERE accepted IS NOT NULL').fetchone()
    person = identity.complete_registration(raw, challenge, code, 'owner@example.invalid', PASSWORD, documents=second)['person_id']
    with state.product.connect() as db:
        rows = db.execute('SELECT * FROM registration_consent WHERE accepted IS NOT NULL').fetchall()
        assert len(rows) == 2 and {row['document_id'] for row in rows} == set(second.values())
        assert all((row['participant'],row['branch_id'],row['phone'],row['verification_channel'],row['challenge']) ==
                   (person,'98',PHONE,'sms',challenge) and row['accepted'] >= row['presented'] for row in rows)
        assert db.execute('SELECT content FROM registration_documents WHERE id=?', (first['terms'],)).fetchone()[0] == old


def test_document_library_is_owner_only_and_archives_public_editions(web, tmp_path, monkeypatch):
    from storage.sql_documents import DocumentStore, migrate_legacy
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    client = web.app.test_client()
    assert client.get('/admin/documents').status_code in (302,401)
    token = login(client)
    assert client.get('/admin/documents').status_code == 403
    def upload(who, token, name, content):
        return who.post('/admin/documents/terms', data={'csrf_token':token, 'document':(BytesIO(content),name)})
    assert upload(client,token,'terms.txt',b'tenant').status_code == 403
    owner = web.app.test_client()
    token = login(owner,'super')
    assert 'Договор оферты' in owner.get('/admin/documents').text
    assert owner.get('/admin/documents').text.count('Скачать PDF') == 6
    service = web.module.product_services().identity
    with service.product.connect() as db:
        global_document = legal.current(db, legal.PERSON_DOCS)[0]
    assert owner.get(global_document['url']+'?download=pdf').data.startswith(b'%PDF-')
    before = agreements(service)
    old = client.get(f"/documents/terms/{before['terms']}")
    assert old.status_code == 200 and len(old.data) > 200
    edition = f"/documents/terms/{before['terms']}"
    pdf = owner.get(edition+'?download=pdf')
    assert pdf.mimetype == 'application/pdf' and pdf.data.startswith(b'%PDF-')
    assert 'attachment' in pdf.headers['Content-Disposition']
    assert owner.get(edition+'?download=original').data == old.data
    assert upload(owner,'missing','terms.txt',b'bad').status_code == 403
    assert upload(owner,token,'new.pdf',b'not a PDF').status_code == 303
    assert agreements(service) == before
    updated = b'New edition\n'*110000
    assert upload(owner,token,'new.txt',updated).status_code == 303
    after = agreements(service)
    assert after['terms'] != before['terms']
    anonymous = web.app.test_client()
    assert anonymous.get('/documents/terms',follow_redirects=True).data == updated
    assert anonymous.get('/documents/policy',follow_redirects=True).status_code == 200
    assert anonymous.get('/documents/policy?download=pdf',follow_redirects=True).data.startswith(b'%PDF-')
    assert anonymous.get(f"/documents/terms/{before['terms']}").data == old.data
    assert anonymous.get(f"/documents/terms/{after['terms']}").data == updated
    assert anonymous.get(f"/documents/terms/{after['terms']}?download=original").data == updated
    assert anonymous.get(f"/documents/terms/{after['terms']}?download=pdf").status_code == 404
    assert anonymous.get(f"/documents/admin-privacy/{after['terms']}").status_code == 404


@pytest.mark.skipif(os.environ.get('GATEBOT_BROWSER_TESTS')!='1', reason='Opt-in browser acceptance')
def test_client_qr_has_one_unchecked_choice_and_displays_the_document(web, browser_ui, tmp_path, monkeypatch):
    from storage.sql_documents import DocumentStore, migrate_legacy
    migrate_legacy(tmp_path, activate=True)
    monkeypatch.setattr(web.auth, 'store', DocumentStore(tmp_path/'admins.json'))
    web.branches.update_settings(12, {'yclients_enabled':False})
    services = web.module.product_services()
    sent = []
    services.identity.sender = lambda *args: sent.append(args) or {'status':'sent'}
    raw = web.module.product_provider()['branch_join'].admin_view('tenant-a',12,'create')['url'].rsplit('/',1)[1]
    page,origin,expect,errors = browser_ui
    page.goto(origin+'/join/'+raw)
    expect(page.get_by_role('checkbox')).to_have_count(2)
    assert all(not choice.is_checked() for choice in page.get_by_role('checkbox').all())
    page.get_by_role('link',name='Прочитать согласие').click()
    dialog = page.get_by_role('dialog')
    expect(dialog).to_contain_text('ОГРНИП')
    dialog.get_by_role('button',name='Закрыть').click()
    page.locator('#phone').fill('+15550100221')
    page.get_by_role('button',name='Получить код').click()
    assert not sent
    for choice in page.get_by_role('checkbox').all(): choice.check()
    page.get_by_role('button',name='Получить код').click()
    expect(page.locator('#code')).to_be_visible()
    code = re.search(r'\b\d{6}\b', sent[-1][2]).group()
    page.locator('#code').fill(code)
    page.get_by_role('button',name='Подтвердить телефон').click()
    page.locator('#name').fill('Guest')
    page.get_by_role('button',name='Зарегистрироваться').click()
    page.wait_for_url('**/opn/*')
    with services.identity.product.connect() as db:
        row = db.execute('SELECT d.kind,c.branch_id,c.verification_channel FROM registration_consent c '
                         'JOIN registration_documents d ON c.document_id=d.id WHERE accepted IS NOT NULL').fetchall()
    assert {tuple(item) for item in row} == {('client-privacy','12','sms'),('terms','12','sms')}
