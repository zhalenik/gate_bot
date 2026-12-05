"""The global, phone-keyed customer directory and its branch-specific contact sources."""
import json
import secrets
import time
import uuid

from identity_service import valid_email, valid_phone
from form_validation import FieldError
from link_manager import access_is_active, normalize_phone
from storage.client_roles import directory_role
from storage.sql_documents import read_document, write_document


def ensure_person(db, phone, created=None):
    db.execute('INSERT OR IGNORE INTO phone_people(phone,id,created_at) VALUES(?,?,?)',
               (phone, uuid.uuid4().hex, created or time.time()))


def setup_directory(db, clock):
    fields = {r['name'] for r in db.execute('PRAGMA table_info(phone_people)')}
    for name, kind in {'id':'TEXT', 'created_at':'REAL', 'registered_at':'REAL',
                       'token_issued_at':'REAL', 'token_hint':'TEXT', 'first_name':'TEXT',
                       'last_name':'TEXT', 'email':'TEXT', 'verified_email':'TEXT'}.items():
        if name not in fields:
            db.execute(f'ALTER TABLE phone_people ADD COLUMN {name} {kind}')
    for row in db.execute('SELECT phone FROM phone_people WHERE id IS NULL').fetchall():
        db.execute('UPDATE phone_people SET id=?,created_at=? WHERE phone=?',
                   (uuid.uuid4().hex, clock(), row['phone']))
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS phone_people_id ON phone_people(id)')
    fields = {r['name'] for r in db.execute('PRAGMA table_info(branch_clients)')}
    for name, kind in {'person_phone':'TEXT REFERENCES phone_people(phone)', 'source_name':'TEXT',
                       'source_email':'TEXT'}.items():
        if name not in fields:
            db.execute(f'ALTER TABLE branch_clients ADD COLUMN {name} {kind}')
    db.execute('CREATE INDEX IF NOT EXISTS branch_client_phone ON branch_clients(person_phone,created,id)')
    db.execute('CREATE TABLE IF NOT EXISTS person_registration_tickets(hash TEXT PRIMARY KEY,phone TEXT NOT NULL,'
               'expires REAL NOT NULL,editions TEXT NOT NULL)')


def sync_profiles(db, links, previous):
    """Save branch-provided values separately from any explicit profile overrides."""
    from phone_people import BOT_FIELDS, card_phone, inherit_channels
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='phone_people_id'").fetchone():
        return
    profiles = {r['phone']: r for r in db.execute('SELECT * FROM phone_people')}
    contacts = {}
    owners = {}
    for phone, platform, user_id in db.execute('SELECT phone,platform,user_id FROM phone_messengers'):
        contacts.setdefault(phone, {})[platform] = user_id
        owners[(platform,user_id)] = phone
    indexed = {r['legacy_token']: r for r in db.execute(
        'SELECT legacy_token,person_phone,source_name,source_email,created FROM branch_clients')}
    sources = {}
    fallback = {}
    for token, card in links.items():
        row = indexed.get(token)
        if row is None:
            continue
        phone = card_phone(card) or None
        moved = row['person_phone'] != phone
        if not phone:
            if moved:
                db.execute('UPDATE branch_clients SET person_phone=NULL,source_name=NULL,source_email=NULL WHERE legacy_token=?',(token,))
            continue
        if phone not in profiles:
            ensure_person(db,phone,row['created'])
            profiles[phone] = db.execute('SELECT * FROM phone_people WHERE phone=?',(phone,)).fetchone()
        old = previous.get(token,{})
        # A phone correction transfers this card to a different owner. Inherited
        # contact information from the old owner must never follow the transfer.
        name = row['source_name']
        if name is None or card.get('user_name') != old.get('user_name'):
            name = str(card.get('user_name') or '')
        email = row['source_email']
        if email is None or card.get('email') != old.get('email'):
            email = str(card.get('email') or '')
        if moved or (name,email) != (row['source_name'],row['source_email']):
            db.execute('UPDATE branch_clients SET person_phone=?,source_name=?,source_email=? WHERE legacy_token=?',
                       (phone,name,email,token))
        sources[token] = (phone,name,email,moved)
        if not card.get('is_temporary'):
            fields = fallback.setdefault(phone,{})
            order = (row['created'],token)
            for key,value in (('name',name),('email',email)):
                if value and (key not in fields or order < fields[key][0]):
                    fields[key] = (order,value)
    for token,(phone,name,email,moved) in sources.items():
        card,person = links[token],profiles[phone]
        imported = fallback.get(phone,{})
        name = name or imported.get('name',(None,''))[1]
        if not email and not card.get('email_override'):
            email = imported.get('email',(None,''))[1]
        first, _, last = name.strip().partition(' ')
        if person['first_name'] or person['last_name']:
            name = ' '.join(x for x in (person['first_name'] or first,person['last_name'] or last) if x)
        if card.get('user_name') != name:
            card['user_name'] = name
        # An absent email on imported documents still falls back to the old
        # account contact during import_legacy. An explicitly empty email does not.
        if ('email' in card or person['email'] or email) and card.get('email') != (person['email'] or email):
            card['email'] = person['email'] or email
        verified_contacts=contacts.get(phone,{})
        for platform, field in BOT_FIELDS.items():
            if platform in verified_contacts:
                card[field]=verified_contacts[platform]
            elif owners.get((platform,str(card.get(field))),phone)!=phone:
                card[field]=None
        verified = person['verified_email'] and person['verified_email'] == card.get('email')
        # Defaults are applied to uncustomised branch preferences only.
        if moved or verified:
            inherit_channels(db,card,verified_contacts,verified_email=person['verified_email'] if verified else None)


