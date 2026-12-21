"""Integration tokens and authenticated, server-to-server API. No access via cookies."""
from datetime import datetime, timezone
import hashlib
import math
import re
import secrets
import uuid

from flask import Blueprint, abort, g, jsonify, render_template, request, session

from client_feedback import list_reviews
from identity_service import valid_phone
from messenger_service import phone_service
from qr_delivery import settings as qr_settings
from storage.sql_documents import read_document


SCOPES = {
    'reviews': 'Чтение отзывов',
    'client_lookup': 'Проверка телефона и имени клиента в филиале',
    'call_verification': 'Подтверждение номера входящим звонком',
    'system_sms': 'Системные SMS',
    'branch_sms': 'SMS за счёт филиала',
    'branch_chatpush': 'Коды через сервис рассылки филиала',
    'branch_yclients': 'Коды через YCLIENTS филиала',
}
BRANCH_SCOPES = {
    'client_lookup': SCOPES['client_lookup'],
    'messages_send': 'Отправка сообщений через подключённый сервис рассылки по номеру телефона',
}


def prepare(db):
    db.execute("""CREATE TABLE IF NOT EXISTS service_api_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, digest TEXT UNIQUE NOT NULL, scopes TEXT NOT NULL,
        rate_limit INTEGER NOT NULL, created REAL NOT NULL, requests INTEGER NOT NULL DEFAULT 0, last_used REAL,
        branch_id TEXT, yc_lookup INTEGER NOT NULL DEFAULT 0)""")
    columns = {row[1] for row in db.execute('PRAGMA table_info(service_api_tokens)')}
    if 'branch_id' not in columns:
        db.execute('ALTER TABLE service_api_tokens ADD COLUMN branch_id TEXT')
    if 'yc_lookup' not in columns:
        db.execute('ALTER TABLE service_api_tokens ADD COLUMN yc_lookup INTEGER NOT NULL DEFAULT 0')
    db.execute('CREATE INDEX IF NOT EXISTS service_api_branch ON service_api_tokens(branch_id)')
    db.execute("""CREATE TABLE IF NOT EXISTS service_api_requests (
        token_id INTEGER NOT NULL REFERENCES service_api_tokens(id) ON DELETE CASCADE, at REAL NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS service_api_token_rate ON service_api_requests(token_id,at)')
    db.execute('CREATE INDEX IF NOT EXISTS service_api_rate_cleanup ON service_api_requests(at)')
    db.execute('CREATE TABLE IF NOT EXISTS service_code_attempts(phone_hash TEXT NOT NULL,at REAL NOT NULL)')
    db.execute('CREATE INDEX IF NOT EXISTS service_code_rate ON service_code_attempts(phone_hash,at)')
    db.execute('CREATE INDEX IF NOT EXISTS service_code_cleanup ON service_code_attempts(at)')


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None


def failure(code, status, wait=None):
    g.api_failure = code
    response = jsonify(error=code)
    response.status_code = status
    if wait:
        response.headers['Retry-After'] = str(wait)
    if status == 401:
        response.headers['WWW-Authenticate'] = 'Bearer realm="GateBot"'
    return response


def authorize(identity, scope, *, branch_key=False):
    match = re.fullmatch(r'Bearer (gbt_[A-Za-z0-9_-]{43})', request.headers.get('Authorization', ''), re.ASCII | re.IGNORECASE)
    if not match:
        return failure('invalid_token', 401)
    digest = hashlib.sha256(match[1].encode('ascii')).hexdigest()
    now = identity.clock()
    with identity.product.connect() as db:
        prepare(db)
        token = db.execute('SELECT * FROM service_api_tokens WHERE digest=?', (digest,)).fetchone()
        if not token:
            return failure('invalid_token', 401)
        g.api_token_id = token['id']
        g.api_branch_id = token['branch_id']
        db.execute('UPDATE service_api_tokens SET requests=requests+1,last_used=? WHERE id=?', (now, token['id']))
        db.execute('DELETE FROM service_api_requests WHERE at<=?', (now-60,))
        count, first = db.execute('SELECT COUNT(*),MIN(at) FROM service_api_requests WHERE token_id=?', (token['id'],)).fetchone()
        if count >= token['rate_limit']:
            return failure('rate_limited', 429, max(1, math.ceil(first + 60 - now)))
        db.execute('INSERT INTO service_api_requests VALUES(?,?)', (token['id'], now))
        if (token['branch_id'] is not None) != branch_key or scope not in token['scopes'].split(','):
            return failure('insufficient_scope', 403)
        g.service_token_id = token['id']
        g.service_branch = token['branch_id']
    return None


def current_token(db, branch_id):
    """Recheck the issuing account in the same snapshot used for the operation."""
    return db.execute('SELECT yc_lookup FROM service_api_tokens WHERE id=? AND branch_id IS ?',
                      (g.service_token_id, branch_id)).fetchone()


def crm_connected(directory, db, branch_id, branch):
    return branch.get('yclients_enabled', True) and directory._availability(db, branch_id)['ready']


def local_match(identity, db, branch_id, phone):
    from phone_people import card_phone
    from storage.client_roles import directory_role
    cards = {key: card for key, card in read_document(db, 'links.json').items()
             if str(card.get('branch_id')) == branch_id and card_phone(card) == phone}
    if not cards:
        return None, False
    admins = identity._client_admin_states(db, cards)
    def rank(key):
        role = directory_role(cards[key], admins[key])
        return (role not in ('employee', 'admin'), role == 'guest', not cards[key].get('user_name'))
    key = min(cards, key=rank)
    client, guest, _ = rank(key)
    return {'found': True, 'name': cards[key].get('user_name') or '',
            'role': 'Клиент' if client else 'Сотрудник'}, guest


def combined_match(directory, branch_id, phone, local, guest):
    # Staff wins over a regular appointment card. Never expose CRM IDs or
    # guess a name for two different CRM records sharing the same number.
    staff = [row for row in directory.staff_for_branch(branch_id) if row['phone'] == phone]
    if staff:
        name = local and not guest and local['name']
        if not name and len(staff) != 1:
            return failure('client_ambiguous', 409)
        return jsonify(found=True, name=name or staff[0]['name'], role='Сотрудник')
    if local and not guest and local['name']:
        return jsonify(local)
    clients = [row for row in directory.find_clients_by_phone(branch_id, phone) if row['phone'] == phone]
    if len(clients) > 1:
        return failure('client_ambiguous', 409)
    return (jsonify(found=True, name=clients[0]['name'], role='Клиент') if clients
            else jsonify(local or {'found': False}))


def claim_phone(identity, phone):
    now = identity.clock()
    with identity.product.connect() as db:
        db.execute('DELETE FROM service_code_attempts WHERE at<=?', (now-3600,))
        phone_hash = identity._hash('service-api-phone:' + phone)
        count, first, last = db.execute('SELECT COUNT(*),MIN(at),MAX(at) FROM service_code_attempts WHERE phone_hash=?',
                                        (phone_hash,)).fetchone()
        if count >= 10:
            return max(1, math.ceil(first + 3600 - now))
        if last is not None and last > now-60:
            return max(1, math.ceil(last + 60 - now))
        db.execute('INSERT INTO service_code_attempts VALUES(?,?)', (phone_hash, now))
        return 0


def send_yclients_code(identity, branches, branch, phone, text):
    """Resolve the complete phone in the issuing branch before using its delivery credentials."""
    from storage import config
    from yclients_client_sync import YClientsClientSync
    from yclients_delivery import YClientsDelivery
    directory = YClientsClientSync(identity, branches)
    with identity.product.connect() as db:
        if not directory._availability(db, branch)['ready']:
            return {'status': 'failed', 'code': 'yclients_not_connected'}
    try:
        matches = directory.crm.find_clients_by_phone(branch, phone)
    except Exception:
        return {'status': 'failed', 'code': 'directory_unavailable'}
    if not matches:
        return {'status': 'failed', 'code': 'client_not_found'}
    if len(matches) != 1 or matches[0]['phone'] != phone:
        return {'status': 'failed', 'code': 'client_ambiguous'}
    with identity.product.connect() as db:
        if not directory._availability(db, branch)['ready']:
            return {'status': 'failed', 'code': 'yclients_not_connected'}
        credentials = identity.integration_credentials(branch, 'yclients')
    return YClientsDelivery().send(branch, matches[0]['id'], text,
        {**credentials, 'partner_token': credentials.get('partner_token') or config.YC_PARTNER_TOKEN})


def create_blueprint(provider):
    bp = Blueprint('service_api', __name__)

    def owner():
        services = provider()
        actor = services['auth'].get_current_admin()
        if not actor or not actor.get('is_super'):
            abort(403)
        return services['service']

    def branch_scope(services, db):
        actor = services['auth'].get_current_admin()
        if not actor:
            abort(401)
        branch_id = request.args.get('branch_id', str(actor.get('branch_id') or ''))
        try:
            services['service']._scope(db, session['admin_username'], branch_id)
        except PermissionError:
            abort(403)
        except ValueError:
            abort(404)
        return branch_id

    @bp.get('/admin/branch-api', defaults={'scoped': True})
    @bp.get('/admin/service-api', defaults={'scoped': False})
    def manage(scoped):
        services = provider()
        identity = services['service'] if scoped else owner()
        actor = services['auth'].get_current_admin()
        if not actor:
            abort(401)
        branches, branch_id, connected, branch_name = {}, None, False, None
        scopes = BRANCH_SCOPES if scoped else SCOPES
        with identity.product.connect() as db:
            prepare(db)
            if scoped:
                if actor.get('is_super'):
                    branches = {k: v['name'] for k, v in read_document(db, 'branches.json').items()}
                    if not request.args.get('branch_id'):
                        return render_template('admin/api-branches.html', admin_page=True, is_super=True, branches=branches)
                branch_id = branch_scope(services, db)
                branch = read_document(db, 'branches.json')[branch_id]
                branch_name = branch.get('name')
                connected = crm_connected(services['yclients_client_sync'], db, branch_id, branch)
            tokens = [dict(row) for row in db.execute(
                'SELECT id,name,scopes,rate_limit,created,requests,last_used,yc_lookup FROM service_api_tokens WHERE branch_id IS ? ORDER BY id DESC',
                (branch_id,))]
        for token in tokens:
            token['permissions'] = [scopes[scope] for scope in token['scopes'].split(',') if scope in scopes]
            token['last_used'] = iso(token['last_used'])
        return render_template('admin/service-api.html', admin_page=True, is_super=actor['is_super'], tokens=tokens,
                               personal_tokens=[] if scoped else identity.people.token_list(), scopes=scopes,
                               branch_id=branch_id, admin_branch_name=branch_name, crm_connected=connected)

    @bp.get('/admin/service-api/guide')
    def guide():
        owner()
        return render_template('admin/service-api-guide.html', admin_page=True, is_super=True, scopes=SCOPES)

    @bp.post('/admin/api/personal-tokens')
    def issue_personal():
        from identity_service import valid_phone
        people = owner().people
        body = request.get_json(silent=True)
        try:
            phone = valid_phone(body.get('phone') if isinstance(body,dict) else None)
            token = people.issue_personal_token(phone)
        except ValueError as error:
            return jsonify(message=str(error)),400
        return jsonify(token=token),201

    @bp.post('/admin/api/branch-tokens', defaults={'scoped': True})
    @bp.post('/admin/api/service-tokens', defaults={'scoped': False})
    def issue(scoped):
        services = provider()
        identity = services['service'] if scoped else owner()
        allowed = BRANCH_SCOPES if scoped else SCOPES
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) - {'name','scopes','rate_limit','yc_lookup'}:
            return failure('invalid_token_settings', 400)
        name, scopes, limit = body.get('name'), body.get('scopes'), body.get('rate_limit', 30)
        yc_lookup = body.get('yc_lookup', False)
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 100
                or not isinstance(scopes, list) or not 1 <= len(scopes) <= len(allowed)
                or not all(isinstance(scope, str) and scope in allowed for scope in scopes)
                or type(yc_lookup) is not bool or yc_lookup and (not scoped or 'client_lookup' not in scopes)
                or type(limit) is not int or not 1 <= limit <= 600):
            return failure('invalid_token_settings', 400)
        raw = 'gbt_' + secrets.token_urlsafe(32)
        with identity.product.connect() as db:
            branch_id = branch_scope(services, db) if scoped else None
            if yc_lookup and not crm_connected(services['yclients_client_sync'], db, branch_id,
                                               read_document(db, 'branches.json')[branch_id]):
                return failure('yclients_not_connected', 409)
            prepare(db)
            token_id = db.execute('INSERT INTO service_api_tokens(name,digest,scopes,rate_limit,created,branch_id,yc_lookup) VALUES(?,?,?,?,?,?,?)',
                       (name.strip(), hashlib.sha256(raw.encode('ascii')).hexdigest(),
                        ','.join(sorted(set(scopes))), limit, identity.clock(), branch_id, yc_lookup)).lastrowid
        return jsonify(id=token_id, token=raw), 201

    @bp.delete('/admin/api/branch-tokens/<int:token_id>', defaults={'scoped': True})
    @bp.delete('/admin/api/service-tokens/<int:token_id>', defaults={'scoped': False})
    def revoke(token_id, scoped):
        services = provider()
        identity = services['service'] if scoped else owner()
        with identity.product.connect() as db:
            branch_id = branch_scope(services, db) if scoped else None
            prepare(db)
            db.execute('DELETE FROM service_api_tokens WHERE id=? AND branch_id IS ?', (token_id, branch_id))
        return '', 204

    @bp.patch('/admin/api/branch-tokens/<int:token_id>')
    def update_lookup(token_id):
        services = provider()
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {'yc_lookup'} or type(body['yc_lookup']) is not bool:
            return failure('invalid_token_settings', 400)
        with services['service'].product.connect() as db:
            branch_id = branch_scope(services, db)
            prepare(db)
            token = db.execute('SELECT scopes FROM service_api_tokens WHERE id=? AND branch_id=?',
                               (token_id, branch_id)).fetchone()
            if not token or 'client_lookup' not in token['scopes'].split(','):
                return failure('token_not_found', 404)
            if body['yc_lookup'] and not crm_connected(services['yclients_client_sync'], db, branch_id,
                                                      read_document(db, 'branches.json')[branch_id]):
                return failure('yclients_not_connected', 409)
            db.execute('UPDATE service_api_tokens SET yc_lookup=? WHERE id=? AND branch_id=?',
                       (body['yc_lookup'], token_id, branch_id))
        return '', 204

    @bp.route('/admin/api/branches/<int:branch_id>/qr-delivery', methods=['GET', 'POST'])
    def qr_channel(branch_id):
        services = provider()
        actor = services['auth'].get_current_admin()
        if not actor:
            abort(401)
        identity = services['service']
        with identity.product.connect() as db:
            try:
                identity._scope(db, session['admin_username'], str(branch_id))
                channel = None
                if request.method == 'POST':
                    body = request.get_json(silent=True)
                    if not isinstance(body, dict) or body.get('channel') not in ('sms', 'chatpush'):
                        raise ValueError('Выберите канал отправки кодов')
                    channel = body['channel']
                return jsonify(qr_settings(identity, db, branch_id, channel))
            except PermissionError:
                abort(403)
            except ValueError as error:
                return jsonify(message=str(error)), 400

    @bp.get('/api/v1/reviews')
    def reviews():
        identity = provider()['service']
        denied = authorize(identity, 'reviews')
        if denied is not None:
            return denied
        with identity.product.connect() as db:
            rows = list_reviews(db)
        return jsonify([{**row, 'created': iso(row['created'])} for row in rows])

    @bp.post('/api/v1/clients/lookup', defaults={'branch_id': None})
    @bp.post('/api/v1/branches/<int:branch_id>/clients/lookup')
    def lookup_client(branch_id):
        services = provider()
        identity = services['service']
        denied = authorize(identity, 'client_lookup', branch_key=branch_id is None)
        if denied is not None:
            return denied
        branch_id = g.service_branch or str(branch_id)
        body = request.get_json(silent=True)
        if request.args or not isinstance(body, dict) or set(body) != {'phone'}:
            return failure('invalid_request', 400)
        try:
            phone = valid_phone(body['phone'])
        except ValueError:
            return failure('invalid_phone', 400)
        with identity.product.connect() as db:
            token = current_token(db, g.service_branch)
            if not token:
                return failure('invalid_token', 401)
            branch = read_document(db, 'branches.json').get(branch_id)
            if not branch or branch.get('enabled', True) is False:
                return failure('branch_unavailable', 404)
            local, guest = local_match(identity, db, branch_id, phone)
            if not token['yc_lookup'] or local and local['role'] == 'Сотрудник':
                return jsonify(local or {'found': False})
            directory = services['yclients_client_sync']
            if not crm_connected(directory, db, branch_id, branch):
                return jsonify(local or {'found': False})
        # Never hold a SQLite transaction while the external directory responds.
        from yclients_api import YClientsError
        try:
            result = combined_match(directory.crm, branch_id, phone, local, guest)
        except YClientsError:
            return failure('directory_unavailable', 503)
        with identity.product.connect() as db:
            current = read_document(db, 'branches.json').get(branch_id)
            if not current or current.get('enabled', True) is False:
                return failure('branch_unavailable', 404)
            if not db.execute('SELECT 1 FROM service_api_tokens WHERE id=? AND branch_id=? AND yc_lookup=1',
                              (g.service_token_id, branch_id)).fetchone() or not crm_connected(directory, db, branch_id, current):
                return failure('directory_unavailable', 503)
        return result

    @bp.post('/api/v1/calls/verify')
    def verify_call():
        from call_verification import CallError
        services = provider()
        denied = authorize(services['service'], 'call_verification')
        if denied is not None:
            return denied
        try:
            result = services['call_verification'].create(g.service_token_id, request.get_json(silent=True))
            g.verification_id = result['request_id']
            return jsonify(result), 202
        except CallError as error:
            return failure(error.code, error.status, error.wait)

    @bp.post('/api/v1/messages', defaults={'code': False})
    @bp.post('/api/v1/codes', defaults={'code': True})
    def branch_delivery(code):
        identity = provider()['service']
        denied = authorize(identity, 'messages_send', branch_key=True)
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        fields = {'phone', 'template'} if code else {'phone', 'text'}
        if request.args or not isinstance(body, dict) or 'phone' not in body or set(body) - fields:
            return failure('invalid_request', 400)
        try:
            phone = valid_phone(body['phone'])
        except ValueError:
            return failure('invalid_phone', 400)
        branch = g.service_branch
        with identity.product.connect() as db:
            if not current_token(db, branch):
                return failure('invalid_token', 401)
            record = read_document(db, 'branches.json').get(branch)
            if not record or record.get('enabled', True) is False:
                return failure('branch_unavailable', 404)
            channel = phone_service(identity, branch, record)
            if not channel:
                return failure('delivery_not_connected', 409)
            if not record.get('client_notifications_enabled', True):
                return failure('outbound_disabled', 409)
        if code:
            return deliver_code(identity, channel, branch, phone, body, record['name'])
        text = body.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 3500 or '\0' in text:
            return failure('invalid_message', 400)
        wait = claim_phone(identity, phone)
        if wait:
            return failure('phone_rate_limited', 429, wait)
        result = identity._send(channel, phone, text, {'purpose': 'api_message', 'event': 'api_message',
                                'branch_id': branch, 'idempotency_key': uuid.uuid4().hex})
        return delivery_response(result, {'status': 'accepted'})

    @bp.post('/api/v1/codes/sms', defaults={'branch_id': None, 'channel': 'sms'})
    @bp.post('/api/v1/branches/<int:branch_id>/codes/<channel>')
    def send_code(branch_id, channel):
        identity = provider()['service']
        if channel not in ('sms', 'chatpush', 'yclients'):
            return failure('unknown_channel', 404)
        scope = ('system_' if branch_id is None else 'branch_') + channel
        denied = authorize(identity, scope)
        if denied is not None:
            return denied
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or 'phone' not in body or set(body) - {'phone','template'}:
            return failure('invalid_request', 400)
        try:
            phone = valid_phone(body['phone'])
        except ValueError:
            return failure('invalid_phone', 400)
        branch = str(branch_id) if branch_id is not None else None
        if branch is not None:
            with identity.product.connect() as db:
                record = read_document(db, 'branches.json').get(branch)
                if not record or record.get('enabled', True) is False:
                    return failure('branch_unavailable', 404)
                if channel == 'chatpush' and not qr_settings(identity, db, branch)['available']:
                    return failure('chatpush_not_connected', 409)
                if channel == 'yclients' and record.get('yclients_enabled', True) is False:
                    return failure('yclients_not_connected', 409)
        return deliver_code(identity, channel, branch, phone, body, record['name'] if branch else 'GateBot')

    def deliver_code(identity, channel, branch, phone, body, name):
        from message_templates import api_code_message
        code = f'{secrets.randbelow(1000000):06d}'
        try:
            text = api_code_message(code, body.get('template', ''), name)
        except ValueError:
            return failure('invalid_template', 400)
        wait = claim_phone(identity, phone)
        if wait:
            return failure('phone_rate_limited', 429, wait)
        result = identity._send(channel, phone, text, {
            'purpose': 'otp', 'event': 'api_verification_code', 'branch_id': branch,
            'idempotency_key': uuid.uuid4().hex})
        return delivery_response(result, code)

    def delivery_response(result, success):
        if (result.get('status') in {'queued', 'accepted', 'network_accepted', 'sent', 'success'}
                and result.get('delivery') not in {'simulated', 'dry_run', 'stub'}):
            return jsonify(success)
        reason = result.get('code')
        if reason in {'client_not_found', 'client_ambiguous', 'yclients_not_connected', 'sms_quota_exhausted',
                      'subscription_expired', 'subscription_disabled', 'subscription_blocked',
                      'subscription_pending', 'subscription_cancelled', 'subscription_suspended'}:
            return failure(reason, 404 if reason == 'client_not_found' else 409)
        return failure('delivery_unavailable' if result.get('status') != 'unknown' else 'delivery_unknown', 503)

    return bp
