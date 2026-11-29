"""Beacon inventory, physical gate bindings and branch-local activation."""
from physical_gates import physical_gate_phone, physical_gate_routes


def beacon_id(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 80 or not value.isprintable():
        raise ValueError('Введите Beacon ID длиной от 1 до 80 символов')
    return value.strip()


class BleCatalog:
    def __init__(self, identity, billing, branches):
        self.identity, self.store = identity, identity.product
        self.billing, self.branches = billing, branches
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS ble_beacons(id TEXT PRIMARY KEY,name TEXT NOT NULL)')
            # A device can identify just one physical gate. Branches sharing that
            # gate inherit its beacons, including branches created in the future.
            db.execute('CREATE TABLE IF NOT EXISTS ble_bindings(beacon_id TEXT PRIMARY KEY REFERENCES ble_beacons(id) ON DELETE CASCADE,phone TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS ble_bindings_phone ON ble_bindings(phone)')
            db.execute('CREATE TABLE IF NOT EXISTS ble_branch_settings(branch_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS ble_branch_beacons(branch_id TEXT NOT NULL,beacon_id TEXT NOT NULL REFERENCES ble_bindings(beacon_id) ON DELETE CASCADE,'
                       "state TEXT NOT NULL CHECK(state IN ('off','removed')), PRIMARY KEY(branch_id,beacon_id))")

    def _super(self, db, actor):
        if self.identity._admin(db, actor).get('is_super') is not True:
            raise PermissionError('Недостаточно прав для управления каталогом BLE-меток')

    def inventory(self, actor):
        with self.store.connect() as db:
            self._super(db, actor)
            return [dict(row) for row in db.execute('SELECT b.id,b.name,g.phone FROM ble_beacons b LEFT JOIN ble_bindings g ON g.beacon_id=b.id ORDER BY b.name COLLATE NOCASE,b.id')]

    def update_inventory(self, actor, action, identifier, name=None):
        with self.store.connect() as db:
            self._super(db, actor)
            identifier = beacon_id(identifier)
            existing = db.execute('SELECT 1 FROM ble_beacons WHERE id=?',(identifier,)).fetchone()
            if action != 'create' and not existing:
                raise ValueError('Метка не найдена')
            if action in ('create','rename'):
                if not isinstance(name,str) or not name.strip() or len(name.strip())>100 or not name.isprintable():
                    raise ValueError('Введите название длиной от 1 до 100 символов')
                if action == 'create':
                    if existing:
                        raise ValueError('Такой Beacon ID уже зарегистрирован')
                    db.execute('INSERT INTO ble_beacons VALUES(?,?)',(identifier,name.strip()))
                else:
                    db.execute('UPDATE ble_beacons SET name=? WHERE id=?',(name.strip(),identifier))
            elif action == 'release':
                db.execute('DELETE FROM ble_bindings WHERE beacon_id=?',(identifier,))
            elif action == 'delete':
                db.execute('DELETE FROM ble_beacons WHERE id=?',(identifier,))
            else:
                raise ValueError('Неизвестное действие')

    @staticmethod
    def _enabled(db, branch_id):
        return bool(db.execute('SELECT 1 FROM ble_branch_settings WHERE branch_id=? AND enabled=1',(str(branch_id),)).fetchone())

    def branch(self, actor, branch_id):
        with self.store.connect() as db:
            self.identity._scope(db, actor, branch_id)
            entitled = self.billing.plan_feature(db, branch_id, 'ble_enabled')
            gates = []
            if entitled:
                for gate in self.branches.get_branch(branch_id).buttons:
                    phone = physical_gate_phone(gate)
                    if not phone:
                        continue
                    rows = db.execute('SELECT b.id,b.name,s.state FROM ble_bindings g JOIN ble_beacons b ON b.id=g.beacon_id '
                                      'LEFT JOIN ble_branch_beacons s ON s.branch_id=? AND s.beacon_id=b.id '
                                      "WHERE g.phone=? AND (s.state IS NULL OR s.state<>'removed') ORDER BY b.name COLLATE NOCASE,b.id",
                                      (str(branch_id),phone))
                    gates.append({'stable_id':gate.stable_id,'gate_id':gate.id,'label':gate.label,'beacons':[
                        {'id':r['id'],'name':r['name'],'enabled':r['state'] is None} for r in rows]})
            return {'entitled':entitled, 'enabled':entitled and self._enabled(db,branch_id), 'gates':gates}

    def update_branch(self, actor, branch_id, data):
        with self.store.connect() as db:
            self.identity._scope(db,actor,branch_id)
            action=data.get('action')
            entitled=self.billing.plan_feature(db,branch_id,'ble_enabled')
            if action=='configure' and type(data.get('enabled')) is not bool:
                raise ValueError('Выберите состояние BLE-меток')
            if not entitled and not (action=='configure' and data['enabled'] is False):
                raise PermissionError('Чтобы использовать BLE-метки, подключите тариф с этой возможностью.')
            if action=='configure':
                db.execute('INSERT INTO ble_branch_settings VALUES(?,?) ON CONFLICT(branch_id) DO UPDATE SET enabled=excluded.enabled',
                           (str(branch_id),int(data['enabled'])))
                return
            branch=self.branches.get_branch(branch_id)
            gate=next((gate for gate in branch.buttons if gate.stable_id==data.get('stable_id')),None)
            phone=physical_gate_phone(gate) if gate else None
            if not phone:
                raise ValueError('Выберите действующие ворота этого филиала')
            if data.get('gate_id',gate.id)!=gate.id:
                raise ValueError('Номер ворот изменился. Обновите настройки филиала.')
            identifier=beacon_id(data.get('id'))
            binding=db.execute('SELECT phone FROM ble_bindings WHERE beacon_id=?',(identifier,)).fetchone()
            if action=='bind':
                if not db.execute('SELECT 1 FROM ble_beacons WHERE id=?',(identifier,)).fetchone():
                    raise ValueError('Метка с таким Beacon ID не найдена')
                if binding and binding['phone']!=phone:
                    raise ValueError('Метка уже привязана к другим воротам')
                db.execute('INSERT OR IGNORE INTO ble_bindings VALUES(?,?)',(identifier,phone))
                db.execute("DELETE FROM ble_branch_beacons WHERE branch_id=? AND beacon_id=? AND state='removed'",(str(branch_id),identifier))
                return
            if not binding or binding['phone']!=phone:
                raise ValueError('Метка не привязана к этим воротам')
            if action=='detach':
                state='removed'
            elif action=='toggle' and type(data.get('enabled')) is bool:
                if db.execute("SELECT 1 FROM ble_branch_beacons WHERE branch_id=? AND beacon_id=? AND state='removed'",(str(branch_id),identifier)).fetchone():
                    raise ValueError('Сначала привяжите метку по Beacon ID')
                state=None if data['enabled'] else 'off'
            else:
                raise ValueError('Неизвестное действие с меткой')
            if state:
                db.execute('INSERT INTO ble_branch_beacons VALUES(?,?,?) ON CONFLICT(branch_id,beacon_id) DO UPDATE SET state=excluded.state',
                           (str(branch_id),identifier,state))
            else:
                db.execute('DELETE FROM ble_branch_beacons WHERE branch_id=? AND beacon_id=?',(str(branch_id),identifier))

    def branch_ids_for(self, identifier):
        with self.store.connect() as db:
            binding=db.execute('SELECT phone FROM ble_bindings WHERE beacon_id=?',(beacon_id(identifier),)).fetchone()
            return {str(branch.branch_id) for branch,_ in physical_gate_routes(
                self.branches,binding['phone'],include_disabled=True)} if binding else set()

    def resolve(self, identifier):
        identifier=beacon_id(identifier)
        with self.store.connect() as db:
            binding=db.execute('SELECT phone FROM ble_bindings WHERE beacon_id=?',(identifier,)).fetchone()
            if not binding:
                return []
            result=[]
            for branch,gate in physical_gate_routes(self.branches,binding['phone']):
                branch_id=str(branch.branch_id)
                if self.allows(db,identifier,branch_id,gate):
                    result.append({'branch_id':branch_id,'stable_id':gate.stable_id,'gate_id':gate.id,'label':gate.label})
            return result

    def allows(self, db, identifier, branch_id, gate):
        binding=db.execute('''SELECT 1 FROM ble_bindings b JOIN ble_branch_settings s ON s.branch_id=?
            WHERE b.beacon_id=? AND b.phone=? AND s.enabled=1 AND NOT EXISTS
            (SELECT 1 FROM ble_branch_beacons o WHERE o.branch_id=s.branch_id AND o.beacon_id=b.beacon_id)''',
            (str(branch_id),identifier,physical_gate_phone(gate))).fetchone()
        return bool(binding and self.billing.plan_feature(db,branch_id,'ble_enabled'))
