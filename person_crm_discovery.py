"""Reconcile a verified registration against each connected salon, outside the login request."""
from datetime import datetime, timezone
import hashlib
import math
import re

from identity_service import valid_phone
from link_manager import LinkManager
from storage.sql_documents import read_document, write_document


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS person_crm_discovery(
        phone TEXT NOT NULL, branch TEXT NOT NULL, due REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(phone,branch))''')
    db.execute('CREATE INDEX IF NOT EXISTS person_discovery_due ON person_crm_discovery(due)')


def schedule(db, phone):
    setup(db)
    branches = read_document(db, 'branches.json')
    db.executemany('INSERT OR IGNORE INTO person_crm_discovery(phone,branch,due) VALUES(?,?,0)',
                   [(phone, key) for key, branch in branches.items() if _enabled(branch)])


def progress(db, phone, now):
    """Public-facing progress contains no branch identifiers, contacts or CRM payloads."""
    from storage import config
    count, due, attempts = db.execute(
        'SELECT count(*),min(due),sum(attempts) FROM person_crm_discovery WHERE phone=?', (phone,)).fetchone()
    if not count:
        return {'state': 'done', 'version': 'done', 'delay': 0}
    delay = max(3, math.ceil(due - now) + 1) if config.YCLIENTS_ENABLED else 300
    state = 'deferred' if delay > 15 else 'searching'
    # A worker commits the match and removes or reschedules its task in one transaction.
    version = hashlib.sha256(f'{count}/{due}/{attempts}/{state}'.encode()).hexdigest()[:16]
    return {'state': state, 'version': version, 'delay': delay}


def _enabled(branch):
    return bool(branch and branch.get('enabled', True) and branch.get('yclients_enabled', True)
                and branch.get('yclients_marketplace_state') not in ('uninstalled', 'frozen'))


def _candidate(rows, phone):
    matches = []
    seen, repeated = set(), set()
    for row in rows:
        identifier = str(row.get('id', ''))
        if not re.fullmatch(r'[1-9][0-9]{0,15}', identifier):
            continue
        if identifier in seen:
            repeated.add(identifier)
        seen.add(identifier)
        try:
            if valid_phone(row.get('phone')) == phone:
                matches.append(row)
        except ValueError:
            continue
    return matches[0] if len(matches) == 1 and str(matches[0]['id']) not in repeated else None


def apply_matches(db, phone, branch, client, staff):
    from phone_people import card_phone
    links = read_document(db, 'links.json')
    regular = {k:v for k,v in links.items() if str(v.get('branch_id')) == branch and not v.get('is_temporary')}
    matches = [v for v in regular.values() if card_phone(v) == phone]
    if len(matches) > 1 or not (client or staff):
        return
    for source, field in ((client, 'id_ycl'), (staff, 'yc_staff_id')):
        if source and any(str(c.get(field)) == str(source['id']) and card_phone(c) != phone for c in regular.values()):
            return
        if source and matches and matches[0].get(field) not in ('', None) and str(matches[0][field]) != str(source['id']):
            return
    if matches:
        card = matches[0]
    else:
        card = {'phone':phone,'branch_id':int(branch),'created':datetime.now(timezone.utc).isoformat(),
                'is_temporary':False,'mailing_enabled':bool(client),'gate_access':False,'access_source':'manual',
                'access_expires':None,'admin_blocked':False,'id_ycl':None,'tg_id':None,'max_id':None}
        links[LinkManager.generate_token(links,db)] = card
    if client:
        card['id_ycl'] = client['id']
    if staff:
        card['yc_staff_id'] = staff['id']
        if not card.get('role_override'):
            card['client_role'] = 'employee'
    for field, attr in [('user_name','name'),('email','email')]:
        if not card.get(field) and not (field == 'email' and card.get('email_override')):
            card[field] = (client or {}).get(attr) or (staff or {}).get(attr) or ''
    write_document(db,'links.json',links)


def _revision(worker, db, branch, phone):
    info = read_document(db, 'branches.json').get(branch)
    if not _enabled(info):
        return None
    if not db.execute('SELECT 1 FROM phone_people WHERE phone=? AND registered_at IS NOT NULL', (phone,)).fetchone():
        return None
    if not worker.sync._availability(db,branch)['ready']:
        return None
    return info.get('yclients_sync_revision', 0)


def process_next(worker):
    from storage import config
    if not config.YCLIENTS_ENABLED:
        return
    with worker.store.connect() as db:
        row = db.execute('SELECT * FROM person_crm_discovery WHERE due<=? ORDER BY due,branch LIMIT 1',
                         (worker.clock(),)).fetchone()
        if not row:
            return
        phone, branch = row['phone'], row['branch']
        revision = _revision(worker, db, branch, phone)
        if revision is None:
            db.execute('DELETE FROM person_crm_discovery WHERE phone=? AND branch=?',(phone,branch))
            return
    client = staff = None
    failed = False
    try:
        client = _candidate(worker.sync.crm.find_clients_by_phone(branch,phone), phone)
    except Exception:
        failed = True
    with worker.store.connect() as db:
        if not config.YCLIENTS_ENABLED or _revision(worker, db, branch, phone) != revision:
            return
    try:
        staff = _candidate(worker.sync.crm.staff_for_branch(branch), phone)
    except Exception:
        failed = True
    with worker.store.connect() as db:
        if not config.YCLIENTS_ENABLED or _revision(worker, db, branch, phone) != revision:
            return
        apply_matches(db,phone,branch,client,staff)
        if failed:
            delay = min(3600, 60 * 2 ** min(6,row['attempts']))
            db.execute('UPDATE person_crm_discovery SET due=?,attempts=attempts+1 WHERE phone=? AND branch=?',
                       (worker.clock()+delay,phone,branch))
            return
        db.execute('DELETE FROM person_crm_discovery WHERE phone=? AND branch=?',(phone,branch))
