"""Signed Telegram/MAX launches. The embedded UI never depends on third-party cookies."""
import hashlib
import hmac
import json
import re
from urllib.parse import parse_qsl

from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
import legal_documents as legal
from person_bot_auth import DISPLAY, PLATFORMS, bot_url, digest
from storage import config


def _bot_token(platform):
    if platform not in PLATFORMS:
        raise ValueError('Неизвестный бот.')
    token = config.MAX_BOT_TOKEN if platform == 'max' else config.BOT_TOKEN
    if not token:
        raise ValueError(f'Бот {DISPLAY[platform]} пока не настроен.')
    return token.encode()


def fresh(stamp, now, milliseconds=False):
    value = str(stamp)
    if not re.fullmatch('[0-9]{10}', value) and not (milliseconds and re.fullmatch('[0-9]{13}', value)):
        return False
    timestamp = int(value) / (1000 if len(value) == 13 else 1)
    return -30 <= now - timestamp <= 300


def signed_launch(platform, raw, now):
    error = 'Не удалось подтвердить вход. Откройте приложение из бота ещё раз.'
    if not isinstance(raw, str) or len(raw) > 16384:
        raise PermissionError(error)
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=50, errors='strict')
    except (ValueError, UnicodeError):
        raise PermissionError(error) from None
    parts = dict(pairs)
    if len(pairs) != len(parts) or any(not re.fullmatch('[A-Za-z0-9_]+', k) or '\n' in v or '\r' in v for k,v in pairs):
        raise PermissionError(error)
    signature = parts.pop('hash', '')
    data = '\n'.join(f'{k}={parts[k]}' for k in sorted(parts))
    secret = hmac.digest(b'WebAppData', _bot_token(platform), 'sha256')
    expected = hmac.new(secret, data.encode(), hashlib.sha256).hexdigest()
    if not re.fullmatch('[a-f0-9]{64}', signature) or not hmac.compare_digest(signature, expected) or not fresh(parts.get('auth_date'), now):
        raise PermissionError(error)
    try:
        user = json.loads(parts['user'])
        uid = user['id']
        if type(uid) is not int or not (0 < uid < 2**63) or user.get('is_bot'):
            raise ValueError
    except (KeyError, ValueError, TypeError, RecursionError):
        raise PermissionError(error) from None
    return str(uid), signature


def max_contact(data, user_id, now):
    phone, stamp, proof = data.get('phone'), data.get('authDate'), data.get('hash')
    if isinstance(phone, str) and re.fullmatch(r'\+?[1-9][0-9]{6,14}', phone) and fresh(stamp, now, milliseconds=True):
        digits = phone.lstrip('+')
        message = f'authDate={stamp}\nphone={digits}\nuserId={user_id}'.encode()
        expected = hmac.new(_bot_token('max'), message, hashlib.sha256).hexdigest()
        if isinstance(proof, str) and re.fullmatch('[a-f0-9]{64}', proof) and hmac.compare_digest(expected, proof):
            return '+' + digits
    raise PermissionError('MAX не подтвердил номер. Попробуйте ещё раз.')


