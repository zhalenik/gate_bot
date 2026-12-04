"""Gate QR regression tests: no hardware or external delivery."""
from registration_samples import agreements
import re
from types import SimpleNamespace

import pytest
from flask import Flask, abort, request, session

from access_service import AccessService
from gate_qr_service import DEVICE_SECONDS, SESSION_DEVICE_SECONDS, GateQRService, GateQRUnavailable
from gate_qr_web import create_blueprint
from identity_service import OtpRateLimit
from tests.test_identity_product import identities, PHONE


@pytest.fixture
def qr(identities):
    state = identities
    state.branches.update_settings('11', {'buttons': [
        {'type': 'gate', 'label': 'Entry', 'phone': '+15550200001'},
        {'type': 'gate', 'label': 'Exit', 'phone': '+15550200002'},
        {'type': 'admin', 'label': 'Call administrator', 'phone': '+15550200003'},
    ]})
    calls = []
    access = AccessService(state.links, state.branches,
                           opener=lambda phone, **kwargs: calls.append(phone) or {'status': 'success', 'delivery': 'simulated', 'confirmed': False},
                           cooldown_seconds=20)
    svc = GateQRService(state.service, state.links, state.branches, access)
    gate = state.branches.get_branch('11').buttons[0]
    result = svc.admin_view('north', '11', gate.stable_id, 'create')
    raw = result['url'].rsplit('/', 1)[1]
    return SimpleNamespace(base=state, svc=svc, access=access, calls=calls, raw=raw, gate=gate)


def verify(qr, raw=None, browser='browser-one'):
    raw = raw or qr.raw
    code = qr.svc.request_code(raw, PHONE, browser, '127.0.0.1')
    digits = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    return qr.svc.verify_code(raw, browser, code['challenge_id'], digits)


def test_public_identifier_never_grants_access_and_scopes_phone(qr):
    assert qr.svc.state(qr.raw)['state'] == 'phone_required'
    with pytest.raises(PermissionError): qr.svc.open(qr.raw, None, 'request-0000000001')
    assert qr.svc.request_code(qr.raw, '+15550177777', 'browser')['state'] == 'not_found'
    qr.base.links.create_link({'branch_id': 12, 'user_name': 'Other branch', 'phone': '+15550177777'})
    assert qr.svc.request_code(qr.raw, '+15550177777', 'browser')['state'] == 'not_found'
    assert not qr.base.sent and not qr.calls
    assert qr.svc.admin_view('north', '11', qr.gate.stable_id)['url'].endswith(qr.raw)
    with pytest.raises(PermissionError): qr.svc.admin_view('north', '12', qr.gate.stable_id, 'create')


def test_code_verifies_device_shared_access_and_cooldown(qr):
    device = verify(qr)
    assert len(qr.base.sent[-1][2].encode('utf-16-be')) <= 140
    assert qr.base.sent[-1][3]['purpose'] == 'otp'
    assert qr.svc.state(qr.raw, device)['state'] == 'active'
    assert qr.svc.open(qr.raw, device, 'request-0000000002')['status'] == 'success'
    assert qr.svc.open(qr.raw, device, 'request-0000000003')['http_status'] == 429
    assert qr.calls == ['+15550200001']
    with qr.base.product.connect() as db:
        assert not db.execute('SELECT 1 FROM gate_qr_devices WHERE token_hash=?', (device,)).fetchone()
    qr.svc.forget_device(qr.raw, device)
    assert qr.svc.state(qr.raw, device)['state'] == 'phone_required'
    with pytest.raises(PermissionError): qr.svc.open(qr.raw, device, 'request-0000000004')


def test_sms_resend_global_limit_browser_binding_and_attempt_budget(qr):
    challenge = qr.svc.request_code(qr.raw, PHONE, 'one', '127.0.0.1')['challenge_id']
    code = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    assert qr.svc.challenge_status(qr.raw, 'one')['retry_after'] == 60
    assert qr.svc.challenge_status(qr.raw, 'other')['challenge_id'] is None
    with pytest.raises(OtpRateLimit): qr.svc.request_code(qr.raw, PHONE, 'other')
    with pytest.raises(ValueError): qr.svc.verify_code(qr.raw, 'other', challenge, code)
    wrong = '000000' if code != '000000' else '111111'
    for _ in range(5):
        with pytest.raises(ValueError): qr.svc.verify_code(qr.raw, 'one', challenge, wrong)
    with pytest.raises(ValueError): qr.svc.verify_code(qr.raw, 'one', challenge, code)
    with qr.base.product.connect() as db:
        assert db.execute('SELECT attempts FROM identity_otp WHERE id=?', (challenge,)).fetchone()[0] == 5
    qr.base.clock[0] += 61
    device = verify(qr)
    assert qr.svc.state(qr.raw, device)['state'] == 'active'


