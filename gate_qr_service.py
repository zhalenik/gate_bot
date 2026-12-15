"""Printed gate links and revocable, SMS-verified browser identities.

The printed token identifies a gate; it grants no client access. Device tokens
and OTPs are hashed, share the application database, and never select a route
from request data. Delivery uses the existing injected notification transport.
"""
import json
import hmac
import math
import re
import secrets
import uuid

from identity_service import OtpRateLimit, valid_phone
from qr_delivery import settings as qr_settings
from link_manager import access_is_active, normalize_phone
from storage import config
from branch_hours import access_hours_state, for_card, CLOSED_MESSAGE
from shared_gate_qr import SharedGateQR
from physical_gates import physical_gate_phone
from qr_gate_commands import QrCommandProof, setup as setup_qr_commands, digest


DEVICE_SECONDS = 30 * 24 * 3600
SESSION_DEVICE_SECONDS = 12 * 3600


class GateQRUnavailable(ValueError):
    pass


class GateQRService:
    def __init__(self, identity, links, branches, access):
        self.identity, self.links, self.branches, self.access = identity, links, branches, access
        self.product, self.clock = identity.product, identity.clock
        self.shared = SharedGateQR(branches,self.clock)
        with self.product.connect() as db:
            for statement in (
                'CREATE TABLE IF NOT EXISTS gate_qr_links(branch_id TEXT NOT NULL,gate_id TEXT NOT NULL,token TEXT UNIQUE NOT NULL,enabled INTEGER NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,PRIMARY KEY(branch_id,gate_id))',
                'CREATE TABLE IF NOT EXISTS gate_qr_devices(token_hash TEXT PRIMARY KEY,branch_id TEXT NOT NULL,client_token TEXT NOT NULL,phone TEXT NOT NULL,expires REAL NOT NULL,revoked INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL)',
                'CREATE TABLE IF NOT EXISTS gate_qr_challenges(challenge_id TEXT PRIMARY KEY,qr_hash TEXT NOT NULL,browser_hash TEXT NOT NULL,branch_id TEXT NOT NULL,client_token TEXT NOT NULL)',
                'CREATE TABLE IF NOT EXISTS gate_qr_probes(id TEXT PRIMARY KEY,ip_hash TEXT NOT NULL,created REAL NOT NULL)',
                'CREATE INDEX IF NOT EXISTS gate_qr_probe_limits ON gate_qr_probes(ip_hash,created)',
            ):
                db.execute(statement)
            self.shared.setup(db)
            setup_qr_commands(db)

    def _gate(self, branch_id, gate_id, *, public=False):
        branch = self.branches.get_branch(branch_id)
        gate = next((gate for gate in branch.buttons if gate.type == 'gate' and gate.stable_id == gate_id), None) if branch else None
        if not gate or (public and not branch.enabled):
            raise GateQRUnavailable('Эти ворота недоступны. Обратитесь к администратору филиала.')
        return branch, gate

    def _public_gate(self, db, raw):
        if not isinstance(raw, str) or len(raw) > 64:
            raise GateQRUnavailable('Ссылка ворот недействительна.')
        group=self.shared.by_token(db,raw)
        if group:
            routes=self.shared.routes(db,group)
            if not routes:
                raise GateQRUnavailable('Ссылка ворот недействительна или отключена.')
            return group,*routes[0]
        row = db.execute('SELECT * FROM gate_qr_links WHERE token=? AND enabled=1', (raw,)).fetchone()
        if not row:
            raise GateQRUnavailable('Ссылка ворот недействительна или отключена.')
        branch, gate = self._gate(row['branch_id'], row['gate_id'], public=True)
        group=self.shared.group(db,gate)
        if group:
            self.shared.keep_print(db,group,row)
            routes=self.shared.routes(db,group)
            if not routes:
                raise GateQRUnavailable('Ссылка ворот недействительна или отключена.')
            return group,*routes[0]
        return row, branch, gate

    def admin_view(self, username, branch_id, gate_id, action=None):
        with self.product.connect() as db:
            actor=self.identity._scope(db, username, branch_id)
            branch, gate = self._gate(branch_id, gate_id)
            row = db.execute('SELECT * FROM gate_qr_links WHERE branch_id=? AND gate_id=?', (str(branch_id), gate_id)).fetchone()
            bound=self.shared.by_token(db,row['token']) if row else None
            if bound and bound['phone']!=physical_gate_phone(gate):
                db.execute('UPDATE gate_qr_links SET token=? WHERE branch_id=? AND gate_id=?',(secrets.token_urlsafe(32),str(branch_id),gate_id))
                row=db.execute('SELECT * FROM gate_qr_links WHERE branch_id=? AND gate_id=?',(str(branch_id),gate_id)).fetchone()
            if action not in {None, 'create', 'rotate', 'revoke'}:
                raise ValueError('Неизвестное действие')
            group=self.shared.group(db,gate,create=action in ('create','rotate'))
            if group:
                self.shared.keep_print(db,group,row)
                view=self.shared.manage(db,group,branch,gate,action,actor.get('is_super') is True)
                token=view.pop('raw')
                return {**view,'gate_id':gate.stable_id,'gate_label':gate.label,'branch_id':str(branch.branch_id),
                        'url':config.BASE_URL.rstrip('/')+'/gate/'+token if token else None}
            if action == 'revoke' and row:
                db.execute('UPDATE gate_qr_links SET enabled=0,updated=? WHERE branch_id=? AND gate_id=?', (self.clock(), str(branch_id), gate_id))
            elif action in {'create', 'rotate'} and (not row or action == 'rotate' or not row['enabled']):
                # Enabling an old revoked link always creates a new URL.
                raw = secrets.token_urlsafe(32)
                db.execute('INSERT INTO gate_qr_links VALUES(?,?,?,1,?,?) ON CONFLICT(branch_id,gate_id) DO UPDATE SET token=excluded.token,enabled=1,updated=excluded.updated',
                           (str(branch_id), gate_id, raw, self.clock(), self.clock()))
            row = db.execute('SELECT * FROM gate_qr_links WHERE branch_id=? AND gate_id=?', (str(branch_id), gate_id)).fetchone()
            active = bool(row and row['enabled'])
            return {'enabled': active, 'gate_id': gate.stable_id, 'gate_label': gate.label,
                    'branch_id': str(branch.branch_id), 'url': config.BASE_URL.rstrip('/') + '/gate/' + row['token'] if active else None}

    def _active(self, data, branch_id):
        if not data or str(data.get('branch_id')) != str(branch_id) or not access_is_active(data):
            return False
        return not self.access.billing or self.access.billing.subscription_view(str(branch_id))['available']

    def _device(self, db, branch_id, raw):
        if not isinstance(raw, str) or len(raw) > 128:
            return None
        row = db.execute('SELECT * FROM gate_qr_devices WHERE token_hash=? AND branch_id=? AND revoked=0 AND expires>?',
                         (self.identity._hash(raw), str(branch_id), self.clock())).fetchone()
        if row:
            data = self.links.get_link(row['client_token'])
            if data and str(data.get('branch_id')) == str(branch_id) and normalize_phone(data.get('phone')) == row['phone']:
                return row, data
            db.execute('UPDATE gate_qr_devices SET revoked=1 WHERE token_hash=?', (row['token_hash'],))
        return None

    def browser_credentials(self, raw, cookies):
        with self.product.connect() as db:
            row,branch,_=self._public_gate(db,raw)
            if 'phone' not in row.keys():
                name='gatebot_qr_'+str(branch.branch_id)
                return name,cookies.get(name)
            scope=hmac.digest(config.SECRET_KEY.encode(),('gate_qr_cookie:'+row['phone']).encode(),'sha256').hex()[:24]
            name='gatebot_qr_shared_'+scope
            if cookies.get(name):
                return name,cookies[name]
            prior={cookies['gatebot_qr_'+str(b.branch_id)] for b,_ in self.shared.routes(db,row)
                   if 'gatebot_qr_'+str(b.branch_id) in cookies}
            return name,prior.pop() if len(prior)==1 else None

    @staticmethod
    def _member_device(device,branch_id):
        # A public shared-device cookie must not be reusable as a branch cookie.
        return hmac.digest(config.SECRET_KEY.encode(),f'gate_qr_member:{device}:{branch_id}'.encode(),'sha256').hex()

    def _shared_session_hash(self, device):
        # Only GateBot-authenticated SMS proofs can authorize multiple tenants.
        # Prior shared sessions issued through tenant transports do not match.
        return self.identity._hash('shared_gate_system_sms_v1:'+str(device or ''))

    def _otp_subject(self, raw, phone, branch_id):
        scope='gate_qr:'+branch_id if branch_id else 'gate_qr_system_sms:'+self.identity._hash(raw)
        return scope+':'+self.identity._hash(phone)

    def _exempt(self, hours, phone=None):
        """Check only the branches serving this QR. Never expose a list before verification."""
        for card in self.links.load_links().values():
            if card.get('schedule_exempt') is not True or card.get('system_phone'):
                continue
            branch_id = str(card['branch_id'])
            if branch_id not in hours or not for_card(hours[branch_id], branch_id, card)['open']:
                continue
            number = normalize_phone(card.get('phone'))
            if number and (phone is None or number == phone) and self._active(card,branch_id):
                return True
        return False

    def _closed(self, state, hours):
        return {**state,'state':'closed','message':CLOSED_MESSAGE,'can_check_exemption':self._exempt(hours)}

    def _shared_state(self, db, group, device, choice):
        routes=self.shared.routes(db,group)
        hours={str(branch.branch_id):access_hours_state(self.branches,branch.branch_id,at=self.clock()) for branch,_ in routes}
        closed=not any(h['open'] for h in hours.values())
        generic={'shared':True,'state':'phone_required','branch_id':None,'branch_name':'Въезд по номеру телефона',
                 'gate_label':'Открыть ворота','contacts':[],'branch_logo':'','server_time':self.clock(),'retry_after':0}
        proof=db.execute('SELECT phone FROM physical_qr_sessions WHERE token_hash=? AND gate_phone=? AND expires>?',
                         (self._shared_session_hash(device),group['phone'],self.clock())).fetchone()
        if not proof:
            # A tenant transport can prove only its own branch. Do not inspect
            # another tenant's client list or reveal whether it has a pass.
            if device:
                for branch,gate in routes:
                    if choice is not None and choice!=str(branch.branch_id):
                        continue
                    verified=self._device(db,branch.branch_id,device)
                    if verified:
                        return {**self._branch_state(db,branch,gate,device),'shared':True,'verify_for_others':True},(branch,gate,device)
            return (self._closed(generic,hours) if closed else generic),None
        active=[]
        for branch,gate in routes:
            branch_device=self._member_device(device,branch.branch_id)
            verified=self._device(db,branch.branch_id,branch_device)
            if (verified and verified[0]['phone']==proof['phone'] and self._active(verified[1],branch.branch_id)
                    and for_card(hours[str(branch.branch_id)],branch.branch_id,verified[1])['open']):
                active.append((branch,gate))
        if closed and not active:
            return self._closed(generic,hours),None
        available=active or routes
        selected=available[0] if len(available)==1 else next((r for r in available if str(r[0].branch_id)==choice),None)
        if selected is None:
            return {**generic,'state':'choose_branch','verified':True,'branches':[
                {'id':str(branch.branch_id),'name':branch.name} for branch,_ in available]},None
        branch,gate=selected
        branch_device=self._member_device(device,branch.branch_id)
        state=self._branch_state(db,branch,gate,branch_device)
        if state['state']=='phone_required':
            state.update(state='no_pass',verified=True)
        return {**state,'shared':True,'can_choose':len(available)>1},(branch,gate,branch_device)

    def state(self, raw, device=None, choice=None):
        with self.product.connect() as db:
            row,branch,gate=self._public_gate(db, raw)
            if 'phone' in row.keys():
                return self._shared_state(db,row,device,choice)[0]
            return self._branch_state(db,branch,gate,device)

    def _branch_state(self, db, branch, gate, device):
        result = {'state': 'phone_required', 'branch_id': str(branch.branch_id), 'branch_name': branch.name,
                  'gate_label': gate.label, 'contacts': [{'label': b.label, 'phone': b.phone} for b in branch.buttons if b.type == 'admin'],
                  'branch_logo': branch.logo if branch.logo.startswith('/media/branch-logos/') or branch.logo.startswith('/static/') else '',
                  'retry_after': 0, 'server_time': self.clock()}
        verified = self._device(db, branch.branch_id, device)
        hours=access_hours_state(self.branches,branch.branch_id,at=self.clock(),card=verified[1] if verified else None)
        result['access_hours']=hours
        if not hours['open']:
            return self._closed(result,{str(branch.branch_id):hours})
        if verified:
            row, data = verified
            result.update(state='active' if self._active(data, branch.branch_id) else 'no_pass', verified=True,
                          user_name=data.get('user_name', ''), phone_hint='••• ' + row['phone'][-4:],
                          retry_after=self.access.cooldown_remaining(data),
                          preferences_url=None if data.get('is_temporary') else '/preferences/' + row['client_token'],
                          is_temporary=bool(data.get('is_temporary')),
                          expires_at=None if data.get('admin_role_active') else data.get('access_expires'))
        return result


    def _probe(self, db, ip):
        now = self.clock()
        db.execute('DELETE FROM gate_qr_probes WHERE created<?', (now - 3600,))
        ip_hash = self.identity._hash(ip)
        if db.execute('SELECT count(*) FROM gate_qr_probes WHERE ip_hash=? AND created>?', (ip_hash, now - 600)).fetchone()[0] >= 30:
            raise OtpRateLimit(600, 'Слишком много попыток. Повторите через 10 минут.')
        db.execute('INSERT INTO gate_qr_probes VALUES(?,?,?)', (uuid.uuid4().hex, ip_hash, now))

    def _otp_allowed(self, db, row, branch, phone):
        candidates=[b for b,_ in self.shared.routes(db,row)] if 'phone' in row.keys() else [branch]
        hours={str(b.branch_id):access_hours_state(self.branches,b.branch_id,at=self.clock()) for b in candidates}
        if all(h['open'] for h in hours.values()):
            return True
        number=normalize_phone(phone)
        if not number:
            return False
        if any(h['open'] for h in hours.values()):
            memberships={str(card['branch_id']) for _,card in self.links.get_users_by_phone(number)}
            matched=memberships & hours.keys()
            if not matched or any(hours[bid]['open'] for bid in matched):
                return True
        return self._exempt(hours,number)

    def _shared_memberships(self, db, group, phone):
        participating = {str(owner.branch_id) for owner, _ in self.shared.routes(db, group)}
        matches = {}
        for token, card in self.links.get_users_by_phone(phone):
            key = str(card.get('branch_id'))
            if key in participating:
                matches.setdefault(key, []).append(token)
        return matches

    def request_code(self, raw, phone, browser, ip=''):
        now = self.clock()
        with self.product.connect() as db:
            row, branch, _ = self._public_gate(db, raw)
            self._probe(db, ip)
            if not self._otp_allowed(db,row,branch,phone):
                return {'state':'closed','message':CLOSED_MESSAGE}
            phone=valid_phone(phone)
            token=''
            if 'phone' in row.keys():
                if not self._shared_memberships(db, row, phone):
                    return {'state':'not_found', 'message':'Номер не найден среди клиентов филиалов этих ворот. Свяжитесь с администратором.'}
            else:
                records = [(token, data) for token, data in self.links.get_users_by_phone(phone)
                           if str(data.get('branch_id')) == str(branch.branch_id)]
                if not records:
                    return {'state': 'not_found', 'message': 'Такой номер не найден среди клиентов этого филиала. Свяжитесь с администратором.'}
                if len(records) != 1:
                    return {'state': 'ambiguous', 'message': 'Для этого номера найдено несколько записей. Администратор поможет уточнить пропуск.'}
                token, data = records[0]
                if not self._active(data, branch.branch_id):
                    return {'state': 'no_pass', 'message': 'У вас нет действующего пропуска в этот филиал. Свяжитесь с администратором.'}
            recent = db.execute('SELECT created FROM identity_otp WHERE phone=? ORDER BY created DESC LIMIT 1', (phone,)).fetchone()
            if recent and recent['created'] > now - 60:
                raise OtpRateLimit(math.ceil(recent['created'] + 60 - now), 'Дождитесь окончания таймера повторной отправки.')
            ip_hash = self.identity._hash(ip)
            count = db.execute('SELECT count(*) FROM identity_otp WHERE created>? AND (phone=? OR ip_hash=?)', (now - 3600, phone, ip_hash)).fetchone()[0]
            if count >= 10:
                raise OtpRateLimit(3600, 'Лимит кодов исчерпан. Повторите через час.')
            challenge, code = uuid.uuid4().hex, f'{secrets.randbelow(1000000):06d}'
            branch_id='' if 'phone' in row.keys() else str(branch.branch_id)
            channel = qr_settings(self.identity, db, branch_id)['channel'] if branch_id else 'sms'
            subject = self._otp_subject(raw,phone,branch_id)
            db.execute('UPDATE identity_otp SET state="superseded" WHERE subject=? AND state IN ("sending","ready")', (subject,))
            db.execute('INSERT INTO identity_otp(id,subject,phone,code_hash,expires,state,created,ip_hash) VALUES(?,?,?,?,?,"sending",?,?)',
                       (challenge, subject, phone, self.identity._code_hash(challenge, code), now + 300, now, ip_hash))
            db.execute('INSERT INTO gate_qr_challenges VALUES(?,?,?,?,?)',
                       (challenge, self.identity._hash(raw), self.identity._hash(browser), branch_id, token))
        from message_templates import verification_code
        delivery = self.identity._send(channel, phone, verification_code(code),
                                      {'event': 'verification_code', 'purpose': 'otp', 'idempotency_key': challenge, 'branch_id': branch_id or None})
        ready = delivery.get('status') in {'sent', 'queued', 'success', 'network_accepted', 'accepted'} and delivery.get('delivery') not in {'simulated', 'dry_run', 'stub'}
        with self.product.connect() as db:
            # A later challenge may already have superseded this one.
            db.execute('UPDATE identity_otp SET state=?,delivery=? WHERE id=? AND state="sending"',
                       ('ready' if ready else 'failed', json.dumps({**delivery, 'channel':channel}), challenge))
        return {'state': 'code_required' if ready else 'delivery_failed', 'challenge_id': challenge,
                'retry_after': 60, 'phone_hint': '••• ' + phone[-4:], 'channel': channel, 'ready': ready,
                'message': 'Введите код из сообщения.' if ready else 'Не удалось отправить код. Повторите через минуту или обратитесь к администратору.'}

    def challenge_status(self, raw, browser):
        with self.product.connect() as db:
            gate_row,branch,_=self._public_gate(db, raw)
            row = db.execute('SELECT o.*,q.branch_id,q.client_token FROM identity_otp o JOIN gate_qr_challenges q ON q.challenge_id=o.id WHERE q.qr_hash=? AND q.browser_hash=? ORDER BY o.created DESC LIMIT 1',
                             (self.identity._hash(raw), self.identity._hash(browser))).fetchone()
            if not self._otp_allowed(db,gate_row,branch,row['phone'] if row else None):
                return {'state':'closed','message':CLOSED_MESSAGE,'challenge_id':None,'ready':False,'retry_after':0}
            if not row:
                return {'challenge_id': None, 'ready': False, 'retry_after': 0}
            if not self._challenge_scope(db,raw,gate_row,branch,row):
                return {'challenge_id':None,'ready':False,'retry_after':max(0,math.ceil(row['created']+60-self.clock()))}
            return {'challenge_id': row['id'], 'channel': json.loads(row['delivery'] or '{}').get('channel', 'sms'),
                    'ready': row['state'] == 'ready' and row['expires'] > self.clock() and row['attempts'] < 5,
                    'phone_hint': '••• ' + row['phone'][-4:], 'retry_after': max(0, math.ceil(row['created'] + 60 - self.clock()))}

    def _challenge_scope(self, db, raw, gate_row, branch, row):
        branch_id='' if 'phone' in gate_row.keys() else str(branch.branch_id)
        if (row['branch_id']==branch_id and bool(row['client_token'])==bool(branch_id)
                and row['subject']==self._otp_subject(raw,row['phone'],branch_id)):
            return True
        db.execute('UPDATE identity_otp SET state="superseded" WHERE id=? AND state IN ("sending","ready")',(row['id'],))
        return False

    def verify_code(self, raw, browser, challenge, code, *, remember=True):
        device = None
        with self.product.connect() as db:
            gate_row, branch, _ = self._public_gate(db, raw)
            if type(remember) is not bool:
                raise ValueError('Некорректная настройка запоминания устройства.')
            if not isinstance(challenge, str) or not re.fullmatch(r'[0-9a-f]{32}', challenge):
                raise ValueError('Запросите новый код.')
            row = db.execute('SELECT q.*,o.id,o.phone,o.subject FROM gate_qr_challenges q JOIN identity_otp o ON o.id=q.challenge_id WHERE q.challenge_id=? AND q.qr_hash=? AND q.browser_hash=?',
                             (challenge, self.identity._hash(raw), self.identity._hash(browser))).fetchone()
            if row and not self._otp_allowed(db,gate_row,branch,row['phone']):
                raise PermissionError(CLOSED_MESSAGE)
            otp = self.identity._check_otp(db, row['subject'], challenge, code) if row and self._challenge_scope(db,raw,gate_row,branch,row) else None
            if otp:
                device = self._issue_device(db, gate_row, branch, otp['phone'], DEVICE_SECONDS if remember else SESSION_DEVICE_SECONDS,
                                            expected_member=row['client_token'])
                db.execute('UPDATE identity_otp SET state=? WHERE id=?', ('used' if device else 'superseded',challenge))
        # Raising outside the transaction preserves the attempt budget.
        if device is None:
            raise ValueError('Код неверен или истёк, либо пропуск изменился. Запросите новый код.')
        return device

    def _issue_device(self, db, gate_row, branch, phone, ttl, *, expected_member=None):
        shared = 'phone' in gate_row.keys()
        if shared:
            members = self._shared_memberships(db, gate_row, phone)
            if not members:
                return None
        else:
            records = [(key, card) for key, card in self.links.get_users_by_phone(phone)
                       if str(card.get('branch_id')) == str(branch.branch_id)]
            if len(records) != 1 or not self._active(records[0][1], branch.branch_id):
                return None
            key = records[0][0]
            if expected_member is not None and key != expected_member:
                return None
            members = {str(branch.branch_id): [key]}
        device = secrets.token_urlsafe(32)
        now = self.clock()
        expires = now + ttl
        db.execute('DELETE FROM gate_qr_devices WHERE expires<=?', (now,))
        if shared:
            db.execute('DELETE FROM physical_qr_sessions WHERE expires<=?', (now,))
            db.execute('INSERT INTO physical_qr_sessions VALUES(?,?,?,?)',
                       (self._shared_session_hash(device), gate_row['phone'], phone, expires))
        for branch_id, tokens in members.items():
            if len(tokens) == 1:
                member_device = self._member_device(device, branch_id) if shared else device
                db.execute('INSERT INTO gate_qr_devices VALUES(?,?,?,?,?,0,?)',
                           (self.identity._hash(member_device), branch_id, tokens[0], phone, expires, now))
        return device

    def mini_device(self, raw, verified_phone):
        with self.product.connect() as db:
            row, branch, _ = self._public_gate(db, raw)
            if not self._otp_allowed(db, row, branch, verified_phone):
                raise PermissionError(CLOSED_MESSAGE)
            device = self._issue_device(db, row, branch, valid_phone(verified_phone), 600)
            if not device:
                raise PermissionError('Для этих ворот пропуск по вашему номеру недоступен.')
            return device

    def forget_device(self, raw, device, cookies=None):
        with self.product.connect() as db:
            group, branch, _ = self._public_gate(db, raw)
            if 'phone' in group.keys():
                proof=db.execute('SELECT phone FROM physical_qr_sessions WHERE token_hash=? AND gate_phone=?',(self._shared_session_hash(device),group['phone'])).fetchone()
                for owner,_ in self.shared.routes(db,group):
                    prior=(cookies or {}).get('gatebot_qr_'+str(owner.branch_id))
                    if prior:
                        db.execute('UPDATE gate_qr_devices SET revoked=1 WHERE token_hash=? AND branch_id=? AND (phone=? OR token_hash=?)',
                                   (self.identity._hash(prior),str(owner.branch_id),proof['phone'] if proof else None,self.identity._hash(device or '')))
                    elif not proof and device:
                        db.execute('UPDATE gate_qr_devices SET revoked=1 WHERE token_hash=? AND branch_id=?',(self.identity._hash(device),str(owner.branch_id)))
                db.execute('DELETE FROM physical_qr_sessions WHERE token_hash=? AND gate_phone=?',(self._shared_session_hash(device),group['phone']))
                return
            db.execute('UPDATE gate_qr_devices SET revoked=1 WHERE token_hash=? AND branch_id=?',
                       (self.identity._hash(device or ''), str(branch.branch_id)))

    def open(self, raw, device, request_id,choice=None):
        with self.product.connect() as db:
            group, branch, gate = self._public_gate(db, raw)
            original_device = device
            shared_hash = None
            if 'phone' in group.keys():
                state,selected=self._shared_state(db,group,device,choice)
                if state['state']=='closed': raise PermissionError(CLOSED_MESSAGE)
                if state['state']!='active' or not selected:
                    raise PermissionError('Выберите филиал с действующим пропуском.')
                branch,gate,device=selected
                shared_hash = digest(group['token'])
                if choice is not None and str(branch.branch_id)!=choice:
                    raise PermissionError('Доступ к выбранному филиалу изменился. Обновите страницу.')
            verified = self._device(db, branch.branch_id, device)
            if not access_hours_state(self.branches,branch.branch_id,at=self.clock(),card=verified[1] if verified else None)['open']:
                return {'status':'error','code':'outside_working_hours','http_status':403,'message':CLOSED_MESSAGE,'confirmed':False}
            if not verified or not self._active(verified[1], branch.branch_id):
                raise PermissionError('Подтвердите номер телефона и действующий пропуск.')
            row, _ = verified
            token, phone = row['client_token'], row['phone']
            local = db.execute('SELECT token FROM gate_qr_links WHERE branch_id=? AND gate_id=?',
                               (str(branch.branch_id), gate.stable_id)).fetchone()
            proof = QrCommandProof(
                branch_id=str(branch.branch_id), gate_id=gate.stable_id, member_hash=row['token_hash'],
                local_qr_hash=digest(local['token']) if local else None, shared_qr_hash=shared_hash,
                session_hash=self._shared_session_hash(original_device) if original_device != device else None,
            )
        # The shared service rechecks authorization under its admission lock and
        # owns the quota, idempotency, cooldown and single hardware queue.
        return self.access.open_for_token(token, gate.id, request_id=proof.request_key(request_id or uuid.uuid4().hex),
                                          expected_phone=phone, expected_gate_id=gate.stable_id, qr_proof=proof)
