"""Bounded operator journal for public API calls. Never store request or response data."""
import re
import time

from flask import Blueprint, abort, current_app, g, jsonify, render_template, request
from itsdangerous import BadData, URLSafeTimedSerializer

from storage.sql_documents import read_document


OPERATIONS = {
    'lookup_client': 'Поиск клиента',
    'message': 'Сообщение через сервис филиала',
    'branch_code': 'Код через сервис филиала',
    'sms': 'Код по СМС',
    'chatpush': 'Код через ChatPush',
    'yclients': 'Код через YCLIENTS',
    'send_code': 'Отправка кода',
    'verify_call': 'Проверка звонком',
    'call_event': 'Результат проверки звонком',
    'reviews': 'Чтение отзывов',
    'documents': 'Приложение · документы',
    'code': 'Приложение · код для входа',
    'token': 'Приложение · вход',
    'revoke': 'Приложение · выход',
    'open_beacon': 'Приложение · BLE-метка',
}
ENDPOINTS = {'service_api.' + name for name in (
    'lookup_client', 'branch_delivery', 'send_code', 'verify_call', 'reviews'
)} | {'native_auth.documents', 'native_auth.code', 'native_auth.token',
     'native_auth.revoke', 'native_gate.open_beacon'}
RESULTS = {
    'ok': 'Выполнено', 'accepted': 'Принято', 'error': 'Ошибка',
    'found': 'Клиент найден', 'not_found': 'Совпадений нет',
    'waiting': 'Ожидается звонок', 'matched': 'Номер подтверждён',
    'expired': 'Время ожидания истекло', 'retry': 'Повтор вебхука',
    'delivered': 'Вебхук доставлен', 'failed': 'Вебхук не доставлен',
    'invalid_token': 'Неверный ключ', 'insufficient_scope': 'Недостаточно прав',
    'rate_limited': 'Лимит запросов', 'phone_rate_limited': 'Лимит на номер',
    'invalid_phone': 'Неверный номер', 'invalid_request': 'Неверные параметры',
    'invalid_template': 'Ошибка шаблона', 'invalid_message': 'Ошибка сообщения',
    'unknown_channel': 'Неизвестный канал', 'modem_unavailable': 'Нет доступного модема',
    'call_pending': 'Проверка уже запущена', 'branch_unavailable': 'Филиал недоступен',
    'directory_unavailable': 'Справочник недоступен', 'outbound_disabled': 'Отправка отключена',
    'delivery_not_connected': 'Канал не подключён', 'delivery_unavailable': 'Доставка недоступна',
    'delivery_unknown': 'Результат доставки неизвестен', 'sms_quota_exhausted': 'Лимит СМС',
    'client_not_found': 'Клиент не найден', 'client_ambiguous': 'Несколько совпадений',
}
LIMIT = 20000
RETENTION = 30 * 86400
PAGE = 50


def _prepare(db):
    db.execute("""CREATE TABLE IF NOT EXISTS api_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL, operation TEXT NOT NULL,
        outcome TEXT NOT NULL, result TEXT NOT NULL, status INTEGER, duration_ms INTEGER,
        branch_id TEXT, token_id INTEGER, request_id TEXT)""")
    db.execute('CREATE INDEX IF NOT EXISTS api_events_time ON api_events(created)')
    db.execute('CREATE INDEX IF NOT EXISTS api_events_request ON api_events(request_id)')