def test_failed_simulated_delivery_never_approves_code(qr):
    def send(channel, phone, text, context):
        qr.base.sent.append((channel, phone, text, context))
        return {'status': 'success', 'delivery': 'simulated'}
    qr.base.service.sender = send
    challenge = qr.svc.request_code(qr.raw, PHONE, 'browser')
    assert challenge['state'] == 'delivery_failed' and not challenge['ready']
    digits = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    with pytest.raises(ValueError): qr.svc.verify_code(qr.raw, 'browser', challenge['challenge_id'], digits)


def test_no_pass_duplicate_phone_subscription_and_global_otp_limit(qr):
    qr.base.links.toggle_user_access('example-client', False)
    assert qr.svc.request_code(qr.raw, PHONE, 'browser')['state'] == 'no_pass'
    qr.base.links.toggle_user_access('example-client', True)
    qr.access.billing = SimpleNamespace(subscription_view=lambda branch: {'available': False})
    assert qr.svc.request_code(qr.raw, PHONE, 'browser')['state'] == 'no_pass'
    qr.access.billing = None
    duplicate = qr.base.links.create_link({'branch_id': 11, 'user_name': 'Duplicate', 'phone': PHONE})
    assert qr.svc.request_code(qr.raw, PHONE, 'browser')['state'] == 'ambiguous'
    qr.base.links.delete_link(duplicate)
    assert not qr.base.sent
    invitation = qr.base.service.invite('owner', '11', client_token='example-client')
    qr.base.service.request_otp(invitation['link'].rsplit('/', 1)[1], ip='127.0.0.1', documents=agreements(qr.base.service))
    with pytest.raises(OtpRateLimit): qr.svc.request_code(qr.raw, PHONE, 'browser')


def test_revoke_link_new_code_and_expired_challenge(qr):
    challenge = qr.svc.request_code(qr.raw, PHONE, 'browser')
    digits = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    qr.base.clock[0] += 301
    with pytest.raises(ValueError): qr.svc.verify_code(qr.raw, 'browser', challenge['challenge_id'], digits)
    revoked = qr.svc.admin_view('north', '11', qr.gate.stable_id, 'revoke')
    assert not revoked['enabled'] and revoked['url'] is None
    with pytest.raises(GateQRUnavailable): qr.svc.state(qr.raw)
    enabled = qr.svc.admin_view('north', '11', qr.gate.stable_id, 'create')
    assert enabled['enabled'] and not enabled['url'].endswith(qr.raw)
    with pytest.raises(GateQRUnavailable): qr.svc.state(qr.raw)


def test_device_rechecks_pass_phone_expiry_and_branch(qr):
    device = verify(qr)
    qr.base.links.toggle_user_access('example-client', False)
    assert qr.svc.state(qr.raw, device)['state'] == 'no_pass'
    with pytest.raises(PermissionError): qr.svc.open(qr.raw, device, 'request-0000000005')
    qr.base.links.toggle_user_access('example-client', True)
    assert qr.svc.state(qr.raw, device)['state'] == 'active'
    qr.base.clock[0] += DEVICE_SECONDS + 1
    assert qr.svc.state(qr.raw, device)['state'] == 'phone_required'
    device = verify(qr)
    qr.base.links.update_user('example-client', {'phone': '+15550177777'})
    qr.base.links.update_user('example-client', {'phone': PHONE})
    assert qr.svc.state(qr.raw, device)['state'] == 'phone_required'  # no intervening browser visit needed
    assert not qr.calls


