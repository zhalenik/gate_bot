"""Self-hosted, one-use registration challenge. Issuing it does not allocate database state."""
from hashlib import sha256
import hmac
import re
import secrets
import time

from flask import abort, current_app, jsonify, request, session
from itsdangerous import BadData, URLSafeTimedSerializer

ACTIONS = {
    'identity.registration_create': 'branch', 'identity.registration_code': 'branch_sms',
    'identity.invitation_code': 'invite_sms', 'gate_qr.join_code': 'join_sms',
    'yclients_marketplace.registration_code': 'marketplace_sms', 'person.send_code': 'person_sms', 'mini_apps.api':'mini_register',
}
TTL = 180
MAX_WORK = 8192


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='gatebot-registration-captcha-v1')


def _digest(value):
    return sha256(value.encode('utf-8')).hexdigest()


def _browser(action, issue=False):
    if action == 'mini_register':
        header = request.headers.get('Authorization', '')
        return header if re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', header, re.I) else ''
    browser = session.get('csrf_token') or session.get('registration_browser')
    if not browser and issue:
        browser = session['registration_browser'] = secrets.token_urlsafe(24)
    return browser


def install(bp, provider):
    @bp.get('/registration/check')
    @bp.get('/yclients/marketplace/browser-check')
    def registration_challenge():
        action = request.args.get('action')
        if action not in ACTIONS.values():
            abort(400)
        browser = _browser(action, issue=True)
        if not browser:
            abort(401)
        salt = secrets.token_hex(18)
        target = _digest(f'{salt}:{secrets.randbelow(MAX_WORK)}')
        token = _signer().dumps([action, _digest(browser), salt, target])
        return jsonify(token=token, salt=salt, target=target, limit=MAX_WORK), {'Cache-Control': 'no-store'}

    @bp.before_app_request
    def verify_registration_challenge():
        action = ACTIONS.get(request.endpoint)
        if request.method != 'POST' or not action:
            return
        if request.endpoint == 'mini_apps.api':
            if request.view_args.get('action') not in ('contact','confirm-contact'):
                return
            request.max_content_length = 24576
            data = request.get_json(silent=True)
            if not isinstance(data,dict) or not data.get('documents'):
                return
        failure = 'Не удалось проверить браузер. Обновите страницу и повторите попытку.'
        receipt = request.headers.get('X-Registration-Proof') or request.form.get('browser_proof', '')
        try:
            if len(receipt) > 1024:
                raise ValueError
            token, number = receipt.rsplit('~', 1)
            if not re.fullmatch(r'[0-9]{1,5}', number) or int(number) >= MAX_WORK:
                raise ValueError
            purpose, owner, salt, target = _signer().loads(token, max_age=TTL)
            browser = _browser(action)
            if (not browser or action != purpose or not hmac.compare_digest(_digest(browser), owner)
                    or not hmac.compare_digest(_digest(f'{salt}:{number}'), target)):
                raise ValueError
        except (BadData, ValueError, TypeError):
            return jsonify(message=failure), 400
        now = int(time.time())
        with provider()['service'].product.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS registration_browser_proofs(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS browser_proof_expiry ON registration_browser_proofs(expires)')
            db.execute('DELETE FROM registration_browser_proofs WHERE expires<=?', (now,))
            if not db.execute('INSERT OR IGNORE INTO registration_browser_proofs VALUES(?,?)', (salt, now+TTL+1)).rowcount:
                return jsonify(message=failure), 400
