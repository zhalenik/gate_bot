"""Browser sign-in and short-lived links delivered to a verified private chat."""
from io import BytesIO

import qrcode
from flask import Blueprint, Response, jsonify, redirect, render_template, request, session

from person_bot_auth import DISPLAY, EXPIRED, client_bot_urls


def blueprint(provider):
    from person_web import current_phone, login_person, pass_phone
    bp = Blueprint('person_bot', __name__)

    def auth():
        return provider()['service'].person_bots

    def page(mode, **kwargs):
        return render_template('person_bot.html', client_page=True, mode=mode, **kwargs)

    @bp.post('/person/bot/<platform>/start')
    def start(platform):
        try:
            saved = auth().new_pair(platform, current_phone(), pass_phone(), session.get('person_bot_pair'))
        except ValueError as error:
            return page('error', error=str(error)), 400
        session['person_bot_pair'] = saved
        if request.accept_mimetypes.best == 'application/json':
            return jsonify(url=saved['url'], wait='/person/bot/wait')
        return redirect('/person/bot/wait', code=303)

    @bp.get('/person/bot/qr.png')
    def qr():
        saved = session.get('person_bot_pair')
        if not saved:
            return Response(status=404)
        out = BytesIO()
        qrcode.make(saved['url']).save(out, format='PNG')
        return Response(out.getvalue(), mimetype='image/png')

    @bp.route('/person/bot/wait', methods=['GET', 'POST'])
    def wait():
        saved = session.get('person_bot_pair')
        if not saved:
            if current_phone() and request.method == 'POST':
                return jsonify(url='/person')
            return page('error', error=EXPIRED), 400
        if request.method == 'POST':
            previous = current_phone()
            try:
                phone = auth().finish_pair(saved, previous)
            except ValueError as exc:
                return jsonify(message=str(exc)), 410
            if not phone:
                return jsonify(pending=True), 202
            login_person(phone)
            return jsonify(url='/person/profile' if previous else '/person')
        return page('wait', label=DISPLAY[saved['platform']],
                    bot_url=saved['url'] if saved['platform'] in client_bot_urls() else None)

    @bp.route('/person/bot/enter', methods=['GET', 'POST'])
    def enter():
        if request.method == 'GET':
            return page('enter')
        token = request.form.get('ticket', '')
        inspect = request.form.get('inspect') == '1'
        current = current_phone()
        browser = (session.get('person_bot_pair') or {}).get('browser')
        try:
            phone, branch, paired, origin, continuation = auth().read_handoff(
                token, consume=not inspect, current_phone=current, browser=browser,
                approve_only=request.form.get('approve_only') == '1')
        except ValueError as error:
            if inspect:
                return jsonify(message=str(error)), 400
            return page('error', error=str(error)), 400
        if inspect:
            return jsonify(hint='••• ' + phone[-4:], automatic=bool(origin or current), paired=paired)
        if continuation:
            return page('approved', continuation=continuation, hint='••• ' + phone[-4:])
        login_person(phone)
        return redirect('/person/branches/' + branch if branch else '/person', code=303)

    return bp