def test_rotation_revocation_and_removal_never_transfer_gate(qr):
    device = verify(qr)
    data = qr.base.branches.load_branches()['11']['buttons']
    old = qr.gate
    # Explicit ID preserves the physical gate when its number is edited.
    data[0]['phone'] = '+15550200009'
    qr.base.branches.update_settings('11', {'buttons': list(reversed(data))})
    assert qr.svc.open(qr.raw, device, 'request-0000000006')['status'] == 'success'
    assert qr.calls == ['+15550200009']
    new_url = qr.svc.admin_view('north', '11', old.stable_id, 'rotate')['url']
    with pytest.raises(GateQRUnavailable): qr.svc.state(qr.raw, device)
    raw = new_url.rsplit('/', 1)[1]
    assert qr.svc.state(raw, device)['state'] == 'active'
    qr.base.branches.update_settings('11', {'buttons': [b for b in data if b['stable_id'] != old.stable_id]})
    with pytest.raises(GateQRUnavailable): qr.svc.state(raw, device)
    # A newly added gate at the same old list position must not inherit its QR.
    remaining = qr.base.branches.load_branches()['11']['buttons']
    remaining.insert(0, {'type': 'gate', 'label': 'Replacement', 'phone': '+15550200009'})
    qr.base.branches.update_settings('11', {'buttons': remaining})
    with pytest.raises(GateQRUnavailable): qr.svc.state(raw, device)


def test_legacy_reorder_matches_route_and_rejects_arbitrary_stable_id(qr):
    before = qr.base.branches.get_branch('11').buttons
    source = qr.base.branches.load_branches()['11']['buttons']
    legacy = [{k: v for k, v in b.items() if k != 'stable_id'} for b in reversed(source)]
    qr.base.branches.update_settings('11', {'buttons': legacy})
    reordered = qr.base.branches.get_branch('11').buttons
    expected = [b for kind in ('gate', 'admin') for b in reversed(before) if b.type == kind]
    assert [(b.phone, b.stable_id) for b in reordered] == [(b.phone, b.stable_id) for b in expected]
    assert qr.svc.admin_view('north', '11', qr.gate.stable_id)['url'].endswith('/' + qr.raw)
    next(b for b in legacy if b['type'] == 'gate')['stable_id'] = 'invented-gate-identity'
    with pytest.raises(ValueError): qr.base.branches.update_settings('11', {'buttons': legacy})


def test_access_service_final_phone_and_gate_guards(qr):
    qr.base.links.update_user('example-client', {'phone': '+15550177777'})
    result = qr.access.open_for_token('example-client', qr.gate.id, expected_phone=PHONE, expected_gate_id=qr.gate.stable_id)
    assert result['http_status'] == 403 and not qr.calls
    result = qr.access.open_for_token('example-client', qr.gate.id, expected_phone='+15550177777', expected_gate_id='wrong-gate-identity')
    assert result['http_status'] == 403 and not qr.calls


@pytest.fixture
def qr_web(qr):
    app = Flask(__name__, template_folder='../templates', static_folder='../static')
    app.config.update(TESTING=True, SECRET_KEY='offline-qr-browser-test', SESSION_COOKIE_SECURE=False)
    app.register_blueprint(create_blueprint(lambda: {'gate_qr': qr.svc, 'auth': qr.base.auth}))
    @app.context_processor
    def context():
        session.setdefault('csrf_token', 'offline-form-token')
        return {'csrf_token': lambda: session['csrf_token']}
    @app.before_request
    def csrf():
        if request.method == 'POST' and request.headers.get('X-CSRF-Token') != session.get('csrf_token'):
            abort(403)
    return SimpleNamespace(app=app, client=app.test_client(), qr=qr)


