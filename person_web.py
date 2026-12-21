"""Browser entry points for a verified person. A branch pass cannot start this session."""
import hashlib
import secrets
from datetime import datetime

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from identity_service import OtpRateLimit, valid_phone
from timeutil import timezone


def _identity():
    return current_app.extensions['gatebot_person_provider']()['service']


def _sessions(db):
    db.execute('''CREATE TABLE IF NOT EXISTS person_web_sessions(
        digest TEXT PRIMARY KEY, phone TEXT NOT NULL REFERENCES phone_people(phone) ON DELETE CASCADE,
        expires REAL NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS person_web_session_expiry ON person_web_sessions(expires)')


def _session_digest():
    raw = session.get('person_session', '')
    return hashlib.sha256(raw.encode()).hexdigest()


def current_phone():
    if not session.get('person_session'):
        return None
    identity = _identity()
    with identity.product.connect() as db:
        _sessions(db)
        row = db.execute('SELECT phone FROM person_web_sessions WHERE digest=? AND expires>?',
                         (_session_digest(), identity.clock())).fetchone()
    if not row:
        session.pop('person_session', None)
    return row['phone'] if row else None


def login_person(phone):
    identity = _identity()
    phone = valid_phone(phone)
    raw = secrets.token_urlsafe(32)
    with identity.product.connect() as db:
        if not identity.people.is_registered(phone):
            raise ValueError('Завершите регистрацию')
        _sessions(db)
        db.execute('DELETE FROM person_web_sessions WHERE digest=? OR expires<=?', (_session_digest(), identity.clock()))
        db.execute('INSERT INTO person_web_sessions VALUES(?,?,?)',
                   (hashlib.sha256(raw.encode()).hexdigest(), phone, identity.clock() + 8 * 3600))
    session['person_session'] = raw
    session.pop('person_otp', None)
    session.pop('person_registration', None)
    session.pop('person_registration_from_pass', None)
    session.pop('person_bot_pair', None)
    session.pop('person_entry', None)


def pass_phone():
    token = session.get('person_entry')
    if token:
        from phone_people import card_phone
        links = current_app.extensions['gatebot_person_provider']()['links']
        card = links.get_link(token)
        if not card or links.guest_pass_removed(token, card) or not card_phone(card):
            abort(410)
        return card_phone(card)


def create_blueprint(provider):
    bp = Blueprint('person', __name__)

    @bp.record_once
    def configure(state):
        state.app.extensions['gatebot_person_provider'] = provider

    @bp.context_processor
    def available_bots():
        from person_bot_auth import client_bot_urls
        return {'available_bots': client_bot_urls()}

    @bp.app_template_filter('person_date')
    def local_date(stamp):
        return datetime.fromtimestamp(stamp, timezone()).strftime('%d.%m.%Y, %H:%M') if stamp is not None else '—'

    def login_page(**context):
        phone = pass_phone()
        return render_template('person/login.html', client_page=True, entry_phone=phone,
                               registering=bool(phone and not _identity().people.is_registered(phone)), **context)

    def signed_in():
        phone = current_phone()
        if not phone:
            abort(401, description='Войдите в личный кабинет')
        return phone

    def super_only():
        actor = provider()['auth'].get_current_admin()
        if not actor or not actor.get('is_super'):
            abort(403)

    def person_record(person_id):
        record = _identity().people.profile_by_id(person_id)
        if not record:
            abort(404)
        return record

    @bp.get('/person/login')
    def login():
        session.pop('person_entry', None)
        if current_phone():
            return redirect(url_for('person.home'))
        return login_page(step='choose')

    @bp.get('/person/from/<token>')
    def from_pass(token):
        if len(token) > 128:
            abort(404)
        session['person_entry'] = token
        pass_phone()
        if current_phone():
            session.pop('person_entry', None)
            return redirect(url_for('person.home'))
        return login_page(step='choose')

    @bp.get('/person/sms')
    def sms():
        if current_phone():
            return redirect(url_for('person.home'))
        return login_page(step='phone')

    @bp.post('/person/sms/code')
    def send_code():
        try:
            phone = pass_phone() or valid_phone(request.form.get('phone'))
            result = _identity().people.request_login_code(phone, request.remote_addr or '')
        except OtpRateLimit as error:
            return login_page(step='phone', error=str(error), retry=error.retry_after), 429, {'Retry-After': str(error.retry_after)}
        except ValueError as error:
            return login_page(step='phone', error=str(error)), 400
        if not result['ready']:
            return login_page(step='phone', error='SMS не отправлено. Попробуйте позже или войдите через бота.'), 503
        session.pop('person_registration', None)
        session['person_otp'] = {'phone': phone, 'id': result['challenge_id'], 'resend_at': result['resend_at'],
                                 'from_pass': bool(session.get('person_entry'))}
        return redirect(url_for('person.verify'), code=303)

    @bp.route('/person/sms/verify', methods=['GET', 'POST'])
    def verify():
        pending = session.get('person_otp')
        if not pending:
            return redirect(url_for('person.sms'), code=303)
        if request.method == 'POST':
            try:
                result = _identity().people.complete_login(pending['phone'], pending['id'], request.form.get('code'))
            except ValueError as error:
                return login_page(step='code', pending=pending, error=str(error)), 400
            if isinstance(result, str):
                login_person(result)
                return redirect(url_for('person.home'), code=303)
            session.pop('person_otp', None)
            session['person_registration'] = result['registration_ticket']
            session['person_registration_from_pass'] = pending.get('from_pass', False)
            return redirect(url_for('person.register'), code=303)
        return login_page(step='code', pending=pending)

    @bp.route('/person/register', methods=['GET', 'POST'])
    def register():
        ticket = session.get('person_registration')
        if not ticket:
            return redirect(url_for('person.login'), code=303)
        import legal_documents as legal
        identity = _identity()
        with identity.product.connect() as db:
            documents = legal.current(db, legal.PERSON_DOCS)
        if request.method == 'POST':
            try:
                accepted = {doc['kind']: int(request.form[doc['kind']]) for doc in documents if doc['kind'] in request.form}
                phone = identity.people.finish_registration(ticket, accepted, discover=not bool(session.get('person_registration_from_pass')))
                login_person(phone)
            except ValueError as error:
                return login_page(step='consent', documents=documents, error=str(error)), 400
            return redirect(url_for('person.home'), code=303)
        return login_page(step='consent', documents=documents)

    @bp.get('/person/home')
    @bp.get('/person')
    def home():
        phone = current_phone()
        if not phone:
            return redirect(url_for('person.login'))
        from person_crm_discovery import progress
        identity = _identity()
        with identity.product.connect() as db:
            discovery = progress(db, phone, identity.clock())
            person = identity.people.profile(phone)
        return render_template('person/home.html', client_page=True, person=person, discovery=discovery)

    @bp.get('/person/manifest.webmanifest')
    def manifest():
        from branding import BrandingSettings
        brand = BrandingSettings(_identity()).public_view()
        return jsonify(id='/person/home', start_url='/person/home', scope='/', display='standalone', orientation='portrait',
                       name='GateBot · Личный кабинет', short_name='GateBot', lang='ru',
                       theme_color='#EFF0E8', background_color='#FFFFFF',
                       icons=[{'src': brand[f'icon{size}_url'], 'sizes': f'{size}x{size}',
                               'type': 'image/png', 'purpose': 'any'} for size in (192, 512)]), {
                           'Content-Type': 'application/manifest+json'}

    @bp.get('/person/sw.js')
    def worker():
        return current_app.send_static_file('pwa/person-sw.js'), {'Content-Type': 'application/javascript', 'Service-Worker-Allowed':'/person',
                                                                 'Cache-Control': 'no-cache'}

    @bp.get('/person/discovery')
    def discovery_status():
        from person_crm_discovery import progress
        phone = signed_in()
        identity = _identity()
        with identity.product.connect() as db:
            return jsonify(progress(db, phone, identity.clock()))

    @bp.get('/person/branches/<int:branch_id>')
    def branch(branch_id):
        phone = current_phone()
        if not phone:
            return redirect(url_for('person.login'))
        memberships = _identity().people.profile(phone)['branches']
        card = next((entry for entry in memberships if str(entry['branch_id']) == str(branch_id)), None)
        if not card:
            abort(404)
        return redirect(url_for('open_barrier', token=card['token']))

    @bp.route('/person/profile', methods=['GET', 'POST'])
    def profile():
        phone = current_phone()
        if not phone:
            return redirect(url_for('person.login'), code=303)
        people = _identity().people
        if request.method == 'POST':
            try:
                people.update_profile(phone, first_name=request.form.get('first_name', ''),
                                      last_name=request.form.get('last_name', ''), email=request.form.get('email', ''))
            except ValueError as error:
                return render_template('person/profile.html', person=people.profile(phone), error=str(error),
                                       field=getattr(error,'field',None),form=request.form, client_page=True), 400
            flash('Профиль сохранён.', 'person')
            return redirect(url_for('person.profile'), code=303)
        return render_template('person/profile.html', person=people.profile(phone), client_page=True)

    @bp.post('/person/email/verify')
    def send_email():
        phone = signed_in()
        try:
            result = _identity().people.request_email_verification(phone)
            if result.get('status') not in {'accepted', 'network_accepted', 'sent', 'success', 'queued'}:
                raise ValueError('Сервис почты не принял письмо. Попробуйте позже.')
            flash('Письмо с подтверждением отправлено.', 'person')
        except ValueError as error:
            flash(str(error), 'person')
        return redirect(url_for('person.profile'), code=303)

    @bp.route('/person/verify-email/<ticket>', methods=['GET', 'POST'])
    def verify_email(ticket):
        if len(ticket) > 128:
            abort(404)
        confirmed = None if request.method == 'GET' else _identity().people.confirm_email(ticket)
        return render_template('person/email.html', client_page=True, confirmed=confirmed)

    @bp.post('/person/logout')
    def logout():
        with _identity().product.connect() as db:
            _sessions(db)
            db.execute('DELETE FROM person_web_sessions WHERE digest=?', (_session_digest(),))
        for key in ('person_session', 'person_otp', 'person_registration', 'person_bot_pair', 'person_entry', 'person_registration_from_pass'):
            session.pop(key, None)
        return redirect(url_for('person.login'), code=303)

    @bp.get('/admin/people')
    def directory():
        super_only()
        query = request.args.get('q', '').strip()[:200]
        page = max(1, min(request.args.get('page', 1, type=int), 1000000))
        size = 40
        sort = request.args.get('sort','created_at')
        direction = 'asc' if request.args.get('direction')=='asc' else 'desc'
        rows = _identity().people.directory(query=query, limit=size + 1, offset=(page-1)*size,sort=sort,direction=direction)
        return render_template('admin/people.html', admin_page=True, is_super=True, rows=rows[:size],
                               query=query, page=page, sort=sort, direction=direction, next_page=len(rows)>size)

    @bp.get('/admin/people/<person_id>')
    def card(person_id):
        super_only()
        from storage.sql_documents import read_document
        with _identity().product.connect() as db:
            branches=read_document(db,'branches.json')
        return render_template('admin/person.html', admin_page=True, is_super=True, person=person_record(person_id),branches=branches)

    @bp.post('/admin/people/<person_id>/roles')
    def assign_role(person_id):
        super_only()
        try:
            role=request.form.get('role')
            result=_identity().people.assign_branch_role(session['admin_username'],person_id,request.form.get('branch_id'),role)
            if result and result.get('existing'):
                flash('Действующее приглашение уже есть. Подробности в разделе «Администраторы».','person-role')
            elif result and result.get('delivery',{}).get('status') not in ('queued','accepted','sent','success','network_accepted'):
                flash('Приглашение создано. Проверьте доставку в разделе «Администраторы».','person-role')
            else:
                flash('Приглашение создано.' if role=='admin' else 'Роль сохранена.','person-role')
        except ValueError as error:
            flash(str(error),'person-role')
        return redirect(url_for('person.card',person_id=person_id),code=303)

    @bp.post('/admin/people/<person_id>/token/revoke')
    def admin_revoke(person_id):
        super_only()
        _identity().people.revoke_personal_token(person_record(person_id)['phone'])
        return redirect(url_for('person.card', person_id=person_id), code=303)

    return bp
