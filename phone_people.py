"""A verified phone spans branch cards without combining branch roles or permissions."""
import hashlib
import json
import re
import secrets

from link_manager import normalize_phone
from storage.sql_documents import read_document, write_document
from person_profiles import PersonDirectory, ensure_person, setup_directory, sync_admin_people


BOT_FIELDS = {'telegram':'tg_id', 'max':'max_id'}
TOKEN_PATTERN = re.compile(r'gbp_[A-Za-z0-9_-]{43}')


def card_phone(card):
    if card.get('system_phone'):
        return ''
    raw = card.get('phone')
    if not isinstance(raw,str) or not re.fullmatch(r'[+0-9\s().-]{7,64}',raw):
        return ''
    normalized=normalize_phone(raw)
    return normalized if re.fullmatch(r'\+[1-9][0-9]{6,14}',normalized) else ''


def inherit_channels(db, card, contacts, *, verified_email=None):
    """Apply newly connected verified channels while preserving explicit branch preferences."""
    selected = {}
    for platform,user_id in contacts.items():
        field = BOT_FIELDS[platform]
        if not card.get(field) or str(card[field]) == user_id:
            card[field] = user_id
            selected[platform] = True
    if verified_email:
        selected['email'] = True
    if not selected or card.get('is_temporary') or card.get('mailing_opted_out'):
        return
    key = (card['person_id'],str(card['branch_id']))
    row = db.execute('SELECT payload FROM notification_preferences WHERE person_id=? AND branch_id=? AND audience="client"',key).fetchone()
    prefs = json.loads(row[0]) if row else {'channels':{},'auto_route_defaults':True}
    if verified_email:
        prefs['verified_email'] = verified_email
    if not prefs.get('auto_route_defaults') and not verified_email:
        return
    if prefs.get('auto_route_defaults'):
        prefs.setdefault('channels',{}).update(selected)
        card['mailing_enabled'] = True
    db.execute('INSERT OR REPLACE INTO notification_preferences(person_id,branch_id,audience,payload) VALUES(?,?,"client",?)',
               (*key,json.dumps(prefs)))