def test_web_cookie_csrf_scope_images_and_fixed_gate_payload(qr_web):
    web = qr_web; client = web.client; qr = web.qr; page = '/gate/' + qr.raw
    html = client.get(page)
    assert html.status_code == 200 and 'header-signin' not in html.text
    assert '<a class="brand"' not in html.text
    assert client.post(page + '/code', json={'phone': PHONE}).status_code == 403
    headers = {'X-CSRF-Token': 'offline-form-token'}
    challenge = client.post(page + '/code', json={'phone': PHONE}, headers=headers).json['challenge_id']
    digits = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    response = client.post(page + '/verify', json={'challenge_id': challenge, 'code': digits}, headers=headers)
    cookie = response.headers.get('Set-Cookie')
    assert response.json['state'] == 'active' and 'HttpOnly' in cookie and 'SameSite=Lax' in cookie and 'Max-Age=2592000' in cookie
    assert client.post(page + '/open', json={'request_id': 'request-0000000007', 'phone': '+15550199999'}, headers=headers).status_code == 400
    assert not qr.calls
    assert client.post(page + '/open', json={'request_id': 'request-0000000008'}, headers=headers).status_code == 200
    route = '/admin/api/branches/11/gates/' + qr.gate.stable_id + '/qr'
    assert client.get(route).status_code == 401
    with client.session_transaction() as session_data:
        session_data['admin_logged_in'] = True
        session_data['admin_username'] = 'north'
        with web.app.app_context():
            session_data['admin_auth_version'] = qr.base.auth._session_fingerprint(qr.base.auth.get_admin('north'))
    assert client.get(route).status_code == 200
    assert client.get(route + '.svg').mimetype == 'image/svg+xml'
    png = client.get(route + '.png?download=1')
    assert png.data.startswith(b'\x89PNG') and 'attachment' in png.headers['Content-Disposition']
    assert client.get('/admin/api/branches/12/gates/' + qr.gate.stable_id + '/qr').status_code == 403
    assert client.post(page + '/forget', json={}, headers=headers).status_code == 200
    assert client.post(page + '/state', json={}, headers=headers).json['state'] == 'phone_required'


def test_unremembered_cookie_is_session_only_with_server_expiry(qr_web):
    web = qr_web; client = web.client; qr = web.qr; page = '/gate/' + qr.raw
    client.get(page)
    headers = {'X-CSRF-Token': 'offline-form-token'}
    challenge = client.post(page + '/code', json={'phone': PHONE}, headers=headers).json['challenge_id']
    digits = re.search(r'\b\d{6}\b', qr.base.sent[-1][2]).group()
    response = client.post(page + '/verify', json={'challenge_id': challenge, 'code': digits, 'remember': False}, headers=headers)
    cookie = next(value for value in response.headers.getlist('Set-Cookie') if value.startswith('gatebot_qr_'))
    assert 'Max-Age' not in cookie and 'Expires' not in cookie
    assert 'HttpOnly' in cookie and 'SameSite=Lax' in cookie
    assert response.json['verified'] and response.json['state'] == 'active'
    qr.base.clock[0] += SESSION_DEVICE_SECONDS + 1
    assert client.post(page + '/state', json={}, headers=headers).json['state'] == 'phone_required'


def test_temporary_client_stays_verified_without_preferences_link(qr):
    device = verify(qr)
    with qr.base.links.store.transaction() as links:
        links['example-client']['is_temporary'] = True
    state = qr.svc.state(qr.raw, device)
    assert state['verified'] and state['state'] == 'active' and state['is_temporary']
    assert state['preferences_url'] is None
    assert qr.svc.open(qr.raw, device, 'request-temp-00000001')['status'] == 'success'


def shared_gate(qr):
    qr.base.branches.update_settings('12',{'buttons':[{'type':'gate','label':'Second entry','phone':qr.gate.phone.lstrip('+')}]})
    other=qr.base.branches.get_branch('12').buttons[0]
    view=qr.svc.admin_view('owner','12',other.stable_id)
    assert view['shared'] and view['url'].endswith(qr.raw)
    assert qr.svc.admin_view('north','11',qr.gate.stable_id)['url']==view['url']
    return other


def test_shared_gate_single_pass_per_branch_rights_and_legacy_print(qr):
    other=shared_gate(qr)
    with pytest.raises(PermissionError):qr.svc.admin_view('north','11',qr.gate.stable_id,'rotate')
    device=verify(qr)
    assert qr.svc.state(qr.raw,device)['branch_id']=='11'
    with pytest.raises(PermissionError):qr.svc.open(qr.raw,device,'request-shared-0001','12')
    qr.svc.open(qr.raw,device,'request-shared-0001','11')
    assert qr.calls==[qr.gate.phone]
    assert not qr.svc.admin_view('north','11',qr.gate.stable_id,'revoke')['enabled']
    assert qr.svc.admin_view('owner','12',other.stable_id)['url'].endswith(qr.raw)
    assert qr.svc.state(qr.raw,device)['state']=='no_pass'
    qr.svc.admin_view('north','11',qr.gate.stable_id,'create')
    assert qr.svc.state(qr.raw,device)['state']=='active'
    qr.svc.admin_view('owner','12',other.stable_id,'rotate')
    with pytest.raises(GateQRUnavailable):qr.svc.state(qr.raw,device)