def _write(db, operation, result, token_id, request_id, status=None, duration=None, branch=None):
    outcome = ('error' if (status or 0) >= 400 or result in ('expired', 'failed')
               else 'pending' if result in ('waiting', 'retry') else 'success')
    if not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{24,32}', request_id):
        request_id = None
    _prepare(db)
    now = time.time()
    last = db.execute("""INSERT INTO api_events
        (created, operation, outcome, result, status, duration_ms, branch_id, token_id, request_id)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (now, operation, outcome, result, status, duration, branch, token_id, request_id)).lastrowid
    db.execute('DELETE FROM api_events WHERE id<=? OR created<?', (last-LIMIT, now-RETENTION))


def _unavailable():
    # Journal errors must not cause retries of an already accepted message or call.
    import logger
    logger.event('API_JOURNAL_UNAVAILABLE', level='WARNING')


def record_call(db, result, token_id, request_id):
    if result in {'matched', 'expired', 'retry', 'delivered', 'failed'}:
        try:
            _write(db, 'call_event', result, token_id, request_id)
        except Exception:
            _unavailable()


def _http_event(db, response):
    operation = request.endpoint.split('.')[-1]
    args = request.view_args or {}
    if operation == 'branch_delivery':
        operation = 'branch_code' if args.get('code') else 'message'
    if operation == 'send_code' and args.get('channel') in ('sms', 'chatpush', 'yclients'):
        operation = args['channel']
    branch = getattr(g, 'api_branch_id', None) or args.get('branch_id')
    if not re.fullmatch(r'[0-9]{1,20}', str(branch)):
        branch = None
    status = response.status_code
    result = 'accepted' if status == 202 else 'ok'
    identifier = getattr(g, 'correlation_id', None)
    if status >= 400:
        reason = getattr(g, 'api_failure', None)
        result = reason if reason in RESULTS else 'error'
    elif operation == 'verify_call' and status == 202:
        result, identifier = 'waiting', g.verification_id
    elif operation == 'lookup_client' and status == 200:
        result = 'found' if response.get_json().get('found') else 'not_found'
    duration = max(0, round((time.monotonic() - g.api_started) * 1000))
    _write(db, operation, result, getattr(g, 'api_token_id', None), identifier, status, duration, branch)


def _filters(values):
    rules = {
        'operation': ('operation=?', OPERATIONS),
        'outcome': ('outcome=?', ('pending', 'success', 'error')),
        'branch': ('branch_id=?', r'[0-9]{1,20}'),
        'token': ('token_id=?', r'[1-9][0-9]{0,17}'),
        'request_id': ('request_id=?', r'[a-f0-9]{24,32}'),
        'start': ('created>=?', r'[0-9]{1,12}'),
        'end': ('created<?', r'[0-9]{1,12}'),
    }
    if set(values) - rules.keys():
        abort(400)
    parts, params = [], []
    for key, value in values.items():
        clause, allowed = rules[key]
        if not (re.fullmatch(allowed, value) if isinstance(allowed, str) else value in allowed):
            abort(400)
        parts.append(clause)
        params.append(value)
    if 'start' in values and 'end' in values and int(values['start']) >= int(values['end']):
        abort(400)
    return ' AND '.join(parts) or '1', params


def create_blueprint(provider):
    bp = Blueprint('api_events', __name__)

    @bp.before_app_request
    def start():
        if request.endpoint in ENDPOINTS and request.method != 'OPTIONS':
            g.api_started = time.monotonic()

    @bp.after_app_request
    def finish(response):
        if hasattr(g, 'api_started'):
            try:
                with provider()['service'].product.connect() as db:
                    _http_event(db, response)
            except Exception:
                _unavailable()
        return response

    def owner():
        services = provider()
        actor = services['auth'].get_current_admin()
        if not actor or not actor.get('is_super'):
            abort(403)
        return services['service'].product

    def signer():
        return URLSafeTimedSerializer(current_app.secret_key, salt='api-events-clear-v1')

    @bp.get('/admin/api-events')
    def page():
        owner()
        return render_template('admin/api-events.html', admin_page=True, is_super=True, operations=OPERATIONS)

    @bp.get('/admin/api/api-events')
    def entries():
        store = owner()
        values = request.args.to_dict()
        before = values.pop('before', None)
        if before is not None and not re.fullmatch(r'[1-9][0-9]{0,17}', before):
            abort(400)
        where, params = _filters(values)
        with store.connect() as db:
            _prepare(db)
            db.execute('DELETE FROM api_events WHERE created<?', (time.time()-RETENTION,))
            branches = read_document(db, 'branches.json')
            names = {key: branches.get(key, {}).get('name') or 'ID ' + key for key, in db.execute(
                'SELECT DISTINCT branch_id FROM api_events WHERE branch_id IS NOT NULL')}
            keys = {str(k): name for k, name in db.execute("""SELECT DISTINCT a.token_id, t.name
                FROM api_events a LEFT JOIN service_api_tokens t ON t.id=a.token_id
                WHERE a.token_id IS NOT NULL ORDER BY a.token_id""")}
            count, last = db.execute(f'SELECT count(*), max(id) FROM api_events WHERE {where}', params).fetchone()
            if before:
                where += ' AND id<?'
                params.append(before)
            rows = db.execute(f'SELECT * FROM api_events WHERE {where} ORDER BY id DESC LIMIT ?', [*params, PAGE+1]).fetchall()
        items = [dict(row, title=OPERATIONS[row['operation']], detail=RESULTS[row['result']]) for row in rows[:PAGE]]
        return jsonify(items=items, branches=names, tokens=keys, total=count,
                       before=items[-1]['id'] if len(rows)>PAGE else None,
                       selection=signer().dumps([values, last]) if last else None)

    @bp.post('/admin/api/api-events/clear')
    def clear():
        store = owner()
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) != {'selection'} or not isinstance(data['selection'], str):
            abort(400)
        try:
            values, last = signer().loads(data['selection'], max_age=900)
        except BadData:
            abort(400)
        where, params = _filters(values)
        with store.connect() as db:
            _prepare(db)
            cleared = db.execute(f'DELETE FROM api_events WHERE id<=? AND {where}', [last, *params]).rowcount
        return jsonify(cleared=cleared)

    return bp
