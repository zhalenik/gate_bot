"""Canonical QR for a physical dial number and branch-scoped membership of that QR."""
import secrets

from physical_gates import physical_gate_phone, physical_gate_routes


class SharedGateQR:
    def __init__(self, branches, clock):
        self.branches, self.clock = branches, clock

    @staticmethod
    def setup(db):
        db.execute('CREATE TABLE IF NOT EXISTS physical_qr(phone TEXT PRIMARY KEY,token TEXT NOT NULL UNIQUE,enabled INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS physical_qr_aliases(token TEXT PRIMARY KEY,phone TEXT NOT NULL REFERENCES physical_qr(phone))')
        db.execute('CREATE TABLE IF NOT EXISTS physical_qr_sessions(token_hash TEXT PRIMARY KEY,gate_phone TEXT NOT NULL,phone TEXT NOT NULL,expires REAL NOT NULL)')

    def group(self, db, gate, *, create=False):
        phone=physical_gate_phone(gate)
        row=db.execute('SELECT * FROM physical_qr WHERE phone=?',(phone,)).fetchone()
        if row:
            return row
        routes=physical_gate_routes(self.branches,phone,include_disabled=True)
        if len({branch.branch_id for branch,_ in routes})<2:
            return None
        # Adopt the oldest enabled print and pin other prints to the same
        # physical number, including after a branch changes its dial target.
        keys={(str(branch.branch_id),g.stable_id) for branch,g in routes}
        printed=[r for r in db.execute('SELECT * FROM gate_qr_links WHERE enabled=1 ORDER BY created,branch_id,gate_id')
                 if (r['branch_id'],r['gate_id']) in keys and not self.by_token(db,r['token'])]
        if not printed and not create:
            return {'phone':phone,'token':None,'enabled':False}
        token=printed[0]['token'] if printed else secrets.token_urlsafe(32)
        db.execute('INSERT INTO physical_qr VALUES(?,?,1)',(phone,token))
        if printed:
            db.execute('UPDATE gate_qr_links SET token=? WHERE token=?',(secrets.token_urlsafe(32),token))
            db.executemany('INSERT INTO physical_qr_aliases VALUES(?,?)',[(r['token'],phone) for r in printed[1:]])
        return {'phone':phone,'token':token,'enabled':True}

    @staticmethod
    def by_token(db, token):
        return db.execute('SELECT * FROM physical_qr WHERE token=? OR phone=(SELECT phone FROM physical_qr_aliases WHERE token=?)',
                          (token,token)).fetchone()

    @staticmethod
    def keep_print(db, group, row):
        if group['token'] and row and row['enabled'] and row['token']!=group['token']:
            db.execute('INSERT OR IGNORE INTO physical_qr_aliases VALUES(?,?)',(row['token'],group['phone']))

    def routes(self, db, group):
        if not group['enabled']:
            return []
        disabled={(r[0],r[1]) for r in db.execute('SELECT branch_id,gate_id FROM gate_qr_links WHERE enabled=0')}
        by_branch={}
        for branch,gate in physical_gate_routes(self.branches,group['phone']):
            if (str(branch.branch_id),gate.stable_id) not in disabled:
                by_branch.setdefault(branch.branch_id,(branch,gate))
        return list(by_branch.values())

    def manage(self, db, group, branch, gate, action, is_super):
        key=(str(branch.branch_id),gate.stable_id)
        row=db.execute('SELECT enabled FROM gate_qr_links WHERE branch_id=? AND gate_id=?',key).fetchone()
        local_enabled=not row or bool(row[0])
        if action=='rotate' and not is_super:
            raise PermissionError('Заменить общий QR-код может только администрация сервиса.')
        if action in ('rotate','revoke') and is_super and group['token']:
            # Retire aliases as well as the canonical token.
            db.execute('UPDATE gate_qr_links SET token=lower(hex(randomblob(32))) WHERE token IN (SELECT token FROM physical_qr_aliases WHERE phone=?)',(group['phone'],))
            db.execute('DELETE FROM physical_qr_aliases WHERE phone=?',(group['phone'],))
            for owner,route in physical_gate_routes(self.branches,group['phone'],include_disabled=True):
                db.execute('UPDATE gate_qr_links SET token=? WHERE branch_id=? AND gate_id=?',
                           (secrets.token_urlsafe(32),str(owner.branch_id),route.stable_id))
            db.execute('UPDATE physical_qr SET token=?,enabled=? WHERE phone=?',
                       (secrets.token_urlsafe(32),int(action=='rotate'),group['phone']))
        elif action in ('revoke','create') and group['token']:
            if action=='create' and not group['enabled']:
                if not is_super:
                    raise PermissionError('Общий QR-код отключён администрацией сервиса.')
                db.execute('UPDATE physical_qr SET enabled=1 WHERE phone=?',(group['phone'],))
            local_enabled=action=='create'
            now=self.clock()
            db.execute('INSERT INTO gate_qr_links VALUES(?,?,?,?,?,?) ON CONFLICT(branch_id,gate_id) DO UPDATE SET '
                       'token=CASE WHEN excluded.enabled=1 AND gate_qr_links.enabled=0 THEN excluded.token ELSE gate_qr_links.token END,'
                       'enabled=excluded.enabled,updated=excluded.updated',
                       (*key,secrets.token_urlsafe(32),int(local_enabled),now,now))
        current=db.execute('SELECT * FROM physical_qr WHERE phone=?',(group['phone'],)).fetchone()
        enabled=bool(current and current['enabled'] and local_enabled)
        return {'shared':True,'can_rotate':is_super,'global_revoke':is_super,'can_create':not current or bool(current['enabled']) or is_super,
                'enabled':enabled,'raw':current['token'] if enabled else None}
