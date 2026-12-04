from flask import Blueprint, abort, jsonify, request

from telegram_channel import ChannelReader


def create_blueprint(provider):
    bp = Blueprint('telegram_channel', __name__)

    @bp.route('/admin/api/system-settings/telegram-channel', methods=['GET','POST'])
    def settings():
        services = provider()
        actor = services['auth'].get_current_admin()
        if not actor:
            abort(401)
        if actor.get('is_super') is not True:
            abort(403)
        reader = ChannelReader(services['service'])
        if request.method == 'GET':
            return jsonify(reader.public())
        payload = request.get_json(silent=True)
        if not isinstance(payload,dict) or not isinstance(payload.get('action'),str):
            abort(400)
        try:
            return jsonify(reader.change(payload['action'], payload))
        except ValueError as error:
            return jsonify(message=str(error)), 400
    return bp
