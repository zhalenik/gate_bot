"""Open a configured physical gate on behalf of an authenticated mobile client."""
import hashlib
import json
import re
import time
import uuid

from flask import Blueprint, jsonify, request

from branch_hours import access_hours_state, CLOSED_MESSAGE
from link_manager import access_is_active, normalize_phone


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS ble_requests(
        request_id TEXT PRIMARY KEY, credential_digest TEXT NOT NULL, beacon TEXT NOT NULL,
        created REAL NOT NULL, phone TEXT NOT NULL, card_token TEXT, branch_id TEXT,
        result TEXT, settled INTEGER NOT NULL DEFAULT 0)''')
    db.execute('CREATE INDEX IF NOT EXISTS ble_requests_created ON ble_requests(created)')
    db.execute('CREATE INDEX IF NOT EXISTS ble_requests_credential ON ble_requests(credential_digest,created)')
    db.execute('CREATE INDEX IF NOT EXISTS ble_requests_pending ON ble_requests(created) WHERE settled=0')


def authorized(db, access, request_id, card, button, *, admission=False):
    row = db.execute('SELECT * FROM ble_requests WHERE request_id=?', (request_id,)).fetchone()
    if not row or not card or row['settled'] or (admission and (row['result'] or time.time()-row['created']>=180)):
        return False
    phone = access.identity.people.authenticate_digest(row['credential_digest'])
    if not phone or card.get('system_phone') or normalize_phone(card.get('phone')) != phone:
        return False
    return row['branch_id']==str(card['branch_id']) and access.ble.allows(db,row['beacon'],row['branch_id'],button)


def error(message, status):
    return {'status':'error', 'http_status':status, 'message':message, 'confirmed':False}


def reconcile_results(notifications):
    """Complete interrupted HTTP requests and report downstream failures without redialling."""
    with notifications.store.connect() as db:
        if not db.execute('SELECT 1 FROM ble_requests WHERE settled=0 LIMIT 1').fetchone():
            return
        rows=db.execute("""SELECT r.*, g.status AS delivery,g.command_id FROM ble_requests r
            LEFT JOIN gate_requests g ON g.id=r.request_id
            WHERE r.settled=0 AND (r.result IS NOT NULL OR r.created<=?)
            AND (g.status IS NULL OR g.status NOT IN ('queued','started')) ORDER BY r.created LIMIT 100""",
            (time.time()-180,)).fetchall()
        for row in rows:
            delivery=row['delivery']
            if delivery in ('command_sent','simulated'):
                message='Команда отправлена модему.' if delivery=='command_sent' else 'Команда принята в режиме имитации.'
                result={'status':'success','message':message,'delivery':delivery,'http_status':200,'confirmed':False}
            else:
                message={'cancelled':'Ваш запрос на открытие отменён.',
                         'expired':'Истекло время ожидания. Команда не выполнена.',
                         'denied':'Доступ к воротам запрещён.',
                         'failed':'Не удалось отправить команду воротам.'}.get(delivery,'Результат команды неизвестен. Проверьте состояние ворот.')
                result=dict(error(message,403 if delivery in ('cancelled','denied') else 503),delivery=delivery or 'unknown')
            if row['command_id']:
                result['command_id']=row['command_id']
            if not row['result'] or result['status']!='success':
                notifications.beacon_result(row['phone'],row['card_token'],message,row['request_id']+':final')
            db.execute('UPDATE ble_requests SET result=?,settled=1 WHERE request_id=?',
                       (json.dumps(result),row['request_id']))


def choose_route(services, phone, beacon):
    cards = services['service'].people.cards(phone)
    physical_branches=services['ble'].branch_ids_for(beacon)
    matching=sorted((token for token,card in cards.items() if str(card.get('branch_id')) in physical_branches),
                    key=lambda token:(bool(cards[token].get('is_temporary')),str(cards[token]['branch_id']),token))
    fallback = next(iter(matching), None)
    reason = 'Нет действующего доступа к этим воротам.'
    for route in sorted(services['ble'].resolve(beacon), key=lambda r:(r['branch_id'], r['stable_id'])):
        for token in matching:
            card=cards[token]
            if str(card.get('branch_id')) != route['branch_id']:
                continue
            if not access_is_active(card):
                continue
            if not access_hours_state(services['branches'],route['branch_id'],card=card)['open']:
                reason = CLOSED_MESSAGE
                continue
            view = services['billing'].subscription_view(route['branch_id'])
            if view['available']:
                return token, route, None
    return fallback, None, error(reason, 403)


def open_gate(services, raw, beacon, key):
    identity, access = services['service'], services['access']
    phone = identity.people.authenticate(raw)
    if not phone:
        return error('Требуется авторизация в приложении.', 401)
    if (not isinstance(beacon,str) or not 1 <= len(beacon) <= 80 or not beacon.isprintable()
            or beacon != beacon.strip() or not re.fullmatch(r'[a-zA-Z0-9._-]{1,96}', key)):
        return error('Проверьте Beacon_ID и ключ повторного запроса.', 400)

    digest = hashlib.sha256(raw.encode('ascii')).hexdigest()
    request_id = 'ble_' + hashlib.sha256((phone + ':' + key).encode()).hexdigest()
    now = time.time()
    if access.billing is None or not getattr(access,'ble',None):
        return error('Сервис ворот ещё не готов. Повторите позже.',503)
    with identity.product.connect() as db:
        db.execute('DELETE FROM ble_requests WHERE settled=1 AND created<?', (now - 7*86400,))
        existing = db.execute('SELECT * FROM ble_requests WHERE request_id=?', (request_id,)).fetchone()
        if existing:
            if existing['beacon'] != beacon:
                return error('Этот ключ уже использован для других ворот.', 409)
            if existing['result']:
                return json.loads(existing['result'])
            return {'status':'pending', 'message':'Результат предыдущего запроса ещё не известен.',
                    'http_status':202, 'confirmed':False}
        if db.execute('SELECT COUNT(*) FROM ble_requests WHERE credential_digest=? AND created>?',
                      (digest,now-60)).fetchone()[0] >= 30:
            return dict(error('Слишком много запросов. Повторите через минуту.',429), retry_after=60)
        db.execute('INSERT INTO ble_requests(request_id,credential_digest,beacon,created,phone) VALUES(?,?,?,?,?)',
                   (request_id,digest,beacon,now,phone))
    token, route, result = choose_route(services, phone, beacon)
    with identity.product.connect() as db:
        card=services['links'].load_links().get(token) if token else None
        db.execute('UPDATE ble_requests SET card_token=?,branch_id=? WHERE request_id=? AND settled=0',
                   (token,str(card['branch_id']) if card else None,request_id))
    if route:
        result = access.open_for_beacon(token, route, phone, request_id)
        if not result.get('message'):
            result['message'] = ('Команда принята в режиме имитации.' if result.get('delivery')=='simulated'
                                 else 'Команда открытия принята.' if result.get('status')=='success'
                                 else 'Не удалось отправить команду воротам.')
    with identity.product.connect() as db:
        prior=db.execute('SELECT result FROM ble_requests WHERE request_id=? AND settled=1',(request_id,)).fetchone()
        if prior:
            return json.loads(prior['result'])
        services['notifications'].beacon_result(phone, token, result['message'], request_id)
        pending=result.get('delivery') in ('queued','started','processing')
        db.execute('UPDATE ble_requests SET result=?,settled=? WHERE request_id=?',(json.dumps(result),not pending,request_id))
    return result


def blueprint(provider):
    bp = Blueprint('native_gate', __name__)

    @bp.post('/api/native/v1/gates/open')
    def open_beacon():
        request.max_content_length = 2048
        auth = request.headers.get('Authorization','').split()
        payload = request.get_json(silent=True)
        if len(auth)!=2 or auth[0].lower()!='bearer':
            result = error('Требуется авторизация в приложении.',401)
        elif not isinstance(payload,dict) or set(payload)!={'Beacon_ID'}:
            result = error('Передайте Beacon_ID в JSON.',400)
        else:
            result = open_gate(provider(), auth[1], payload['Beacon_ID'],
                               request.headers.get('Idempotency-Key', uuid.uuid4().hex))
        response = jsonify({k:v for k,v in result.items() if k!='http_status'})
        response.headers['Cache-Control']='no-store'
        if result['http_status']==401:
            response.headers['WWW-Authenticate']='Bearer'
        if result.get('retry_after'):
            response.headers['Retry-After']=str(result['retry_after'])
        return response, result['http_status']
    return bp
