"""Storage for the BLE inventory, physical placement and branch overrides."""
import secrets


OFFICE = 'office'
CODE_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'


def generate_code(db):
    while True:
        code = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(7))
        if not db.execute('SELECT 1 FROM ble_beacons WHERE bind_code=?', (code,)).fetchone():
            return code


def initialize(db):
    old = 'name' in {r['name'] for r in db.execute('PRAGMA table_info(ble_beacons)')}
    first = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ble_locations'").fetchone()
    if old:
        for table in ('ble_branch_beacons', 'ble_bindings', 'ble_beacons'):
            db.execute(f'ALTER TABLE {table} RENAME TO {table}_old')
        db.execute('DROP INDEX IF EXISTS ble_bindings_phone')

    db.execute("""CREATE TABLE IF NOT EXISTS ble_locations(
        id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
        param1 TEXT NOT NULL DEFAULT '', param2 TEXT NOT NULL DEFAULT '', param3 TEXT NOT NULL DEFAULT '')""")
    if first:
        db.executemany('INSERT INTO ble_locations(id,name) VALUES(?,?)', (
            ('gate', 'На воротах/шлагбауме'), ('parking', 'На парковке'),
            ('street', 'За воротами (на улице)'), (OFFICE, 'В офисе/салоне')))
    db.execute("""CREATE TABLE IF NOT EXISTS ble_beacons(
        id TEXT PRIMARY KEY, bind_code TEXT NOT NULL COLLATE NOCASE UNIQUE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS ble_bindings(
        beacon_id TEXT PRIMARY KEY REFERENCES ble_beacons(id) ON DELETE CASCADE,
        phone TEXT, branch_id TEXT, name TEXT NOT NULL,
        location_id TEXT NOT NULL REFERENCES ble_locations(id),
        CHECK((phone IS NOT NULL AND branch_id IS NULL AND location_id <> 'office') OR
              (phone IS NULL AND branch_id IS NOT NULL AND location_id = 'office')))""")
    db.execute('CREATE INDEX IF NOT EXISTS ble_bindings_phone ON ble_bindings(phone)')
    db.execute('CREATE INDEX IF NOT EXISTS ble_bindings_branch ON ble_bindings(branch_id)')
    db.execute('CREATE TABLE IF NOT EXISTS ble_branch_settings(branch_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL)')
    db.execute("""CREATE TABLE IF NOT EXISTS ble_branch_beacons(
        branch_id TEXT NOT NULL, beacon_id TEXT NOT NULL REFERENCES ble_bindings(beacon_id) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK(state IN ('on','off','removed')),
        name TEXT, location_id TEXT REFERENCES ble_locations(id), PRIMARY KEY(branch_id,beacon_id))""")

    if old:
        for r in db.execute('SELECT id FROM ble_beacons_old').fetchall():
            db.execute('INSERT INTO ble_beacons VALUES(?,?)', (r['id'], generate_code(db)))
        db.execute("""INSERT INTO ble_bindings(beacon_id,phone,name,location_id)
            SELECT g.beacon_id,g.phone,b.name,'gate' FROM ble_bindings_old g JOIN ble_beacons_old b ON b.id=g.beacon_id""")
        db.execute('INSERT INTO ble_branch_beacons(branch_id,beacon_id,state) SELECT branch_id,beacon_id,state FROM ble_branch_beacons_old')
        for table in ('ble_branch_beacons', 'ble_bindings', 'ble_beacons'):
            db.execute(f'DROP TABLE {table}_old')