def blueprint(provider):
    bp = Blueprint('mini_apps', __name__)

    @bp.errorhandler(ValueError)
    @bp.errorhandler(PermissionError)
    def invalid(error):
        code = 403 if isinstance(error, PermissionError) else 400
        if request.endpoint == 'mini_apps.portal':
            return render_template('person_bot.html', client_page=True, mode='error', error=str(error)), code
        return jsonify(message=str(error)), code

    @bp.get('/mini/<platform>', strict_slashes=False)
    def page(platform):
        if platform not in PLATFORMS:
            abort(404)
        return render_template('mini_app.html', client_page=True, platform=platform, label=DISPLAY[platform])

    @bp.post('/mini/<platform>/portal')
    def portal(platform):
        from person_web import current_phone, login_person
        if platform not in PLATFORMS:
            abort(404)
        request.max_content_length = 2048
        # A foreign page must not be able to submit its own bearer into someone
        # else's browser. Embedded clients may have third-party cookies disabled.
        origin = request.headers.get('Origin')
        site = request.headers.get('Sec-Fetch-Site')
        csrf = session.get('csrf_token')
        same_origin = origin in {request.host_url.rstrip('/'), config.BASE_URL.rstrip('/')}
        valid_csrf = csrf and hmac.compare_digest(csrf.encode(), request.form.get('csrf_token', '').encode())
        if (site and site != 'same-origin' or origin and origin != 'null' and not same_origin or
                not (same_origin or site == 'same-origin' or valid_csrf)):
            abort(403)
        auth = provider()['service'].person_bots
        credential = request.form.get('mini_session', '')
        if not re.fullmatch('[A-Za-z0-9_-]{43}', credential):
            abort(403)
        uid = auth.mini_user(credential, platform)
        phone = auth.registered_phone(platform, uid)
        if not phone or current_phone() not in (None, phone):
            raise PermissionError('В этом браузере уже открыт другой профиль либо истёк вход в боте.')
        destination = url_for('person.home')
        branch = request.form.get('branch')
        if branch:
            card = next((b for b in auth.identity.people.profile(phone)['branches'] if str(b['branch_id']) == branch), None)
            if not card:
                abort(403)
            destination = url_for('open_barrier', token=card['token'])
        login_person(phone)
        return redirect(destination, code=303)

    @bp.post('/mini/<platform>/api/<action>')
    def api(platform, action):
        if platform not in PLATFORMS:
            abort(404)
        request.max_content_length = 24576
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('Требуется JSON-объект.')
        services = provider()
        identity = services['service']
        auth = identity.person_bots
        if action == 'launch':
            uid, signature = signed_launch(platform, data.get('init_data'), identity.clock())
            return jsonify(session=auth.launch(platform, uid, signature))
        header = request.authorization
        if not header or header.type.lower() != 'bearer' or not re.fullmatch('[A-Za-z0-9_-]{43}', header.token or ''):
            raise PermissionError('Требуется вход через мессенджер.')
        uid = auth.mini_user(header.token, platform)
        phone = auth.registered_phone(platform, uid)
        if action == 'state':
            with identity.product.connect() as db:
                documents = legal.current(db, legal.PERSON_DOCS)
            try:
                chat = bot_url(platform)
            except ValueError:
                chat = None
            return jsonify(registered=bool(phone), sections=services['access'].menu_for_identity(platform, uid) if phone else [],
                           documents=documents if not phone else [], chat=chat,
                           pending=auth.pending_contact(platform, uid) if not phone else None)
        if action == 'confirm-contact' and not phone:
            pending = auth.pending_contact(platform, uid)
            if not pending or pending['id'] != data.get('challenge') or pending['versions'] != data.get('documents'):
                raise ValueError('Запрос устарел. Подтвердите номер ещё раз.')
            result = auth.confirm_contact(platform, uid, pending['id'])
            # The user may have started on another device. Preserve the explicit
            # approval step when consent happens inside the Mini App.
            pair = next((item['url'] for item in result.get('actions', []) if item.get('url')), None)
            if platform == 'telegram':
                from telegram_bot import registration_complete
                registration_complete(uid)
            return jsonify(registered=True, pair_url=pair)
        if action == 'contact' and platform == 'max' and not phone:
            proof = data.get('contact')
            verified = max_contact(proof if isinstance(proof, dict) else {}, uid, identity.clock())
            if not identity.people.is_registered(verified) and not data.get('documents'):
                return jsonify(consent_required=True)
            identity.people.register_contact(platform, uid, verified, data.get('documents'))
            return jsonify(registered=True)
        if not phone:
            raise PermissionError('Сначала подтвердите свой номер и завершите регистрацию.')
        if action == 'web':
            return jsonify(url=auth.handoff(platform, uid, data.get('branch')))
        if action == 'open':
            branch, gate = data.get('branch'), data.get('gate')
            if not isinstance(branch, str) or not branch.isdigit() or not isinstance(gate, str) or len(gate) > 100:
                raise ValueError('Выберите филиал и ворота.')
            key = counter_key(data)
            key = 'mini_' + digest('|'.join((platform, uid, branch, gate, key)))
            result = services['access'].open_for_identity(platform, uid, branch, gate, request_id=key)
            return jsonify(result), result.get('http_status', 200)
        if action in ('scan', 'qr-state', 'qr-open'):
            raw = data.get('qr')
            if not isinstance(raw, str) or not re.fullmatch('[A-Za-z0-9_-]{16,64}', raw):
                raise ValueError('Нужен QR-код ворот GateBot.')
            gate_qr = services['gate_qr']
            issuer = URLSafeTimedSerializer(current_app.secret_key, salt='gatebot-mini-scanned-qr-v1')
            owner = digest('|'.join((platform, header.token, phone, raw)))
            branch = data.get('branch')
            if branch is not None and (not isinstance(branch, str) or not branch.isdigit()):
                raise ValueError('Выберите филиал.')
            if action == 'scan':
                device = gate_qr.mini_device(raw, phone)
                proof = issuer.dumps([owner, device])
            else:
                proof = data.get('proof')
                try:
                    claimed, device = issuer.loads(proof if isinstance(proof, str) else '', max_age=600)
                    if claimed != owner:
                        raise ValueError
                except (BadData, ValueError, TypeError):
                    raise PermissionError('Отсканируйте QR-код ещё раз.') from None
            if action == 'qr-open':
                result = gate_qr.open(raw, device, counter_key(data), branch)
                return jsonify(result), result.get('http_status', 200)
            return jsonify(state=gate_qr.state(raw, device, branch), proof=proof)
        abort(404)

    return bp


def counter_key(data):
    key = data.get('request_id')
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', key):
        raise ValueError('Требуется идентификатор команды.')
    return key