def test_two_printed_codes_and_original_browser_survive_sharing(qr):
    from physical_gates import physical_gate_phone
    mobile='9'+'0'*8+'1'
    assert {physical_gate_phone(SimpleNamespace(type='gate',phone=value)) for value in ('+7'+mobile,'8'+mobile,mobile)}=={'+7'+mobile}
    original_device=verify(qr)
    qr.base.branches.update_settings(12,{'buttons':[{'type':'gate','label':'Other','phone':'+15550200005'}]})
    other=qr.base.branches.get_branch(12).buttons[0]
    alias=qr.svc.admin_view('owner','12',other.stable_id,'create')['url'].rsplit('/',1)[1]
    qr.base.branches.update_settings(12,{'buttons':[{'type':'gate','label':'Other','phone':qr.gate.phone,'stable_id':other.stable_id}]})
    existing={'gatebot_qr_11':original_device}
    for raw in (qr.raw,alias):
        _,remembered=qr.svc.browser_credentials(raw,existing)
        assert qr.svc.state(raw,remembered)['branch_id']=='11'
    qr.base.branches.update_settings(12,{'buttons':[{'type':'gate','label':'Moved','phone':'+15550200006','stable_id':other.stable_id}]})
    assert qr.svc.admin_view('owner',12,other.stable_id)['url'].rsplit('/',1)[1] not in (qr.raw,alias)
    assert qr.svc.state(alias,original_device)['branch_id']=='11'
    new=qr.svc.admin_view('owner',11,qr.gate.stable_id,'rotate')['url'].rsplit('/',1)[1]
    for raw in (qr.raw,alias):
        with pytest.raises(GateQRUnavailable):qr.svc.state(raw,original_device)
    qr.svc.forget_device(new,original_device,existing)
    assert qr.svc.state(new,original_device)['state']=='phone_required'


def test_shared_gate_requires_verified_choice_and_rechecks_revocation(qr_web):
    qr=qr_web.qr
    shared_gate(qr)
    added=qr.base.links.create_link({'branch_id':12,'user_name':'Private client','phone':PHONE})
    qr.base.links.toggle_user_access(added,True)
    device=verify(qr)
    public=qr.svc.state(qr.raw)
    assert public['state']=='phone_required' and 'branches' not in public and 'North' not in str(public)
    state=qr.svc.state(qr.raw,device)
    assert state['branches']==[{'id':'11','name':'North'},{'id':'12','name':'South'}]
    assert 'Private client' not in str(state)
    with pytest.raises(PermissionError):qr.svc.open(qr.raw,device,'request-multi-0001')
    with pytest.raises(PermissionError):qr.svc.open(qr.raw,device,'request-multi-0001','77')
    client=qr_web.client
    client.set_cookie(qr.svc.browser_credentials(qr.raw,{})[0],device)
    prefix='/gate/'+qr.raw
    assert client.get(prefix+'?branch=12').status_code==200
    headers={'X-CSRF-Token':'offline-form-token'}
    assert client.post(prefix+'/state?branch=12',headers=headers,json={}).json['preferences_url']=='/preferences/'+added
    assert client.post(prefix+'/open?branch=12',headers=headers,json={'request_id':'request-multi-0002'}).status_code==200
    qr.base.links.update_user(added,{'phone':'+15550177777'})
    qr.base.links.update_user(added,{'phone':PHONE})
    assert qr.svc.state(qr.raw,device)['branch_id']=='11'
    with pytest.raises(PermissionError):qr.svc.open(qr.raw,device,'request-multi-0003','12')
    qr.base.links.toggle_user_access('example-client',False)
    assert qr.svc.state(qr.raw,device)['state']=='choose_branch'
    assert qr.svc.state(qr.raw,device,'12')['state']=='no_pass'
    assert 'preferences_url' not in qr.svc.state(qr.raw,device,'12')
    qr.svc.forget_device(qr.raw,device)
    assert qr.svc.state(qr.raw,device)['state']=='phone_required'


