"""A verified phone spans branch cards without combining branch roles or permissions."""
import hashlib
import json
import re
import secrets

from link_manager import normalize_phone
from storage.sql_documents import read_document, write_document


BOT_FIELDS = {'telegram':'tg_id', 'max':'max_id'}
TOKEN_PATTERN = re.compile(r'gbp_[A-Za-z0-9_-]{43}')


def card_phone(card):
    if card.get('system_phone'):
        return ''
    raw = card.get('phone')
    if not isinstance(raw,str) or not re.fullmatch(r'[+0-9\s().-]{7,64}',raw):
        return ''
    return normalize_phone(raw)


def inherit_channels(db, card, contacts):
    """Apply newly connected verified channels while preserving explicit branch preferences."""
    selected = {}
    for platform,user_id in contacts.items():
        field = BOT_FIELDS[platform]
        if not card.get(field) or str(card[field]) == user_id:
            card[field] = user_id
            selected[platform] = True
    if not selected or card.get('is_temporary') or card.get('mailing_opted_out'):
        return
    key = (card['person_id'],str(card['branch_id']))
    row = db.execute('SELECT payload FROM notification_preferences WHERE person_id=? AND branch_id=? AND audience="client"',key).fetchone()
    prefs = json.loads(row[0]) if row else {'channels':{},'auto_route_defaults':True}
    if not prefs.get('auto_route_defaults'):
        return
    prefs.setdefault('channels',{}).update(selected)
    card['mailing_enabled'] = True
    db.execute('INSERT OR REPLACE INTO notification_preferences(person_id,branch_id,audience,payload) VALUES(?,?,"client",?)',
               (*key,json.dumps(prefs)))


class PhonePeople:
    def __init__(self, identity):
        self.identity = identity
        self.store = identity.product
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS phone_people(phone TEXT PRIMARY KEY,token_hash TEXT UNIQUE)')
            db.execute('CREATE TABLE IF NOT EXISTS phone_messengers(phone TEXT NOT NULL REFERENCES phone_people(phone),'
                       'platform TEXT NOT NULL,user_id TEXT NOT NULL,PRIMARY KEY(phone,platform),UNIQUE(platform,user_id))')
            if not db.execute('SELECT 1 FROM identity_migrations WHERE name="phone_people_v1"').fetchone():
                phones={card_phone(card) for card in read_document(db,'links.json').values()}
                db.executemany('INSERT OR IGNORE INTO phone_people(phone) VALUES(?)',[(phone,) for phone in phones if phone])
                db.execute('INSERT INTO identity_migrations VALUES("phone_people_v1",?)',(identity.clock(),))

    def contacts(self, phone):
        from identity_service import valid_phone
        with self.store.connect() as db:
            return dict(db.execute('SELECT platform,user_id FROM phone_messengers WHERE phone=?',(valid_phone(phone),)))

    def bot_phone(self, platform, user_id):
        with self.store.connect() as db:
            row=db.execute('SELECT phone FROM phone_messengers WHERE platform=? AND user_id=?',(platform,str(user_id))).fetchone()
            return row[0] if row else None

    def cards(self, phone):
        from identity_service import valid_phone
        normalized=valid_phone(phone)
        with self.store.connect() as db:
            return {token:card for token,card in read_document(db,'links.json').items() if card_phone(card)==normalized}

    def bind_contact(self, platform, user_id, phone):
        from identity_service import valid_phone
        phone=valid_phone(phone)
        user_id=str(user_id)
        if platform not in BOT_FIELDS or not re.fullmatch(r'[1-9][0-9]{0,19}',user_id):
            raise ValueError('Некорректный аккаунт бота')
        with self.store.connect() as db:
            pairs=db.execute('SELECT phone,user_id FROM phone_messengers WHERE platform=? AND (phone=? OR user_id=?)',
                             (platform,phone,user_id)).fetchall()
            links=read_document(db,'links.json')
            cards=[card for card in links.values() if card_phone(card)==phone]
            field=BOT_FIELDS[platform]
            if (any(row['phone']!=phone or row['user_id']!=user_id for row in pairs)
                or any(card.get(field) and str(card[field])!=user_id for card in cards)):
                raise ValueError('Бот уже привязан к другому аккаунту. Обратитесь в поддержку GateBot')
            db.execute('INSERT OR IGNORE INTO phone_people(phone) VALUES(?)',(phone,))
            db.execute('INSERT OR IGNORE INTO phone_messengers VALUES(?,?,?)',(phone,platform,user_id))
            for token,card in links.items():
                if card_phone(card)==phone:
                    self.identity._client(db,token,card)
                    inherit_channels(db,card,{platform:user_id})
            if cards:
                write_document(db,'links.json',links)
            return len(cards)

    def authenticate(self, token):
        if not isinstance(token,str) or not TOKEN_PATTERN.fullmatch(token):
            return None
        return self.authenticate_digest(self._digest(token))

    def authenticate_digest(self, digest):
        if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):
            return None
        with self.store.connect() as db:
            row=db.execute('SELECT phone FROM phone_people WHERE token_hash=?',(digest,)).fetchone()
            return row[0] if row else None

    @staticmethod
    def _digest(value):
        return hashlib.sha256(value.encode('ascii')).hexdigest()

    def request_code(self, phone, ip, documents):
        from identity_service import valid_phone
        phone=valid_phone(phone)
        return self.identity.request_phone_otp(lambda db:('native:'+self._digest(phone),phone,None),ip,
                                               flow='native',documents=documents)

    def issue_token(self, phone, challenge, code, documents):
        import legal_documents as legal
        from identity_service import valid_phone
        phone=valid_phone(phone)
        if not isinstance(challenge,str) or not re.fullmatch(r'[0-9a-f]{32}',challenge):
            raise ValueError('Неверный запрос подтверждения')
        subject='native:'+self._digest(phone)
        with self.store.connect() as db:
            otp=self.identity._check_otp(db,subject,challenge,code)
            if otp:
                legal.confirm(db,'native',documents,otp,subject,self.identity.clock())
                db.execute('UPDATE identity_otp SET state="used" WHERE id=?',(challenge,))
                token='gbp_'+secrets.token_urlsafe(32)
                db.execute('INSERT INTO phone_people(phone,token_hash) VALUES(?,?) ON CONFLICT(phone) DO UPDATE SET token_hash=excluded.token_hash',
                           (phone,self._digest(token)))
                return token
        # Commit the failed verification attempt before reporting a bad code.
        raise ValueError('Код неверен или срок его действия истёк')

    def revoke(self, token):
        if not isinstance(token,str) or not TOKEN_PATTERN.fullmatch(token):
            return False
        with self.store.connect() as db:
            return bool(db.execute('UPDATE phone_people SET token_hash=NULL WHERE token_hash=?',(self._digest(token),)).rowcount)
