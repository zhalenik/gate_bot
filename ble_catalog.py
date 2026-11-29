"""Beacon inventory, physical placement and branch-local activation."""
import re
import secrets
import sqlite3

from ble_schema import initialize, generate_code, OFFICE
from physical_gates import physical_gate_phone, physical_gate_routes


def beacon_id(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 80 or not value.isprintable():
        raise ValueError('Введите Beacon ID длиной от 1 до 80 символов')
    return value.strip()


def bind_code(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9]{4,12}', value.strip()):
        raise ValueError('Код привязки должен содержать от 4 до 12 латинских букв или цифр')
    return value.strip().upper()


def field(value, maximum, *, required=True):
    if not isinstance(value, str) or (value and not value.isprintable()) or len(value.strip()) > maximum:
        raise ValueError('Проверьте длину и содержимое поля')
    if required and not value.strip():
        raise ValueError('Введите название')
    return value.strip()


class BleCatalog:
    def __init__(self, identity, billing, branches):
        self.identity, self.store = identity, identity.product
        self.billing, self.branches = billing, branches
        with self.store.connect() as db:
            initialize(db)

    def _super(self, db, actor):
        if self.identity._admin(db, actor).get('is_super') is not True:
            raise PermissionError('Недостаточно прав для управления каталогом BLE-меток')

    def inventory(self, actor):
        with self.store.connect() as db:
            self._super(db, actor)
            return [dict(row) for row in db.execute("""SELECT b.id,b.bind_code,g.phone,g.branch_id FROM ble_beacons b
                LEFT JOIN ble_bindings g ON g.beacon_id=b.id ORDER BY b.bind_code""")]

    def update_inventory(self, actor, action, identifier, code=None):
        with self.store.connect() as db:
            self._super(db, actor)
            identifier = beacon_id(identifier)
            existing = db.execute('SELECT 1 FROM ble_beacons WHERE id=?', (identifier,)).fetchone()
            if action == 'create' and existing:
                raise ValueError('Такой Beacon ID уже зарегистрирован')
            if action != 'create' and not existing:
                raise ValueError('Метка не найдена')
            if action in ('create', 'change_code'):
                code = generate_code(db) if code in (None, '') else bind_code(code)
                try:
                    if action == 'create':
                        db.execute('INSERT INTO ble_beacons(id,bind_code) VALUES(?,?)', (identifier,code))
                    else:
                        db.execute('UPDATE ble_beacons SET bind_code=? WHERE id=?', (code,identifier))
                except sqlite3.IntegrityError as exc:
                    raise ValueError('Этот код привязки уже используется') from exc
            elif action == 'release':
                db.execute('DELETE FROM ble_bindings WHERE beacon_id=?', (identifier,))
            elif action == 'delete':
                db.execute('DELETE FROM ble_beacons WHERE id=?', (identifier,))
            else:
                raise ValueError('Неизвестное действие')

    def locations(self, actor):
        with self.store.connect() as db:
            self._super(db, actor)
            return [dict(r) for r in db.execute('SELECT * FROM ble_locations ORDER BY rowid')]

    def update_location(self, actor, data):
        with self.store.connect() as db:
            self._super(db, actor)
            action = data['action']
            identifier = data.get('id') if action != 'create' else secrets.token_hex(8)
            if not isinstance(identifier, str) or len(identifier) > 80:
                raise ValueError('Расположение не найдено')
            current = db.execute('SELECT * FROM ble_locations WHERE id=?', (identifier,)).fetchone()
            if action != 'create' and not current:
                raise ValueError('Расположение не найдено')
            if action == 'delete':
                if identifier == OFFICE:
                    raise ValueError('Это постоянное расположение меток сброса')
                try:
                    db.execute('DELETE FROM ble_locations WHERE id=?', (identifier,))
                except sqlite3.IntegrityError as exc:
                    raise ValueError('Сначала измените расположение привязанных меток') from exc
                return
            name = field(data.get('name'), 100)
            if identifier == OFFICE and name != current['name']:
                raise ValueError('У меток сброса постоянное расположение «В офисе/салоне»')
            params = [field(data.get(k, ''), 200, required=False) for k in ('param1','param2','param3')]
            if any(r['id'] != identifier and r['name'].casefold() == name.casefold()
                   for r in db.execute('SELECT id,name FROM ble_locations')):
                raise ValueError('Расположение с таким названием уже существует')
            db.execute("""INSERT INTO ble_locations(id,name,param1,param2,param3) VALUES(?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,param1=excluded.param1,
                param2=excluded.param2,param3=excluded.param3""", (identifier,name,*params))

    @staticmethod
    def _enabled(db, branch_id):
        return bool(db.execute('SELECT 1 FROM ble_branch_settings WHERE branch_id=? AND enabled=1',
                               (str(branch_id),)).fetchone())

    @staticmethod
    def _placements(db, branch_id, phone):
        rows = db.execute("""SELECT b.bind_code, COALESCE(s.name,g.name) AS name,
                COALESCE(s.location_id,g.location_id) AS location_id, s.state
            FROM ble_bindings g JOIN ble_beacons b ON b.id=g.beacon_id
            LEFT JOIN ble_branch_beacons s ON s.branch_id=? AND s.beacon_id=b.id
            WHERE ((g.phone=? AND g.branch_id IS NULL) OR (? IS NULL AND g.branch_id=?))
                AND (s.state IS NULL OR s.state<>'removed') ORDER BY name COLLATE NOCASE,b.bind_code""",
            (branch_id,phone,phone,branch_id))
        return [{'bind_code':r['bind_code'], 'name':r['name'], 'location_id':r['location_id'],
                 'enabled':r['state'] != 'off'} for r in rows]

    def branch(self, actor, branch_id):
        branch_id = str(branch_id)
        with self.store.connect() as db:
            self.identity._scope(db, actor, branch_id)
            entitled = self.billing.plan_feature(db, branch_id, 'ble_enabled')
            result = {'entitled':entitled, 'enabled':entitled and self._enabled(db,branch_id),
                      'gates':[], 'locations':[], 'reset_beacons':[]}
            if entitled:
                result['locations'] = [dict(r) for r in db.execute('SELECT id,name FROM ble_locations ORDER BY rowid')]
                result['reset_beacons'] = self._placements(db, branch_id, None)
                for gate in self.branches.get_branch(branch_id).buttons:
                    phone = physical_gate_phone(gate)
                    if phone:
                        result['gates'].append({'stable_id':gate.stable_id, 'gate_id':gate.id, 'label':gate.label,
                                                'beacons':self._placements(db, branch_id, phone)})
            return result

    def update_branch(self, actor, branch_id, data):
        branch_id = str(branch_id)
        with self.store.connect() as db:
            self.identity._scope(db,actor,branch_id)
            action = data.get('action')
            if action == 'configure' and type(data.get('enabled')) is not bool:
                raise ValueError('Выберите состояние BLE-меток')
            if not self.billing.plan_feature(db,branch_id,'ble_enabled') and not (action=='configure' and not data['enabled']):
                raise PermissionError('Чтобы использовать BLE-метки, подключите тариф с этой возможностью.')
            if action == 'configure':
                db.execute('INSERT INTO ble_branch_settings VALUES(?,?) ON CONFLICT(branch_id) DO UPDATE SET enabled=excluded.enabled',
                           (branch_id,int(data['enabled'])))
                return

            reset = action in ('bind_reset','edit_reset','toggle_reset','detach_reset')
            action = action.removesuffix('_reset')
            phone = None
            if not reset:
                gate = next((g for g in self.branches.get_branch(branch_id).buttons if g.stable_id == data.get('stable_id')), None)
                phone = physical_gate_phone(gate) if gate else None
                if not phone:
                    raise ValueError('Выберите действующие ворота этого филиала')
                if data.get('gate_id') != gate.id:
                    raise ValueError('Номер ворот изменился. Обновите настройки филиала.')
            row = db.execute('SELECT id FROM ble_beacons WHERE bind_code=?', (bind_code(data.get('bind_code')),)).fetchone()
            if not row:
                raise ValueError('Метка с таким кодом привязки не найдена')
            identifier = row['id']
            binding = db.execute('SELECT phone,branch_id FROM ble_bindings WHERE beacon_id=?',(identifier,)).fetchone()
            belongs = binding and binding['branch_id'] == (branch_id if reset else None) and binding['phone'] == phone
            if binding and not belongs:
                raise ValueError('Метка уже привязана к другим воротам или филиалу')
            if not belongs and action != 'bind':
                raise ValueError('Метка здесь не привязана')
            override = db.execute('SELECT state FROM ble_branch_beacons WHERE branch_id=? AND beacon_id=?',
                                  (branch_id,identifier)).fetchone()
            if override and override['state'] == 'removed' and action != 'bind':
                raise ValueError('Сначала привяжите метку по коду')
            if action in ('bind','edit'):
                name = field(data.get('name'),100)
                location = OFFICE if reset else data.get('location_id')
                if not reset and (not isinstance(location,str) or location == OFFICE or not db.execute('SELECT 1 FROM ble_locations WHERE id=?',(location,)).fetchone()):
                    raise ValueError('Выберите расположение метки у ворот')
                if not binding:
                    db.execute('INSERT INTO ble_bindings(beacon_id,phone,branch_id,name,location_id) VALUES(?,?,?,?,?)',
                               (identifier,phone,branch_id if reset else None,name,location))
                elif reset:
                    db.execute('UPDATE ble_bindings SET name=? WHERE beacon_id=?',(name,identifier))
                else:
                    # Shared physical defaults stay with the gate. An admin edits only this branch.
                    db.execute("""INSERT INTO ble_branch_beacons(branch_id,beacon_id,state,name,location_id) VALUES(?,?,'on',?,?)
                        ON CONFLICT(branch_id,beacon_id) DO UPDATE SET name=excluded.name,location_id=excluded.location_id,
                        state=CASE WHEN state='removed' THEN 'on' ELSE state END""", (branch_id,identifier,name,location))
                return
            if action == 'detach' and reset:
                db.execute('DELETE FROM ble_bindings WHERE beacon_id=?',(identifier,))
                return
            if action == 'detach':
                state = 'removed'
            elif action == 'toggle' and type(data.get('enabled')) is bool:
                state = 'on' if data['enabled'] else 'off'
            else:
                raise ValueError('Неизвестное действие с меткой')
            db.execute("""INSERT INTO ble_branch_beacons(branch_id,beacon_id,state) VALUES(?,?,?)
                ON CONFLICT(branch_id,beacon_id) DO UPDATE SET state=excluded.state""", (branch_id,identifier,state))

    def branch_ids_for(self, identifier):
        with self.store.connect() as db:
            binding = db.execute('SELECT phone FROM ble_bindings WHERE beacon_id=? AND phone IS NOT NULL',
                                 (beacon_id(identifier),)).fetchone()
            return {str(branch.branch_id) for branch,_ in physical_gate_routes(
                self.branches,binding['phone'],include_disabled=True)} if binding else set()

    def resolve(self, identifier):
        identifier = beacon_id(identifier)
        with self.store.connect() as db:
            binding = db.execute('SELECT phone FROM ble_bindings WHERE beacon_id=? AND phone IS NOT NULL',(identifier,)).fetchone()
            if not binding:
                return []
            result = []
            for branch,gate in physical_gate_routes(self.branches,binding['phone']):
                branch_id = str(branch.branch_id)
                if self.allows(db,identifier,branch_id,gate):
                    result.append({'branch_id':branch_id,'stable_id':gate.stable_id,'gate_id':gate.id,'label':gate.label})
            return result

    def allows(self, db, identifier, branch_id, gate):
        binding = db.execute("""SELECT 1 FROM ble_bindings b JOIN ble_branch_settings s ON s.branch_id=?
            WHERE b.beacon_id=? AND b.phone=? AND s.enabled=1 AND NOT EXISTS
            (SELECT 1 FROM ble_branch_beacons o WHERE o.branch_id=s.branch_id AND o.beacon_id=b.beacon_id AND o.state<>'on')""",
            (str(branch_id),identifier,physical_gate_phone(gate))).fetchone()
        return bool(binding and self.billing.plan_feature(db,branch_id,'ble_enabled'))