def test_shared_code_endpoint_requires_membership_before_sending(qr_web):
    qr, client = qr_web.qr, qr_web.client
    shared_gate(qr)
    page = '/gate/' + qr.raw
    assert client.get(page).status_code == 200
    headers = {'X-CSRF-Token':'offline-form-token'}
    phone = '+15550177777'
    def request_code(number=phone):
        response = client.post(page + '/code', json={'phone':number}, headers=headers)
        assert response.status_code == 200
        return response.json

    assert request_code()['state'] == 'not_found'
    qr.base.branches.add_branch({'branch_id':13,'name':'Unrelated','buttons':[]})
    qr.base.links.create_link({'branch_id':13,'user_name':'Elsewhere','phone':phone})
    assert request_code()['state'] == 'not_found'
    qr.base.links.create_link({'branch_id':12,'user_name':'South only','phone':phone})
    # An ordinary admin opting out excludes only their branch from the shared QR.
    qr.svc.admin_view('north','11',qr.gate.stable_id,'revoke')
    assert request_code(PHONE)['state']=='not_found'
    with qr.base.product.connect() as db:
        assert not db.execute('SELECT 1 FROM gate_qr_challenges').fetchone()
        assert not db.execute('SELECT 1 FROM identity_otp').fetchone()
    assert not qr.base.sent
    assert request_code()['state']=='code_required' and len(qr.base.sent)==1


def test_shared_gate_known_number_without_pass_can_choose_after_proof(qr):
    shared_gate(qr)
    qr.base.links.toggle_user_access('example-client',False)
    challenge=qr.svc.request_code(qr.raw,PHONE,'visitor')
    assert challenge['state']=='code_required' and 'branches' not in challenge
    code=re.search(r'\b\d{6}\b',qr.base.sent[-1][2]).group()
    device=qr.svc.verify_code(qr.raw,'visitor',challenge['challenge_id'],code,remember=False)
    assert qr.svc.state(qr.raw,device)['branches']==[{'id':'11','name':'North'},{'id':'12','name':'South'}]
    for branch in ('11','12'):
        assert qr.svc.state(qr.raw,device,branch)['state']=='no_pass'
        with pytest.raises(PermissionError):qr.svc.open(qr.raw,device,'request-visitor-0001',branch)
    qr.base.clock[0]+=SESSION_DEVICE_SECONDS+1
    assert qr.svc.state(qr.raw,device)['state']=='phone_required' and not qr.calls


def test_shared_code_cannot_confirm_after_last_local_card_was_removed(qr):
    shared_gate(qr)
    challenge=qr.svc.request_code(qr.raw,PHONE,'browser')['challenge_id']
    code=re.search(r'\b\d{6}\b',qr.base.sent[-1][2]).group()
    qr.base.links.delete_link('example-client')
    with pytest.raises(ValueError):
        qr.svc.verify_code(qr.raw,'browser',challenge,code)
    with qr.base.product.connect() as db:
        assert not db.execute('SELECT 1 FROM physical_qr_sessions').fetchone()


