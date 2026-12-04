"""Immutable registration documents and proof of each separate affirmative choice."""
import hashlib
import json
from pathlib import Path
import re
import time


TITLES = {
    'admin-privacy': 'Согласие администратора на обработку персональных данных',
    'terms': 'Пользовательское соглашение GateBot',
    'policy': 'Политика обработки персональных данных',
    'client-privacy': 'Согласие клиента на обработку персональных данных',
    'person-privacy': 'Согласие на обработку данных в личном кабинете GateBot',
}
ADMIN_DOCS = ('admin-privacy', 'terms')
CLIENT_DOCS = ('client-privacy', 'terms')
PERSON_DOCS = ('person-privacy', 'terms')
MAX_SIZE = 5 * 1024 * 1024

# Public beta.3 defaults in Linux and Windows checkouts. Only these bundled
# editions are superseded automatically, never a document uploaded by its owner.
PREVIOUS_DEFAULTS = {
    'terms': {'7cd439fed858e6471f55225c65fa8cabf669f20374a24a85c9100210a069651e',
              '2f514602c6552484c7ebcbc27bfd2b1b0765a09f63769e7c3e7c92aecda5b8e2'},
    'admin-privacy': {'442b76f9b7ae3f1e3fd8bc518901943c016897553136d640f55c91532a828775',
                      'ba7d2d5e72f8084abc72500005d667eb49f145e42768cfd0758781aa1aeb928e'},
    'client-privacy': {'9e50c5267bd1a7c17920415fa9eefc380c5baca03687d60e31156f3a244addfc',
                       '1ae2f62a777de1eb5c50a989ef40e102950e8769d7441ee23ca6d69efc82a0b6'},
    'person-privacy': {'17e1529e61d507e975e1df84bfb27b9cb6d38282a27b7e68b3393133c751b4d6',
                       '68e16baea7a6f989be4303232eec4cff4232a143e0ec861535050c467d81a718'},
}


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS registration_documents(
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, filename TEXT NOT NULL,
        media TEXT NOT NULL, digest TEXT NOT NULL, content BLOB NOT NULL,
        published REAL NOT NULL, author TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS registration_documents_kind ON registration_documents(kind,id)')
    db.execute('''CREATE TABLE IF NOT EXISTS registration_consent(
        challenge TEXT NOT NULL, document_id INTEGER NOT NULL REFERENCES registration_documents(id),
        flow TEXT NOT NULL, branch_id TEXT NOT NULL, presented REAL NOT NULL,
        accepted REAL, phone TEXT, participant TEXT, verification_channel TEXT,
        PRIMARY KEY(challenge,document_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS pending_registration_consent ON registration_consent(presented) WHERE accepted IS NULL')
    existing = {row['kind']:row for row in db.execute(
        'SELECT kind,author,digest FROM registration_documents WHERE id IN (SELECT max(id) FROM registration_documents GROUP BY kind)')}
    for kind in TITLES:
        latest = existing.get(kind)
        if latest and (latest['author']!='GateBot' or latest['digest'] not in PREVIOUS_DEFAULTS.get(kind,())):
            continue
        file = Path(__file__).parent / 'resources' / 'legal' / (kind + '.txt')
        publish(db, kind, file.name, file.read_bytes(), 'GateBot')


def publish(db, kind, filename, content, actor):
    if kind not in TITLES:
        raise ValueError('Неизвестный вид документа')
    if not content or len(content) > MAX_SIZE:
        raise ValueError('Выберите документ размером до 5 МБ')
    name = Path(str(filename).replace('\\', '/')).name[:120]
    if name.lower().endswith('.txt'):
        try:
            value = content.decode('utf-8-sig').strip()
        except UnicodeDecodeError:
            raise ValueError('Сохраните текст в кодировке UTF-8') from None
        if not value or re.search(r'[\x00-\x08\x0b-\x0c\x0e-\x1f]', value):
            raise ValueError('В файле должен быть текст документа')
        media = 'text/plain'
    elif name.lower().endswith('.pdf') and re.match(rb'%PDF-[12]\.[0-9]', content) and b'%%EOF' in content[-2048:]:
        media = 'application/pdf'
    else:
        raise ValueError('Выберите PDF или текстовый файл UTF-8')
    digest = hashlib.sha256(content).hexdigest()
    last = db.execute('SELECT id,digest FROM registration_documents WHERE kind=? ORDER BY id DESC LIMIT 1', (kind,)).fetchone()
    if last and last['digest'] == digest:
        return last['id']
    return db.execute('INSERT INTO registration_documents(kind,filename,media,digest,content,published,author) VALUES(?,?,?,?,?,?,?)',
                      (kind, name, media, digest, content, time.time(), actor)).lastrowid


def current(db, kinds):
    result = []
    for kind in kinds:
        row = db.execute('SELECT id,media FROM registration_documents WHERE kind=? ORDER BY id DESC LIMIT 1', (kind,)).fetchone()
        result.append({'kind': kind, 'title': TITLES[kind], 'version': row['id'], 'media': row['media'],
                       'url': f"/documents/{kind}/{row['id']}"})
    for item in result:
        if item['kind'].endswith('-privacy'):
            item['policy'] = current(db, ('policy',))[0]
    return result


def choices(db, flow, value):
    if flow in {'native','person_registration'}:
        kinds = PERSON_DOCS
    else:
        kinds = CLIENT_DOCS if flow == 'branch_qr' else ADMIN_DOCS
    expected = {item['kind']: item['version'] for item in current(db, kinds)}
    if not isinstance(value, dict) or set(value) != set(expected) or any(type(v) is not int for v in value.values()):
        raise ValueError('Ознакомьтесь с документами и отметьте согласие перед получением кода')
    if expected != value:
        raise ValueError('Редакция документа изменилась. Обновите страницу, прочитайте документ и запросите новый код.')
    return expected


def reserve(db, flow, value, challenge, branch, stamp):
    versions = choices(db, flow, value)
    db.execute('DELETE FROM registration_consent WHERE accepted IS NULL AND presented < ?', (stamp - 86400,))
    db.executemany('INSERT INTO registration_consent(challenge,document_id,flow,branch_id,presented) VALUES(?,?,?,?,?)',
                   [(challenge, version, flow, '' if branch is None else str(branch), stamp) for version in versions.values()])


def confirm(db, flow, value, otp, participant, stamp):
    versions = choices(db, flow, value)
    records = db.execute('SELECT document_id FROM registration_consent WHERE challenge=? AND flow=? AND accepted IS NULL',
                         (otp['id'], flow))
    recorded = {row['document_id'] for row in records}
    if recorded != set(versions.values()):
        raise ValueError('Запросите новый код для подтверждения выбранных документов')
    delivery = json.loads(otp['delivery'] or '{}')
    channel = 'test_redirect' if delivery.get('_development_redirect') else delivery.get('channel', 'sms')
    db.execute('UPDATE registration_consent SET accepted=?,phone=?,participant=?,verification_channel=? WHERE challenge=? AND flow=?',
               (stamp, otp['phone'], participant, channel, otp['id'], flow))
