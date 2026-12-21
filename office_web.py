"""Installable administrator workspace with the same views and roles as the browser."""
from pathlib import Path
import re
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, send_file, session

from branding import BrandingSettings

# Keep previously installed start URLs, saved links and notification targets.
# Only allowlisted HTML views get a mobile URL. JSON /admin/api routes, uploads
# made with fetch(), previews, downloads and public endpoints keep one address.
SHORT_NAMES = {
    'users': 'clients', 'add-user': 'new-client', 'create-link': 'new-client',
    'temp-link': 'guest', 'client-messages': 'messages', 'notification-settings': 'settings',
    'settings': 'branch', 'subscription': 'billing',
}
SCREENS = frozenset({
    'users', 'add-user', 'temp-link', 'client-messages', 'notifications', 'notification-settings',
    'client-notices', 'client-delivery', 'settings', 'invitations', 'statistics', 'change-password',
    'subscription', 'tariffs', 'packages', 'billing-rules', 'integrations', 'branch-api', 'help', 'support',
    'branch-plans', 'documents', 'documents/<kind>', 'system-settings', 'smtp', 'palette', 'logs',
    'telephony', 'people', 'people/<person_id>', 'people/<person_id>/roles', 'people/<person_id>/token/revoke',
    'ble-beacons', 'feedback', 'service-api',
    'service-api/guide', 'api-events', 'setup-guide', 'recover', 'logout',
})


def register_office_pages(app):
    """Mount the original view functions, including decorators and blueprint hooks."""
    for rule in list(app.url_map.iter_rules()):
        if not rule.rule.startswith('/admin/'):
            continue
        screen = rule.rule[len('/admin/'):]
        if screen not in SCREENS:
            continue
        # A distinct endpoint keeps url_for() and Werkzeug default-value redirects
        # local to the requested surface. Keep the original blueprint prefix.
        app.add_url_rule('/office/' + SHORT_NAMES.get(screen, screen),
                         endpoint=rule.endpoint + '_office', view_func=app.view_functions[rule.endpoint],
                         methods=rule.methods - {'HEAD', 'OPTIONS'}, defaults=rule.defaults)


def office_path(path):
    """Map only internal administrator page paths. Never accept a URL as a redirect."""
    if not path.startswith('/admin/'):
        return path
    screen = path[len('/admin/'):]
    if screen in SCREENS or screen in ('login', 'create-link') or re.fullmatch(r'people/[a-zA-Z0-9_-]+', screen):
        return '/office/' + SHORT_NAMES.get(screen, screen)
    return path


def handle_push(office, action, *, desktop=False):
    data = request.get_json(silent=True)
    if not isinstance(data,dict):
        abort(400)
    name = session['admin_username']
    if action=='state':
        state = office.settings(name,data.get('endpoint'),desktop=desktop)
        device = state.pop('device')
        if device:
            session['office_push_device'] = device
        return jsonify(state)
    if action=='subscribe':
        session['office_push_device'] = office.subscribe(name,data.get('subscription'),data.get('events'),
                                                          data.get('consent'),desktop=desktop)
    elif action=='unsubscribe':
        office.disable(name,endpoint=data.get('endpoint'))
        session.pop('office_push_device',None)
    else:
        abort(404)
    return jsonify(saved=True)


def create_blueprint(provider):
    bp = Blueprint('office', __name__,url_prefix='/office')

    @bp.before_app_request
    def mobile_cabinet():
        if request.path.startswith('/office/'):
            if not request.endpoint or request.path in {
                    '/office/manifest.webmanifest','/office/sw.js','/office/login','/office/recover'}:
                return
            if request.path == '/office/' and request.args.get('view') == 'mobile':
                session.pop('desktop_cabinet', None)
            services = provider()
            if not services['auth'].get_current_admin():
                if request.method != 'GET':
                    return jsonify(message='Войдите в кабинет.'), 401
                dest = request.path if request.path[8:] in SCREENS or request.path[8:] in SHORT_NAMES.values() else '/office/'
                thread = request.args.get('thread', '')
                if dest == '/office/messages' and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', thread):
                    dest += '?thread=' + thread
                session['office_destination'] = dest
                return redirect('/office/login')
            # Keep console accounts without an attached phone usable. The view
            # checks the role, and Push separately requires a verified identity.
            return
        if request.method != 'GET' or not request.path.startswith('/admin/') or not (
                request.headers.get('Sec-CH-UA-Mobile') == '?1' or
                re.search(r'Android|iPhone|iPad|iPod|Mobile', request.user_agent.string, re.I)):
            return
        destination = office_path(request.path)
        if destination == request.path:
            return
        if request.args.get('view') == 'desktop':
            session['desktop_cabinet'] = True
        if not session.get('desktop_cabinet'):
            if request.path in ('/admin/login','/admin/recover'):
                if request.args or session.get('yc_marketplace_intent'):
                    return
            elif not provider()['auth'].get_current_admin():
                return
            return redirect(destination + ('?' + request.query_string.decode('latin1') if request.query_string else ''))

    @bp.app_context_processor
    def office_layout():
        if not request.path.startswith('/office/'):
            return {}
        if request.path in ('/office/login', '/office/recover'):
            return {'office_login': True}
        admin = provider()['auth'].get_current_admin()
        if not admin:
            return {}
        branch = provider()['branches'].get_branch(admin['branch_id']) if not admin.get('is_super') else None
        return {'office': True, 'office_section': request.path.split('/')[2] or 'clients',
                'office_branch': branch.name if branch else 'Все филиалы',
                'office_names': {page: SHORT_NAMES.get(page, page)
                                 for page in SCREENS | {'login','create-link'} if '<' not in page},
                'is_super': bool(admin.get('is_super')), 'admin_page': True}

    @bp.after_app_request
    def office_redirect(response):
        if request.path.startswith('/office/') and response.status_code in {301,302,303,307,308} and response.location:
            target = urlsplit(response.location)
            if not target.scheme and not target.netloc and target.path.startswith('/admin/'):
                response.location = target._replace(path=office_path(target.path)).geturl()
        return response

    @bp.get('/manifest.webmanifest')
    def manifest():
        brand = BrandingSettings(provider()['service']).public_view()
        response = jsonify(id='/office/',scope='/office/',start_url='/office/',lang='ru',name='GateBot · Кабинет',
                orientation='portrait',
                short_name='Кабинет',display='standalone',background_color='#FFFFFF',theme_color='#EFF0E8',
                icons=[{'src':brand['icon192_url'],'sizes':'192x192','type':'image/png','purpose':'any'},
                       {'src':brand['icon512_url'],'sizes':'512x512','type':'image/png','purpose':'any'}],
                shortcuts=[{'name':'Сообщения','url':'/office/messages'},{'name':'Разовый пропуск','url':'/office/guest'}])
        response.mimetype='application/manifest+json'
        return response

    @bp.get('/sw.js')
    def worker():
        response = send_file(Path(__file__).parent/'static'/'office'/'sw.js', mimetype='application/javascript')
        response.headers['Service-Worker-Allowed']='/office/'
        return response

    @bp.errorhandler(PermissionError)
    def forbidden(error):
        if request.method=='GET':return render_template('office/denied.html',office=False,office_login=True,admin_page=False),403
        return jsonify(message=str(error)),403

    @bp.errorhandler(ValueError)
    def invalid(error):return jsonify(message=str(error)),400

    @bp.get('/')
    def page():
        return current_app.view_functions['admin_users']()

    @bp.post('/push/<action>')
    def push(action):
        return handle_push(provider()['pwa'].office, action)

    return bp
