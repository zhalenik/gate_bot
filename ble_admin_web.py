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
            data=payload({'create':('id','bind_code'),'change_code':('id','bind_code'),'delete':('id',),'release':('id',)})
            catalog.update_inventory(actor,data['action'],data['id'],data.get('bind_code'))
        return jsonify(beacons=catalog.inventory(actor))

    @bp.route('/admin/api/ble-locations',methods=['GET','POST'])
    def locations():
        catalog, actor = context()
        if request.method == 'POST':
            fields = ('name','param1','param2','param3')
            catalog.update_location(actor,payload({'create':fields,'edit':('id',*fields),'delete':('id',)}))
        return jsonify(locations=catalog.locations(actor))

    @bp.route('/admin/api/branches/<int:branch_id>/ble',methods=['GET','POST'])
    def branch(branch_id):
        catalog, actor = context()
        if request.method=='POST':
            gate=('stable_id','gate_id','bind_code')
            placement=(*gate,'name','location_id')
            data=payload({'configure':('enabled',),'bind':placement,'edit':placement,
                          'detach':gate,'toggle':(*gate,'enabled'),
                          'bind_reset':('bind_code','name'),'edit_reset':('bind_code','name'),
                          'toggle_reset':('bind_code','enabled'),'detach_reset':('bind_code',)})
            catalog.update_branch(actor,branch_id,data)
        return jsonify(catalog.branch(actor,branch_id))

    return bp