class PhonePeople(PersonDirectory):
    def __init__(self, identity):
        self.identity = identity
        self.store = identity.product
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS phone_people(phone TEXT PRIMARY KEY,token_hash TEXT UNIQUE)')
            db.execute('CREATE TABLE IF NOT EXISTS phone_messengers(phone TEXT NOT NULL REFERENCES phone_people(phone),'
                       'platform TEXT NOT NULL,user_id TEXT NOT NULL,PRIMARY KEY(phone,platform),UNIQUE(platform,user_id))')
            setup_directory(db,identity.clock)
            if not db.execute('SELECT 1 FROM identity_migrations WHERE name="person_profiles_v1"').fetchone():
                write_document(db,'links.json',read_document(db,'links.json'))
                sync_admin_people(db,read_document(db,'admins.json'))
                db.execute('INSERT INTO identity_migrations VALUES("person_profiles_v1",?)',(identity.clock(),))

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
            if any(row['phone']!=phone or row['user_id']!=user_id for row in pairs):
                raise ValueError('Бот уже привязан к другому аккаунту. Обратитесь в поддержку GateBot')
            ensure_person(db,phone,self.identity.clock())
            db.execute('INSERT OR IGNORE INTO phone_messengers VALUES(?,?,?)',(phone,platform,user_id))
            changed=False
            for token,card in links.items():
                if card_phone(card)==phone:
                    self.identity._client(db,token,card)
                    # A verified owner supersedes an older, branch-only link.
                    card[field]=user_id
                    inherit_channels(db,card,{platform:user_id})
                    changed=True
                elif str(card.get(field))==user_id:
                    card[field]=None
                    changed=True
            if changed:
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

    def request_login_code(self,phone,ip):
        from identity_service import valid_phone
        phone=valid_phone(phone)
        return self.identity.request_phone_otp(lambda db:('person_login:'+self._digest(phone),phone,None),ip,
                                               flow='person_login',documents=None)

    def complete_login(self,phone,challenge,code):
        import legal_documents as legal
        from identity_service import valid_phone
        phone=valid_phone(phone)
        if not isinstance(challenge,str) or not re.fullmatch(r'[0-9a-f]{32}',challenge):
            raise ValueError('Неверный запрос подтверждения')
        with self.store.connect() as db:
            otp=self.identity._check_otp(db,'person_login:'+self._digest(phone),challenge,code)
            if otp:
                db.execute('UPDATE identity_otp SET state="used" WHERE id=?',(challenge,))
                if self.is_registered(phone):
                    return phone
                now=self.identity.clock()
                raw=secrets.token_urlsafe(32)
                editions=legal.current(db,legal.PERSON_DOCS)
                db.execute('DELETE FROM person_registration_tickets WHERE expires<=?',(now,))
                db.execute('INSERT INTO person_registration_tickets VALUES(?,?,?,?)',
                           (self._digest(raw),phone,now+300,json.dumps({d['kind']:d['version'] for d in editions})))
                return {'registration_ticket':raw,'documents':editions}
        raise ValueError('Код неверен или срок его действия истёк')

    def _register(self,db,phone,documents,channel,discover=True):
        import legal_documents as legal
        now=self.identity.clock()
        ensure_person(db,phone,now)
        row=db.execute('SELECT registered_at,id FROM phone_people WHERE phone=?',(phone,)).fetchone()
        if row['registered_at'] is None:
            versions=legal.choices(db,'person_registration',documents)
            proof=secrets.token_hex(16)
            db.executemany('INSERT INTO registration_consent(challenge,document_id,flow,branch_id,presented,accepted,'
                           'phone,participant,verification_channel) VALUES(?,?,"person_registration","",?,?,?,?,?)',
                           [(proof,version,now,now,phone,row['id'],channel) for version in versions.values()])
            db.execute('UPDATE phone_people SET registered_at=? WHERE phone=?',(now,phone))
            self._notify_registration(phone,row['id'],channel)
            if discover:
                from person_crm_discovery import schedule
                schedule(db,phone)

    def _notify_registration(self, phone, person_id, channel):
        if self.identity.event_sink:
            self.identity.event_sink('person_registered', None, {
                'event_id': 'person-registration:' + str(person_id), 'message': f'{phone} · {channel}',
            })

    def finish_registration(self,ticket,documents,*,discover=True):
        if not isinstance(ticket,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',ticket):
            raise ValueError('Повторите подтверждение телефона')
        with self.store.connect() as db:
            digest=self._digest(ticket)
            row=db.execute('SELECT * FROM person_registration_tickets WHERE hash=? AND expires>?',(digest,self.identity.clock())).fetchone()
            if not row:
                raise ValueError('Время регистрации истекло. Подтвердите телефон ещё раз')
            if json.loads(row['editions'])!=documents:
                raise ValueError('Подтвердите выбранную редакцию согласия на обработку данных')
            self._register(db,row['phone'],documents,'sms',discover)
            db.execute('DELETE FROM person_registration_tickets WHERE hash=?',(digest,))
            return row['phone']

    def register_contact(self,platform,user_id,phone,documents=None,*,discover=True):
        from identity_service import valid_phone
        phone=valid_phone(phone)
        with self.store.connect() as db:
            self._register(db,phone,documents,platform,discover)
            self.bind_contact(platform,user_id,phone)
        return phone

    def issue_personal_token(self,phone):
        from identity_service import valid_phone
        phone=valid_phone(phone)
        with self.store.connect() as db:
            if not self.is_registered(phone):
                raise ValueError('Войдите в личный кабинет')
            token='gbp_'+secrets.token_urlsafe(32)
            db.execute('UPDATE phone_people SET token_hash=?,token_hint=?,token_issued_at=? WHERE phone=?',
                       (self._digest(token),token[-6:],self.identity.clock(),phone))
            return token

    def revoke_personal_token(self,phone):
        from identity_service import valid_phone
        with self.store.connect() as db:
            return bool(db.execute('UPDATE phone_people SET token_hash=NULL,token_hint=NULL,token_issued_at=NULL '
                                   'WHERE phone=? AND token_hash IS NOT NULL',(valid_phone(phone),)).rowcount)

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
                ensure_person(db,phone,self.identity.clock())
                person = db.execute('SELECT id,registered_at FROM phone_people WHERE phone=?',(phone,)).fetchone()
                if person['registered_at'] is None:
                    self._notify_registration(phone,person['id'],'API')
                    from person_crm_discovery import schedule
                    schedule(db,phone)
                db.execute('UPDATE phone_people SET registered_at=coalesce(registered_at,?) WHERE phone=?',(self.identity.clock(),phone))
                return self.issue_personal_token(phone)
        # Commit the failed verification attempt before reporting a bad code.
        raise ValueError('Код неверен или срок его действия истёк')

    def revoke(self, token):
        if not isinstance(token,str) or not TOKEN_PATTERN.fullmatch(token):
            return False
        with self.store.connect() as db:
            return bool(db.execute('UPDATE phone_people SET token_hash=NULL,token_hint=NULL,token_issued_at=NULL WHERE token_hash=?',(self._digest(token),)).rowcount)
