from flask import Blueprint, abort, jsonify, render_template, request, session


def create_blueprint(provider):
    bp = Blueprint('ble_admin', __name__)

    def context():
        services = provider()
        if not services['auth'].get_current_admin():
            abort(401)
        return services['ble'], session['admin_username']

    def payload(actions):
        data = request.get_json(silent=True)
        if not isinstance(data,dict) or not isinstance(data.get('action'),str):
            abort(400)
        required=actions.get(data['action'])
        if required is None or set(data)!={'action',*required}:
            abort(400)
        return data

    @bp.errorhandler(ValueError)
    def invalid(error):
        return jsonify(message=str(error)),400

    @bp.errorhandler(PermissionError)
    def forbidden(error):
        return jsonify(message=str(error)),403

    @bp.get('/admin/ble-beacons')
    def page():
        catalog, actor = context()
        catalog.inventory(actor)
        return render_template('admin/ble-beacons.html', admin_page=True, is_super=True)

    @bp.route('/admin/api/ble-beacons',methods=['GET','POST'])
    def inventory():
        catalog, actor = context()
        if request.method=='POST':
            data=payload({'create':('id','name'),'rename':('id','name'),'delete':('id',),'release':('id',)})
            catalog.update_inventory(actor,data.get('action'),data.get('id'),data.get('name'))
        return jsonify(beacons=catalog.inventory(actor))

    @bp.route('/admin/api/branches/<int:branch_id>/ble',methods=['GET','POST'])
    def branch(branch_id):
        catalog, actor = context()
        if request.method=='POST':
            gate=('stable_id','gate_id','id')
            data=payload({'configure':('enabled',),'bind':gate,'detach':gate,'toggle':(*gate,'enabled')})
            catalog.update_branch(actor,branch_id,data)
        return jsonify(catalog.branch(actor,branch_id))

    return bp