def sync_admin_people(db, admins):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='phone_people_id'").fetchone():
        return
    for admin in admins.values():
        if not isinstance(admin,dict) or not admin.get('phone'):
            continue
        try:
            phone = valid_phone(admin['phone'])
        except ValueError:
            continue
        ensure_person(db,phone)


class PersonDirectory:
    ROLE_NAMES = {'superadmin':'Суперадминистратор','admin':'Администратор','employee':'Сотрудник','client':'Клиент','guest':'Гость'}

    def is_registered(self, phone):
        with self.store.connect() as db:
            return bool(db.execute('SELECT 1 FROM phone_people WHERE phone=? AND registered_at IS NOT NULL',
                                   (valid_phone(phone),)).fetchone())

    def _profile(self, db, person, links, branches, admins, availability, *, details=True):
        phone = person['phone']
        contact_rows = db.execute('SELECT legacy_token,branch_id,person_id,source_name,source_email FROM branch_clients '
                                  'WHERE person_phone=? ORDER BY created,id',(phone,)).fetchall()
        names = []
        emails = []
        memberships = {}
        cards = []
        roles = set()
        for row in contact_rows:
            token, branch_id = row['legacy_token'],row['branch_id']
            card,branch = links.get(token),branches.get(branch_id)
            if not card or not branch:
                continue
            if not card.get('is_temporary'):
                if row['source_name']:
                    names.append(row['source_name'])
                if row['source_email']:
                    emails.append(row['source_email'])
            active=bool(branch.get('enabled',True) and access_is_active(card))
            if active and self.identity.billing:
                if branch_id not in availability:
                    availability[branch_id]=self.identity.billing.subscription_view(branch_id,db=db)['available']
                active=availability[branch_id]
            role = directory_role(card,{})
            roles.add(role)
            entry = {'branch_id':branch_id,'name':branch['name'],'token':token,
                     'role':role,'active':active,
                     'channels':{}}
            if details and not card.get('is_temporary'):
                prefs = self.identity._prefs_for_client(db,row['person_id'],branch_id,card,client_token=token)
                entry['channels'] = prefs['effective_channels']
                entry['delivery_paused'] = not prefs['delivery_enabled']
            if details:
                cards.append(entry)
            # Prefer a live pass, then a regular card over an ad-hoc guest pass.
            prior = memberships.get(branch_id)
            if prior is None or (entry['active'], entry['role']!='guest') > (prior['active'], prior['role']!='guest'):
                memberships[branch_id] = entry
        admin_roles = []
        for admin in admins.values():
            if normalize_phone(admin.get('phone')) != phone:
                continue
            branch_id = str(admin.get('branch_id') or '')
            admin_roles.append({'branch_id':branch_id,'name':branches.get(branch_id,{}).get('name','GateBot'),
                                'role':'superadmin' if admin.get('is_super') else 'admin'})
            roles.add(admin_roles[-1]['role'])
            if admin.get('name'):
                names.append(admin['name'])
            if not emails and admin.get('person_id'):
                administrative=db.execute('SELECT email FROM persons WHERE id=?',(admin['person_id'],)).fetchone()
                if administrative and administrative['email']:
                    emails.append(administrative['email'])
        first,_,last = (names[0].strip() if names else '').partition(' ')
        email = person['email'] or ''
        for candidate in emails:
            if email:
                break
            try:
                email = valid_email(candidate)
            except ValueError:
                continue
        contacts = dict(db.execute('SELECT platform,user_id FROM phone_messengers WHERE phone=?',(phone,)))
        memberships = sorted(memberships.values(),key=lambda b:b['name'].casefold())
        branch_names = sorted({b['name'] for b in memberships} | {a['name'] for a in admin_roles if a['branch_id']},
                              key=str.casefold)
        channels = {'email':bool(email and email==person['verified_email']), **{k:True for k in contacts}}
        for branch in memberships:
            for key,enabled in branch['channels'].items():
                channels[key] = channels.get(key,False) or enabled
        return {'id':person['id'],'phone':phone,'first_name':person['first_name'] or first,
                'last_name':person['last_name'] or last,'email':email,'email_verified':bool(email and person['verified_email']==email),
                'created_at':person['created_at'],'registered_at':person['registered_at'],'contacts':contacts,
                'token_active':bool(person['token_hash']),'token_hint':person['token_hint'] or '',
                'token_issued_at':person['token_issued_at'],'branches':memberships,'cards':sorted(cards,key=lambda c:c['name'].casefold()),
                'admin_roles':admin_roles,'branch_names':branch_names,
                'roles':sorted(self.ROLE_NAMES[r] for r in roles),'channels':channels,
                'personal_fields':{key:bool(person[key]) for key in ('first_name','last_name','email')}}

    def _context(self,db):
        return (read_document(db,'links.json'),read_document(db,'branches.json'),self.identity._active_admin_accounts(db),{})

    def profile(self,phone):
        with self.store.connect() as db:
            person = db.execute('SELECT * FROM phone_people WHERE phone=?',(valid_phone(phone),)).fetchone()
            return self._profile(db,person,*self._context(db)) if person else None

    def profile_by_id(self, key):
        with self.store.connect() as db:
            person = db.execute('SELECT * FROM phone_people WHERE id=?',(key,)).fetchone()
            return self._profile(db,person,*self._context(db)) if person else None

    def directory(self,query='',limit=50,offset=0,sort='registered_at',direction='desc'):
        with self.store.connect() as db:
            db.create_function('person_fold',1,lambda s:str(s or '').casefold())
            term = str(query or '').strip().casefold()[:200]
            condition = ''
            args = []
            context=self._context(db)
            if term:
                administrative_emails=dict(db.execute('SELECT p.id,p.email FROM web_accounts a JOIN persons p ON p.id=a.person_id'))
                admin_matches=[normalize_phone(a.get('phone')) for a in context[2].values()
                              if term in (str(a.get('name') or '')+' '+str(administrative_emails.get(a.get('person_id')) or '')).casefold()]
                condition = '''WHERE instr(person_fold(p.phone || ' ' || coalesce(p.first_name,'') || ' ' ||
                    coalesce(p.last_name,'') || ' ' || coalesce(p.email,'')),?) OR EXISTS
                    (SELECT 1 FROM branch_clients c WHERE c.person_phone=p.phone AND
                    instr(person_fold(coalesce(c.source_name,'') || ' ' || coalesce(c.source_email,'')),?))
                    OR p.phone IN (SELECT value FROM json_each(?))'''
                args.extend([term,term,json.dumps(admin_matches)])
            size, start = min(201,max(1,int(limit))), max(0,int(offset))
            descending = direction == 'desc'
            if sort in ('created_at','registered_at','phone'):
                order = 'DESC' if descending else 'ASC'
                rows = db.execute(f'SELECT p.* FROM phone_people p {condition} ORDER BY p.{sort} {order}, p.phone LIMIT ? OFFSET ?', [*args,size,start])
                return [self._profile(db,r,*context,details=False) for r in rows]
            keys = {'name':lambda p:(p['first_name']+' '+p['last_name']).casefold(), 'email':lambda p:p['email'].casefold(),
                    'branches':lambda p:tuple(name.casefold() for name in p['branch_names']),
                    'roles':lambda p:p['roles'], 'bots':lambda p:tuple(sorted(p['contacts']))}
            rows = db.execute(f'SELECT p.* FROM phone_people p {condition} ORDER BY phone',args)
            profiles = sorted((self._profile(db,row,*context,details=False) for row in rows),
                              key=keys.get(sort,keys['name']),reverse=descending)
            return profiles[start:start+size]

    def assign_branch_role(self, actor, person_id, branch_id, role):
        from link_manager import LinkManager
        from timeutil import now
        branch_id = str(branch_id)
        if role not in ('client','employee','guest','admin'):
            raise ValueError('Выберите роль')
        with self.store.connect() as db:
            if not self.identity._admin(db,actor).get('is_super'):
                raise PermissionError('Недостаточно прав')
            person = self.profile_by_id(person_id)
            branches = read_document(db,'branches.json')
            branch = branches.get(branch_id)
            if not person or branch is None:
                raise ValueError('Филиал или пользователь не найден')
            cards = [c for c in person['cards'] if c['branch_id']==branch_id]
            ordinary = [c for c in cards if c['role']!='guest']
            if role == 'admin':
                if any(a['branch_id']==branch_id or a['role']=='superadmin' for a in person['admin_roles']):
                    raise ValueError('У пользователя уже есть административный доступ')
                if len(ordinary)>1:
                    raise ValueError('Выберите нужную карточку для приглашения в разделе «Администраторы».')
            else:
                links=read_document(db,'links.json')
                if role=='guest' and any(links[c['token']].get('admin_blocked') for c in cards):
                    raise ValueError('Сначала снимите блокировку клиента в этом филиале.')
                if any(c['role']==role and (role!='guest' or access_is_active(links[c['token']])) for c in cards):
                    return
                if role!='guest' and ordinary:
                    if len(ordinary)!=1:
                        raise ValueError('В филиале несколько карточек. Выберите нужную в разделе «Клиенты».')
                    links[ordinary[0]['token']].update(client_role=role,role_override=True)
                    write_document(db,'links.json',links)
                    return
                from timeutil import pass_expiry
                links[LinkManager.generate_token(links,db)] = {
                    'branch_id':int(branch_id),'phone':person['phone'],'user_name':' '.join(filter(None,[person['first_name'],person['last_name']])),
                    'email':person['email'],'created':now().isoformat(),'client_role':role,'role_override':True,
                    'is_temporary':role=='guest','gate_access':role=='guest','access_source':'guest' if role=='guest' else 'manual',
                    'access_expires':pass_expiry(branch).isoformat() if role=='guest' else None,'mailing_enabled':False}
                write_document(db,'links.json',links)
                return
        # Invitation delivery must run outside the write transaction.
        return self.identity.invite(actor,branch_id,phone=person['phone'],email=person['email'],channel='sms',
                                    client_token=ordinary[0]['token'] if ordinary else None,from_directory=True)

    def token_list(self):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute('SELECT id,phone,token_issued_at,token_hint FROM phone_people '
                                                 'WHERE token_hash IS NOT NULL ORDER BY token_issued_at DESC,phone')]

    def update_profile(self,phone,*,first_name,last_name,email):
        def name(key, raw):
            if not isinstance(raw,str) or len(raw)>100 or any(ord(c)<32 for c in raw):
                raise FieldError(key,'Укажите до 100 символов без переносов строк')
            return raw.strip()
        changes={'first_name':name('first_name',first_name),'last_name':name('last_name',last_name),'email':valid_email(email)}
        with self.store.connect() as db:
            current=self.profile(phone)
            if not current or current['registered_at'] is None:
                raise ValueError('Войдите в личный кабинет')
            for key,value in changes.items():
                if value!=current[key]:
                    db.execute(f'UPDATE phone_people SET {key}=? WHERE phone=?',(value or None,current['phone']))
                    if key=='email':
                        db.execute('UPDATE phone_people SET verified_email=NULL WHERE phone=?',(current['phone'],))
                        db.execute('DELETE FROM identity_tickets WHERE person_id=? AND purpose="person_email"',(current['id'],))
            write_document(db,'links.json',read_document(db,'links.json'))
            return self.profile(current['phone'])

    def request_email_verification(self,phone):
        from storage import config
        with self.store.connect() as db:
            profile=self.profile(phone)
            if not profile or profile['registered_at'] is None or not profile['email']:
                raise ValueError('Укажите email в личном профиле')
            recent=db.execute("SELECT max(expires) FROM identity_tickets WHERE person_id=? AND purpose='person_email'",(profile['id'],)).fetchone()[0]
            now=self.identity.clock()
            if recent and recent>now+86400-60:
                raise ValueError('Повторите отправку через минуту')
            raw=secrets.token_urlsafe(32)
            digest=self.identity._hash(raw)
            db.execute("DELETE FROM identity_tickets WHERE person_id=? AND purpose='person_email'",(profile['id'],))
            db.execute("INSERT INTO identity_tickets(token_hash,person_id,platform,purpose,expires,payload) VALUES(?,?,'','person_email',?,?)",
                       (digest,profile['id'],now+86400,json.dumps({'email':profile['email']})))
        return self.identity._send('email',profile['email'],'Подтвердите email для GateBot: '+config.BASE_URL+'/person/verify-email/'+raw,
                                   {'event':'email_verification','purpose':'email_verification','idempotency_key':digest})

    def confirm_email(self,ticket):
        with self.store.connect() as db:
            row=db.execute("SELECT p.phone,t.payload FROM identity_tickets t JOIN phone_people p ON p.id=t.person_id "
                           "WHERE t.token_hash=? AND t.purpose='person_email' AND t.expires>? AND used=0",
                           (self.identity._hash(ticket),self.identity.clock())).fetchone()
            if not row:
                return False
            email=json.loads(row['payload'])['email']
            if self.profile(row['phone'])['email']!=email:
                return False
            db.execute('UPDATE phone_people SET email=?,verified_email=? WHERE phone=?',(email,email,row['phone']))
            db.execute('UPDATE identity_tickets SET used=1 WHERE token_hash=?',(self.identity._hash(ticket),))
            write_document(db,'links.json',read_document(db,'links.json'))
            return True
