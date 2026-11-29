"""Browser sign-in/pairing and interactive one-use web links sent to a private chat."""
from flask import Blueprint, jsonify, redirect, render_template, request, session

from person_bot_auth import DISPLAY, EXPIRED


def blueprint(provider):
    from person_web import current_phone, login_person
    bp = Blueprint('person_bot', __name__)

    def auth():
        return provider()['service'].person_bots

    def page(mode, **kwargs):
        return render_template('person_bot.html', client_page=True, mode=mode, **kwargs)

    @bp.post('/person/bot/<platform>/start')
    def start(platform):
        try:
            saved = auth().new_pair(platform, current_phone())
        except ValueError as error:
            return page('error', error=str(error)), 400
        session['person_bot_pair'] = saved
        return redirect('/person/bot/wait', code=303)

    @bp.route('/person/bot/wait', methods=['GET', 'POST'])
    def wait():
        saved = session.get('person_bot_pair')
        if not saved:
            return page('error', error=EXPIRED), 400
        error = ''
        if request.method == 'POST':
            previous = current_phone()
            try:
                phone = auth().finish_pair(saved, request.form.get('code'), previous)
            except ValueError as exc:
                error = str(exc)
            else:
                session.pop('person_bot_pair', None)
                login_person(phone)
                return redirect('/person/profile' if previous else '/person', code=303)
        return page('wait', label=DISPLAY[saved['platform']], bot_url=saved['url'], error=error)

    @bp.route('/person/bot/enter', methods=['GET', 'POST'])
    def enter():
        if request.method == 'GET':
            return page('enter')
        token = request.form.get('ticket', '')
        inspect = request.form.get('inspect') == '1'
        try:
            phone, branch = auth().read_handoff(token, consume=not inspect, current_phone=current_phone())
        except ValueError as error:
            if inspect:
                return jsonify(message=str(error)), 400
            return page('error', error=str(error)), 400
        if inspect:
            return jsonify(hint='••• ' + phone[-4:])
        login_person(phone)
        return redirect('/person/branches/' + branch if branch else '/person', code=303)

    return bp