def test_shared_verification_uses_only_system_sms_and_no_tenant_quota(qr,monkeypatch):
    from unittest.mock import Mock
    from product_notifications import ProductNotifications
    from storage import config
    from telephony_store import TelephonyStore
    import sim800c

    shared_gate(qr)
    tenant_channel=Mock(return_value={'channel':'chatpush'})
    monkeypatch.setattr('gate_qr_service.qr_settings',tenant_channel)
    journal=TelephonyStore(qr.base.path/'offline-telephony.json')
    queue=SimpleNamespace(dry_run=False,journal=journal,add_manual=Mock(return_value={'status':'success','delivery':'queued'}))
    monkeypatch.setattr(sim800c,'_get_queue',lambda:queue)
    monkeypatch.setattr(config,'OUTBOUND_ENABLED',True)
    notifications=ProductNotifications(qr.base.service,qr.base.links,qr.base.branches,qr.base.billing,pwa=SimpleNamespace())
    qr.base.service.sender=notifications.send
    req=qr.svc.request_code(qr.raw,PHONE,'browser')
    assert req['ready'] and req['channel']=='sms'
    tenant_channel.assert_not_called()
    queue.add_manual.assert_called_once()
    args,kwargs=queue.add_manual.call_args
    assert args==('sms',PHONE) and kwargs['branch_id'] is None and kwargs['sensitive'] and kwargs['before_submit']()
    record=next(iter(journal.snapshot()['records'].values()))
    assert record.get('branch_id') is None and record['phone']==PHONE
    with qr.base.product.connect() as db:
        for table in ('sms_quota_ledger','sms_billing_commands','client_direct_notices'):
            assert not db.execute('SELECT 1 FROM '+table).fetchone()
        assert db.execute('SELECT branch_id FROM gate_qr_challenges WHERE challenge_id=?',(req['challenge_id'],)).fetchone()[0]==''
    code=re.search(r'\b\d{6}\b',record['text']).group()
    device=qr.svc.verify_code(qr.raw,'browser',req['challenge_id'],code)
    assert qr.svc.state(qr.raw,device)['branch_id']=='11'


@pytest.mark.parametrize('former_shared_build',[False,True])
def test_tenant_code_cannot_be_used_on_shared_gate(qr,monkeypatch,former_shared_build):
    monkeypatch.setattr('gate_qr_service.qr_settings',lambda *args:{'channel':'chatpush'})
    req=qr.svc.request_code(qr.raw,PHONE,'browser')
    channel,target,message,context=qr.base.sent[-1]
    assert channel=='chatpush' and context['branch_id']=='11' and target==PHONE
    code=re.search(r'\b\d{6}\b',message).group()
    if former_shared_build:
        # The initial shared-gate implementation used tenant OTP with an empty client_token.
        with qr.base.product.connect() as db:
            db.execute('UPDATE gate_qr_challenges SET client_token="" WHERE challenge_id=?',(req['challenge_id'],))
    shared_gate(qr)
    assert not qr.svc.challenge_status(qr.raw,'browser')['ready']
    with pytest.raises(ValueError):qr.svc.verify_code(qr.raw,'browser',req['challenge_id'],code)
    with qr.base.product.connect() as db:
        assert db.execute('SELECT state FROM identity_otp WHERE id=?',(req['challenge_id'],)).fetchone()[0]=='superseded'
        assert not db.execute('SELECT 1 FROM gate_qr_devices').fetchone()
        assert not db.execute('SELECT 1 FROM physical_qr_sessions').fetchone()


def test_previous_tenant_device_cannot_inspect_other_memberships_or_upgrade(qr,monkeypatch):
    monkeypatch.setattr('gate_qr_service.qr_settings',lambda *args:{'channel':'chatpush'})
    tenant_device=verify(qr)
    other=qr.base.links.create_link({'branch_id':12,'user_name':'Private','phone':PHONE})
    qr.base.links.toggle_user_access(other,True)
    shared_gate(qr)
    with monkeypatch.context() as m:
        def forbidden_lookup(*args):
            pytest.fail('Tenant verification must not inspect other branches by phone')
        m.setattr(qr.base.links,'get_users_by_phone',forbidden_lookup)
        narrow=qr.svc.state(qr.raw,tenant_device)
        assert narrow['branch_id']=='11' and narrow['verify_for_others'] and 'branches' not in narrow
        assert qr.svc.state(qr.raw,tenant_device,'12')['state']=='phone_required'
        with pytest.raises(PermissionError):qr.svc.open(qr.raw,tenant_device,'request-scope-0001','12')
    # A session created by the previous, tenant-delivered shared challenge is untrusted.
    with qr.base.product.connect() as db:
        db.execute('INSERT INTO physical_qr_sessions VALUES(?,?,?,?)',(qr.base.service._hash('previous-shared-cookie'),qr.gate.phone,PHONE,qr.base.clock[0]+60))
    assert qr.svc.state(qr.raw,'previous-shared-cookie')['state']=='phone_required'
    qr.base.clock[0]+=61
    trusted=verify(qr)
    assert qr.base.sent[-1][0]=='sms' and qr.base.sent[-1][3]['branch_id'] is None
    assert len(qr.svc.state(qr.raw,trusted)['branches'])==2
