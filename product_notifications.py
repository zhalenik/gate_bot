"""Durable application notifications; the runtime owns the only delivery worker."""
from datetime import datetime, timezone
from html import escape
import hashlib
import json
import threading
import time
import uuid

from identity_service import admin_receives_event
from link_manager import access_is_active, normalize_phone
from pass_notifications import timely_grant
from notification_policy import (client_delivery_enabled, client_event_enabled, delivery_audience,
                                 expire_waiting, queue_policy, transport_enabled, waiting_state)
from storage import config
from storage.sql_documents import read_document


TITLES = {
    'transport_lost':'Соединение потеряно', 'transport_recovered':'Соединение восстановлено',
    'client_message': 'Сообщение клиента', 'pass_requested': 'Клиент запрашивает пропуск',
    'client_preferences_changed': 'Клиент изменил каналы уведомлений',
    'pass_request_auto_granted': 'Пропуск под запрос выдан автоматически',
    'gate_requested': 'Запрос открытия ворот', 'gate_denied': 'Доступ к воротам отклонён',
    'gate_error': 'Ошибка команды ворот', 'admin_contact_requested': 'Запрошен контакт администратора',
    'invitation_accepted': 'Приглашение администратора принято', 'access_changed': 'Пропуск изменён',
    'crm_error': 'Связь с YCLIENTS недоступна', 'crm_recovered': 'Связь с YCLIENTS восстановлена',
    'modem_error': 'Модем недоступен', 'modem_recovered': 'Связь с модемом восстановлена',
    'delivery_failed': 'Уведомление не отправлено', 'subscription_expiring': 'Подписка скоро закончится',
    'subscription_expired': 'Подписка закончилась', 'quota_warning': 'Квота подходит к концу',
    'quota_exhausted': 'Квота исчерпана', 'sms_received': 'Входящая SMS', 'call_received': 'Входящий звонок',
    'person_registered': 'Новый пользователь личного кабинета',
    'branch_registered': 'Зарегистрирован филиал', 'marketplace_disconnected': 'Подключение к YCLIENTS отключено',
}


class ProductNotifications:
    def __init__(self, identity, links, branches, billing, *, sender=None, telephony=None, pwa=None):
        self.identity, self.links, self.branches, self.billing = identity, links, branches, billing
        self.store = identity.product
        self.sender = sender or self.send
        self.telephony = telephony
        self.claim_verification_calls = None
        if pwa is None:
            from pwa_service import PwaService
            pwa = PwaService(identity)
        self.pwa = pwa
        self.hardware = None
        self.support = None
        self.stop_event = threading.Event()
        self.thread = None
        self.menu_thread = None
        self._menu_refreshers = []
        self._last_modem = None
        self._last_error = None
        with self.store.connect() as db:
            from native_gate import setup
            setup(db)
            db.execute('CREATE TABLE IF NOT EXISTS message_outbox(id TEXT PRIMARY KEY,audience TEXT NOT NULL,event TEXT NOT NULL,branch_id TEXT,channel TEXT NOT NULL,recipient TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL,result TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS notification_inbox(id TEXT PRIMARY KEY,person_id TEXT NOT NULL,branch_id TEXT,event TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL,read_at REAL)')
            db.execute('CREATE INDEX IF NOT EXISTS inbox_person_time ON notification_inbox(person_id,created DESC,id DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS inbox_person_type ON notification_inbox(person_id,event,read_at)')
            db.execute('CREATE TABLE IF NOT EXISTS message_effects(id TEXT PRIMARY KEY,state TEXT NOT NULL,result TEXT,created REAL NOT NULL)')
            db.execute("CREATE INDEX IF NOT EXISTS queued_effects ON message_effects(id) WHERE state='queued'")
            db.execute('CREATE TABLE IF NOT EXISTS client_direct_notices(id TEXT PRIMARY KEY,branch_id TEXT NOT NULL,channel TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS client_notice_branch_time ON client_direct_notices(branch_id,created)')
            db.execute('CREATE INDEX IF NOT EXISTS outbox_branch_time ON message_outbox(branch_id,created)')
            db.execute('CREATE INDEX IF NOT EXISTS outbox_waiting ON message_outbox(state,created) WHERE state IN ("pending","queued")')
            db.execute("CREATE INDEX IF NOT EXISTS outbox_dispatch ON message_outbox(updated,created,id) WHERE state='pending'")
            db.execute('CREATE TABLE IF NOT EXISTS notification_bridge(id TEXT PRIMARY KEY,created REAL NOT NULL)')

    def _encrypt(self, payload):
        return self.identity._fernet().encrypt(json.dumps(payload, ensure_ascii=False).encode()).decode()

    def _decrypt(self, value):
        return json.loads(self.identity._fernet().decrypt(value.encode()))

    def _enqueue(self, key, audience, event, branch, channel, target, payload, db, *, created=None, template_card=None):
        key = hashlib.sha256(key.encode()).hexdigest()
        if audience in {'client', 'desk_reply'} and not client_event_enabled(db, event, branch or payload.get('beacon_branch')):
            return key
        if audience in ('client','desk_reply') and event in ('access_granted','ble_result','desk_reply'):
            from message_templates import branch_message
            token = payload.get('token')
            card = read_document(db, 'links.json').get(token, {}) if token else (template_card or {})
            settings = read_document(db, 'branches.json').get(str(branch or payload.get('beacon_branch')), {})
            url = config.BASE_URL.rstrip('/') + ('/opn/' + token if token else '/person')
            content = payload['text']
            if channel == 'push' and event == 'desk_reply':
                from pwa_service import client_push_text
                content = client_push_text(event)
            payload = {**payload, 'text': branch_message(settings, channel, card, url, event=event, message=content)}
        elif channel == 'push' and event != 'ble_result':
            from pwa_service import client_push_text
            payload = {**payload,'text':client_push_text(event)}
        db.execute('INSERT OR IGNORE INTO message_outbox VALUES(?,?,?,?,?,?,?,"pending",?,?,NULL)',
                   (key, audience, event, str(branch) if branch is not None else None, channel,
                    hashlib.sha256(str(target).encode()).hexdigest(),
                    self._encrypt({**payload, 'target': str(target)}), time.time() if created is None else created, time.time()))
        return key

    def welcome(self, person_id, branch_id, username):
        """A non-secret welcome letter, committed together with the new account."""
        with self.store.connect() as db:
            person = db.execute('SELECT name,email FROM persons WHERE id=?', (person_id,)).fetchone()
            contact = self.identity.admin_preferences(username)
            if not person or contact.get('person_id') != person_id or not contact.get('email'):
                return
            branch = self.branches.get_branch(branch_id)
            if not branch:
                return
            details = {'name': person['name'], 'branch_name': branch.name,
                       'yclients_enabled': getattr(branch, 'yclients_enabled', True)}
            self._enqueue('admin-welcome:' + str(person_id) + ':' + str(branch_id),
                          'welcome', 'admin_welcome', branch_id, 'email', contact['email'],
                          {'person_id': person_id, 'username': username, 'welcome': details,
                           'text': 'Добро пожаловать в GateBot. Вход: ' + config.BASE_URL + '/admin/login'}, db)

    def access_transition(self, payload):
        self.event('access_changed', payload.get('branch_id'), {
            'event_id': hashlib.sha256(json.dumps([payload.get('token'), payload.get('event'),
                         payload.get('access_revision', 0), payload.get('access_expires')]).encode()).hexdigest(),
            'client_name': payload.get('user_name'),
            'message': 'Пропуск активирован' if payload.get('event') == 'granted' else 'Срок или права пропуска изменены'})
        self.enqueue(payload)

    def enqueue(self, payload, *, only_channel=None, created=None):
        if not payload.get('mailing_enabled') or not timely_grant(payload.get('event'), payload):
            return
        token = payload.get('token')
        try:
            prefs = self.identity.prefs_for_token(token)
        except (ValueError, PermissionError):
            return
        if not prefs['enabled']:
            return
        event = 'access_granted'
        from message_templates import pass_link
        text = pass_link(config.BASE_URL + '/opn/' + token)
        stamp = [payload.get('access_revision',0),payload.get('access_expires')]
        self._client_channels(token, payload, prefs, event, text, stamp, only_channel=only_channel, created=created)

    def _beacon_contacts(self, db, phone, branch_id, *, allow_paused=False):
        """Use personal verified contacts and honour the applicable branch preferences."""
        if not allow_paused and not client_delivery_enabled(db,branch_id):
            return {}
        contacts=self.identity.people.contacts(phone)
        email=db.execute('SELECT verified_email FROM phone_people WHERE phone=? AND email=verified_email',(phone,)).fetchone()
        if email and email['verified_email']:
            contacts['email']=email['verified_email']
        if not contacts:
            return {}
        cards=[(token,card) for token,card in self.identity.people.cards(phone).items()
               if not card.get('is_temporary') and (branch_id is None or str(card['branch_id'])==str(branch_id))]
        if not cards:
            return contacts
        allowed={}
        for token,card in cards:
            if not card.get('mailing_enabled') or (not allow_paused and not client_delivery_enabled(db,card['branch_id'])):
                continue
            prefs=self.identity.prefs_for_token(token)
            for channel,field in (('telegram','tg_id'),('max','max_id'),('email','email')):
                if channel in contacts and str(card.get(field))==contacts[channel] and prefs['effective_channels'].get(channel):
                    allowed[channel]=contacts[channel]
        return allowed

    def beacon_result(self, phone, token, text, request_id):
        with self.store.connect() as db:
            current=self.links.load_links().get(token) if token else None
            if token and (not current or current.get('system_phone') or normalize_phone(current.get('phone'))!=phone):
                return
            if not current or current.get('is_temporary'):
                branch_id=str(current['branch_id']) if current else None
                for channel,target in self._beacon_contacts(db,phone,branch_id,allow_paused=True).items():
                    self._enqueue(json.dumps([request_id,channel,target]),'client','ble_result',None,
                                  channel,target,{'text':text,'phone':phone,'beacon_branch':branch_id},db,
                                  template_card=current)
                return
            if not current.get('mailing_enabled'):
                return
            try:
                prefs = self.identity.prefs_for_token(token)
            except (ValueError,PermissionError):
                return
            if prefs['enabled']:
                self._client_channels(token,current,prefs,'ble_result',text,[request_id])

    def _client_channels(self,token,payload,prefs,event,text,stamp,*,only_channel=None,created=None):
        revision = payload.get('access_revision',0) if event=='access_granted' else None
        metadata = {'text':text,'token':token,'revision':revision,'person_id':prefs['person_id']}
        if event=='ble_result':
            metadata['phone'] = normalize_phone(payload.get('phone'))
        targets = {'telegram': payload.get('tg_id'), 'max': payload.get('max_id'),
                   'sms': payload.get('phone'),
                   'email': prefs.get('email') if prefs.get('email_verified') else None}
        with self.store.connect() as db:
            for channel, enabled in prefs['channels'].items():
                if only_channel is not None and channel != only_channel:
                    continue
                if channel == 'push':
                    if enabled:
                        for target in self.pwa.targets(db,token,payload.get('branch_id'),prefs['person_id']):
                            key=json.dumps([token,event,*stamp,'push',target])
                            self._enqueue(key,'client',event,payload.get('branch_id'),'push',target,
                                {**metadata,'preference_channel':'push'},db,created=created)
                    continue
                target = targets.get(channel)
                physical_channel = channel
                if channel == 'messengers':
                    from messenger_service import MessengerService
                    plan = MessengerService(self.identity).plan(db, payload.get('branch_id'), token)
                    if not plan['connected']:
                        continue
                    # An SMS from the modem uses the customer's separate SMS
                    # choice. The SMS iteration also prevents a duplicate send.
                    if plan['provider'] == 'sms':
                        continue
                    physical_channel, target = plan['provider'], plan['target']
                if not enabled or not target:
                    continue
                key = json.dumps([token,event,*stamp,physical_channel,target])
                self._enqueue(key, 'client', event, payload.get('branch_id'), physical_channel, target,
                              {**metadata,'preference_channel':channel},db,created=created)

    def event(self, event, branch_id, payload=None):
        if event not in TITLES:
            return
        payload = payload or {}
        branch = self.branches.get_branch(branch_id) if branch_id is not None else None
        title = TITLES[event]
        lines = [title + (' · ' + branch.name if branch else '')]
        for field in ('client_name', 'gate_label', 'phone', 'time', 'text', 'message', 'delivery'):
            value = payload.get(field)
            if value not in (None, ''):
                lines.append(str(value))
        if payload.get('days_remaining') is not None:
            lines.append('До окончания: ' + str(max(0, payload['days_remaining'])) + ' дн.')
        if payload.get('quota') is not None:
            resource='SMS-части' if payload.get('resource')=='sms' else 'Команды ворот'
            lines.append(resource + ': использовано ' + str(payload.get('spent', 0)) + ' из ' + str(payload['quota']))
        text = '\n'.join(lines)
        # Repeated outages are grouped into ten-minute intervals; call/SMS and
        # billing events provide stable event IDs and never use time deduplication.
        event_id = payload.get('event_id') or hashlib.sha256(json.dumps(
            [event, branch_id, payload, int(time.time() // 600)], sort_keys=True).encode()).hexdigest()
        contacts = self.identity.contacts_for_admin_events(branch_id, event)
        desk_context = {key: payload[key] for key in ('thread_id','desk_message_id') if key in payload and event in ('client_message','pass_requested')}
        with self.store.connect() as db:
            # A scheduler/transport callback may outlive its branch. Check in
            # the write transaction so deletion cannot leave a new orphan event.
            if branch_id is not None and str(branch_id) not in read_document(db, 'branches.json'):
                return
            for contact in contacts:
                key = json.dumps([event, event_id, contact['person_id'], contact['channel']])
                self._enqueue(key, 'admin', event, branch_id, contact['channel'], contact['target'],
                    {'text': text, 'person_id': contact['person_id'], 'username': contact['username'], **desk_context}, db)
            # The web inbox is available even if external channels are disabled.
            for row in db.execute('SELECT username,person_id FROM web_accounts').fetchall():
                try:
                    admin = self.identity.web_admin(row['username'])
                except PermissionError:
                    continue
                if not admin_receives_event(admin, branch_id, event) or not self.identity.event_selected(db,row['person_id'],event):
                    continue
                if self.pwa:
                    for device in self.pwa.office.targets(db, admin, event):
                        self._enqueue(json.dumps([event,event_id,device]),'office',event,branch_id,'office_push',device,
                                      {'text':'Новое событие в кабинете филиала',**desk_context},db)
                key = hashlib.sha256(json.dumps([event, event_id, row['person_id']]).encode()).hexdigest()
                db.execute('INSERT OR IGNORE INTO notification_inbox VALUES(?,?,?,?,?,?,NULL)',
                           (key, row['person_id'], str(branch_id) if branch_id is not None else None,
                            event, self._encrypt({'text': text, **desk_context}), time.time()))

    def _allowed(self, row, payload):
        beacon = row['audience']=='client' and row['event']=='ble_result'
        if row['audience'] in {'client','desk_reply'}:
            with self.store.connect() as db:
                branch = row['branch_id'] if row['branch_id'] is not None else payload.get('beacon_branch')
                if (waiting_state(queue_policy(db), row['created'], time.time())
                        or not client_event_enabled(db, row['event'], branch)
                        or not client_delivery_enabled(db, branch)):
                    return False
                if beacon and not payload.get('token'):
                    return self._beacon_contacts(db,payload['phone'],branch).get(row['channel'])==payload['target']
        if row['audience'] == 'office':
            with self.store.connect() as db:
                return bool(self.pwa and self.pwa.office.recipient(db,payload['target'],row['branch_id'],row['event']))
        if row['audience'] == 'welcome':
            with self.store.connect() as db:
                try:
                    admin = self.identity._admin(db, payload['username'])
                except PermissionError:
                    return False
                contact = self.identity._admin_contact(db, admin)
                return bool(contact['email'] and contact['email'] == payload['target'] and
                            admin.get('person_id') == payload['person_id'] and
                            row['branch_id'] in admin['branch_ids'])
        if row['audience'] == 'admin':
            return any(c['person_id'] == payload['person_id'] and c['channel'] == row['channel'] and
                       str(c['target']) == payload['target'] for c in
                       self.identity.contacts_for_admin_events(row['branch_id'], row['event']))
        current = self.links.load_links().get(payload.get('token'))
        if row['audience'] == 'desk_reply':
            if not current or str(current.get('branch_id')) != row['branch_id'] or (normalize_phone(current.get('phone')) or '') != payload.get('phone'):
                return False
            with self.store.connect() as db:
                if not db.execute('SELECT 1 FROM desk_threads WHERE id=? AND branch_id=? AND token=? AND phone=?',
                                  (payload.get('thread_id'),row['branch_id'],payload.get('token'),payload.get('phone'))).fetchone():
                    return False
            if payload.get('revision') is not None and (not access_is_active(current) or current.get('access_revision',0)!=payload['revision']):
                return False
            if row['channel']=='push':
                with self.store.connect() as db:
                    return self.pwa.allowed(db,payload['target'],payload['token'],row['branch_id'],event='desk_reply')
            field = {'telegram':'tg_id', 'max':'max_id'}.get(row['channel'])
            return bool(field and current.get(field) and str(current[field]) == payload['target'])
        if not current or not current.get('mailing_enabled'):
            return False
        if beacon:
            if (str(current.get('branch_id'))!=row['branch_id'] or current.get('system_phone')
                    or normalize_phone(current.get('phone'))!=payload['phone']):
                return False
        elif not timely_grant(row['event'], current) or current.get('access_revision',0)!=payload.get('revision'):
            return False
        try:
            prefs = self.identity.prefs_for_token(payload['token'])
        except (ValueError, PermissionError):
            return False
        logical_channel = payload.get('preference_channel') or ('messengers' if row['channel'] in {'chatpush', 'yclients'} else row['channel'])
        if not prefs['enabled'] or not prefs['channels'].get(logical_channel):
            return False
        if row['channel']=='push':
            with self.store.connect() as db:
                return self.pwa.allowed(db,payload['target'],payload['token'],row['branch_id'],revision=payload.get('revision'),event=row['event'])
        target = {'telegram': current.get('tg_id'), 'max': current.get('max_id'),
                  'sms': current.get('phone'),
                  'email': prefs.get('email') if prefs.get('email_verified') else None}.get(row['channel'])
        if logical_channel == 'messengers':
            from messenger_service import MessengerService
            with self.store.connect() as db:
                plan = MessengerService(self.identity).plan(db, row['branch_id'], payload['token'])
            if not plan['connected'] or plan['provider'] != row['channel']:
                return False
            if plan['provider']=='sms' and not prefs['channels'].get('sms'):
                return False
            target = plan['target']
        if str(target) != payload['target']:
            return False
        return beacon or access_is_active(current) == (row['event'] == 'access_granted')

    def send(self, channel, target, text, context):
        """Explicit service delivery, never retries an ambiguous external effect."""
        if self.stop_event.is_set():
            return {'status': 'failed', 'code': 'runtime_stopping'}
        audience = delivery_audience(context)
        if not transport_enabled(audience):
            return {'status': 'failed', 'code': 'outbound_disabled'}
        if channel == 'yclients' and not config.YCLIENTS_ENABLED:
            return {'status': 'pending', 'code': 'yclients_disabled'}
        if channel in {'telegram', 'max'}:
            module = __import__('telegram_bot' if channel == 'telegram' else 'max_bot')
            if not module.status().get('ready'):
                return {'status': 'pending', 'code': 'bot_not_ready'}
        effect_id = hashlib.sha256(json.dumps([channel, context.get('idempotency_key') or uuid.uuid4().hex]).encode()).hexdigest()
        with self.store.connect() as db:
            branch_id=context.get('branch_id')
            if channel in {'sms','chatpush'} and context.get('client_token'):
                card = read_document(db,'links.json').get(context['client_token']) or {}
                if card.get('system_phone'):
                    return {'status':'skipped','code':'guest_phone_missing','confirmed':False}
            if branch_id is not None:
                if str(branch_id) not in read_document(db,'branches.json'):
                    # Registration can send its proof before creating a branch.
                    # Deletion removes existing branch challenges atomically.
                    # Claiming a send here makes deletion wait for its outcome.
                    pending_otp=(context.get('purpose')=='otp' and context.get('billing_exempt')=='registration' and db.execute(
                        'SELECT 1 FROM identity_otp WHERE id=? AND state="sending"',
                        (context.get('idempotency_key'),)).fetchone())
                    if not pending_otp:
                        return {'status':'skipped','code':'branch_deleted','confirmed':False}
            if audience == 'client':
                if context.get('event') == 'manual_pass' and context.get('client_token'):
                    from message_templates import branch_message
                    token = context['client_token']
                    card = read_document(db,'links.json').get(token, {})
                    if str(card.get('branch_id')) != str(branch_id):
                        return {'status':'skipped','code':'recipient_changed','confirmed':False}
                    settings = read_document(db,'branches.json').get(str(branch_id), {})
                    text = branch_message(settings, channel, card, config.BASE_URL.rstrip('/')+'/opn/'+token, event='manual_pass')
                if not client_delivery_enabled(db,branch_id):
                    return {'status':'failed','code':'outbound_disabled','confirmed':False}
                if not client_event_enabled(db,context.get('event'),branch_id):
                    return {'status':'skipped','code':'event_disabled','confirmed':False,
                            'message':'Этот вид уведомлений отключён в правилах отправки.'}
                if context.get('queued_at') is not None:
                    state=waiting_state(queue_policy(db),context['queued_at'],time.time())
                    if state:
                        return {'status':state,'confirmed':False}
            previous = db.execute('SELECT * FROM message_effects WHERE id=?', (effect_id,)).fetchone()
            if previous:
                if previous['state'] == 'unknown':
                    return {'status': 'unknown', 'delivery': 'unknown', 'code': 'effect_result_unknown'}
                return json.loads(previous['result']) if previous['result'] else {'status': 'unknown', 'code': 'effect_in_progress'}
            if channel=='sms' and branch_id is not None and (context.get('preference_channel')=='sms' or context.get('event')=='manual_pass'):
                branch=read_document(db,'branches.json').get(str(branch_id),{})
                if branch.get('sms_notifications_enabled') is not True:
                    return {'status':'failed','code':'sms_notifications_disabled',
                            'message':'SMS-уведомления выключены в настройках филиала','confirmed':False}
            created = time.time()
            db.execute('INSERT INTO message_effects VALUES(?,"sending",NULL,?)', (effect_id, created))
            if audience == 'client':
                context={**context,'queued_at':context.get('queued_at',created)}
            if audience == 'client' and branch_id is not None and not context.get('audience'):
                content = self._encrypt({'text':text,'target':str(target),'token':context.get('client_token')})
                db.execute('INSERT INTO client_direct_notices VALUES(?,?,?,?,?)',(effect_id,str(branch_id),channel,content,created))
        result = {'status': 'failed', 'code': 'channel_unavailable'}
        sms_record = None
        sms_journal = None
        sms_reserved = False
        try:
            if channel in {'telegram', 'max'}:
                module = __import__('telegram_bot' if channel == 'telegram' else 'max_bot')
                if module.status().get('ready'):
                    thread_id, message_id = context.get('thread_id'), context.get('desk_message_id')
                    actions = []
                    if thread_id and context.get('event') in ('client_message','pass_requested'):
                        actions.append({'label':'Ответить','callback':f'x:respond:{thread_id}'})
                        if context['event']=='pass_requested' and message_id:
                            actions.insert(0,{'label':'Выдать разовый пропуск','callback':f'x:approve:{thread_id}:{message_id}'})
                    sent = module.notify_text(str(target), text, actions=actions) if actions else module.notify_text(str(target), text)
                    result = {'status': 'accepted' if sent else 'unknown', 'confirmed': False}
            elif channel == 'push':
                result = self.pwa.deliver(target,{**context,'ble_message':text,'notification_text':text})
            elif channel == 'office_push':
                result = self.pwa.office.deliver(target,context)
            elif channel == 'email':
                from smtp_mailing import send_email
                if context.get('event') == 'admin_welcome':
                    from welcome_email import render_welcome
                    subject = 'Добро пожаловать в GateBot'
                    html = render_welcome(context.get('welcome') or {}, config.BASE_URL)
                else:
                    subject, html = 'GateBot — уведомление', '<p>' + escape(text).replace('\n', '<br>') + '</p>'
                sent = send_email(target, subject, html, audience=audience)
                result = {'status': 'accepted' if sent else 'failed', 'confirmed': False}
            elif channel == 'yclients' and context.get('event') == 'api_verification_code':
                from service_api import send_yclients_code
                result = send_yclients_code(self.identity, self.branches, context['branch_id'], target, text)
            elif channel in {'chatpush', 'yclients'} and context.get('purpose') == 'integration_test':
                from integration_test_delivery import IntegrationTestDelivery
                result = IntegrationTestDelivery(self.identity).deliver(channel, target, text, context)
            elif channel == 'yclients' or (channel == 'chatpush' and context.get('preference_channel') == 'messengers'):
                from messenger_service import MessengerService
                result = MessengerService(self.identity).send(context.get('branch_id'), context.get('client_token'), channel, target, text)
            elif channel == 'chatpush':
                from chatpush import send_message
                result = send_message(target, text, context.get('branch_id'),
                    credentials=self.identity.integration_credentials(context.get('branch_id'), 'chatpush'), external_id=effect_id, audience=audience)
            elif channel == 'sms':
                import sim800c
                from sms_submit import encode_submit
                parts = encode_submit(target, text)  # Validate before entering the hardware queue.
                queue = sim800c._get_queue()
                # Every SMS, including verification codes, belongs in the
                # private superadmin conversation archive. The ordinary audit
                # and public queue status still contain no phone/text/code.
                sms_journal = queue.journal
                sms_record = sms_journal.add('sms', 'outgoing', id=effect_id,
                    phone=target, text=text, status='simulated' if queue.dry_run else 'queued',
                    total_parts=len(parts), segments=[], read=True, actor='GateBot',
                    branch_id=context.get('branch_id'), client_token=context.get('client_token'),
                    purpose='verification' if context.get('purpose') == 'otp' else 'notification')
                if queue.dry_run:
                    result = {'status': 'failed', 'delivery': 'simulated', 'code': 'hardware_required'}
                else:
                    admission={'allowed':True}
                    if context.get('branch_id') is not None and context.get('billing_exempt')!='registration':
                        admission=self.billing.sms.reserve_sms(context['branch_id'],effect_id,len(parts),phone=target,
                            client_token=context.get('client_token'),purpose=context.get('event') or context.get('purpose'))
                        sms_reserved=admission['allowed']
                    if not admission['allowed']:
                        messages={'sms_quota_exhausted':'Недостаточно SMS в тарифе. Подключите пакет SMS в разделе «Подписка».',
                                  'sms_recipient_changed':'Данные получателя изменились. Обновите карточку клиента.'}
                        result={'status':'failed','code':admission['reason'],'confirmed':False,
                                'message':messages.get(admission['reason'],'SMS недоступна: проверьте срок и состояние подписки филиала.')}
                    else:
                        sensitive = context.get('purpose') == 'otp'
                        result = queue.add_manual('sms', target, text=text, record_id=sms_record,
                                                 sensitive=sensitive, priority=sensitive, command_id=effect_id, branch_id=context.get('branch_id'),
                                                 before_submit=lambda key=effect_id,ctx=dict(context):self._authorize_queued_sms(key,ctx))
        except Exception as exc:
            result = {'status': 'unknown', 'code': 'transport_result_unknown'}
            if channel == 'max':
                from max_api import MaxApiError
                if isinstance(exc, MaxApiError):
                    # A multi-part send may have partially succeeded. Preserve
                    # uncertainty and expose only the adapter's safe diagnostic.
                    result.update(exc.diagnostic())
        if sms_record:
            result['record_id'] = sms_record
            # The hardware worker owns accepted commands and can finish before
            # add_manual returns. Never overwrite its terminal status as queued.
            if result.get('status') != 'success':
                sms_journal.update(sms_record,
                    status=result.get('delivery') or ('failed' if result.get('status') == 'error' else result.get('status', 'unknown')),
                    code=result.get('code'))
        if sms_reserved:
            outcome=result.get('delivery') or result.get('status','unknown')
            self.billing.sms.finish_sms(effect_id, 'unknown' if outcome=='success' else outcome,
                                        segments=result.get('segments'))
        with self.store.connect() as db:
            state = result.get('delivery') or result.get('status', 'unknown')
            db.execute("""UPDATE message_effects SET state=CASE WHEN state='submitting_sms' AND ?='queued'
                          THEN state ELSE ? END,result=? WHERE id=? AND state NOT IN ('expired','cancelled')""",
                       (state, state, json.dumps(result), effect_id))
        return result

    def _authorize_queued_sms(self, effect_id, context):
        if delivery_audience(context) != 'client':
            return self._sms_allowed(effect_id, context)
        # Serialize the last permission check with clearing the waiting queue.
        # The modem calls it immediately before submitting the first segment.
        with self.store.connect() as db:
            if context.get('queued_at') is not None and waiting_state(queue_policy(db),context['queued_at'],time.time()):
                return False
            if (not client_event_enabled(db,context.get('event'),context.get('branch_id'))
                    or not self._sms_allowed(effect_id,context)):
                return False
            db.execute("UPDATE message_effects SET state='submitting_sms' WHERE id=? AND state IN ('sending','queued')",(effect_id,))
            if context.get('audience') in ('client','desk_reply'):
                db.execute("UPDATE message_outbox SET state='submitting_sms' WHERE id=? AND state IN ('sending','queued')",
                           (context['idempotency_key'],))
            return True

    def _sms_allowed(self, effect_id, context):
        audience = delivery_audience(context)
        if not transport_enabled(audience):
            return False
        branch_id=context.get('branch_id')
        if audience == 'client':
            with self.store.connect() as db:
                if not client_delivery_enabled(db,branch_id):
                    return False
                if context.get('client_token') and read_document(db,'links.json').get(context['client_token'],{}).get('system_phone'):
                    return False
        if branch_id is not None and context.get('billing_exempt')!='registration':
            if not self.billing.sms.authorize_sms(effect_id):
                return False
        if context.get('preference_channel') in {'sms','messengers'} or context.get('event')=='manual_pass':
            branch=self.branches.get_branch(branch_id)
            if not branch or not getattr(branch,'sms_notifications_enabled',False):
                return False
        if context.get('event') in {'access_granted','access_revoked'}:
            current=self.links.load_links().get(context.get('client_token'))
            if (not timely_grant(context['event'], current) or str(current.get('branch_id'))!=str(branch_id) or
                    current.get('access_revision',0)!=context.get('access_revision') or
                    access_is_active(current)!=(context['event']=='access_granted')):
                return False
            try:
                prefs = self.identity.prefs_for_token(context.get('client_token'))
                if context.get('preference_channel') == 'messengers':
                    from messenger_service import MessengerService
                    with self.store.connect() as db:
                        plan = MessengerService(self.identity).plan(db,branch_id,context.get('client_token'))
                    return bool(plan['connected'] and plan['provider']=='sms' and prefs['effective_channels'].get('sms'))
                return bool(prefs['effective_channels'].get('sms'))
            except (ValueError,PermissionError):
                return False
        if context.get('event')=='ble_result':
            with self.store.connect() as db:
                row=db.execute('SELECT * FROM message_outbox WHERE id=?',(context.get('idempotency_key'),)).fetchone()
                return bool(row and self._allowed(row,self._decrypt(row['payload'])))
        return True

    def process_once(self):
        with self.store.connect() as db:
            expire_waiting(db)
        if config.outbound_enabled('client') or config.outbound_enabled('admin'):
            for _ in range(10):
                if self.stop_event.is_set():
                    break
                with self.store.connect() as db:
                    waiting = [channel for channel in ('telegram', 'max', 'email', 'yclients') if not self._channel_ready(channel)]
                    condition = ' AND channel NOT IN (' + ','.join('?' for _ in waiting) + ')' if waiting else ''
                    if not config.outbound_enabled('admin'):
                        condition += " AND audience IN ('client','desk_reply')"
                    paused = []
                    if not config.outbound_enabled('client'):
                        condition += " AND audience NOT IN ('client','desk_reply')"
                    else:
                        paused = [key for key, branch in read_document(db,'branches.json').items()
                                  if not branch.get('client_notifications_enabled',True)]
                        if paused:
                            condition += """ AND (audience NOT IN ('client','desk_reply') OR branch_id IS NULL
                                             OR branch_id NOT IN (SELECT value FROM json_each(?)))"""
                            waiting.append(json.dumps(paused))
                    # Guest BLE responses are private to the user. Their optional
                    # branch appears only inside the encrypted payload, never the tenant journal.
                    candidates = db.execute('SELECT * FROM message_outbox WHERE state="pending"' + condition + ' ORDER BY updated,created,id', waiting)
                    row = next((r for r in candidates if not (paused and r['branch_id'] is None and
                                r['event']=='ble_result' and self._decrypt(r['payload']).get('beacon_branch') in paused)), None)
                    if not row:
                        break
                    row = dict(row)
                    payload = self._decrypt(row['payload'])
                    allowed = self._allowed(row, payload)
                    db.execute('UPDATE message_outbox SET state=?,updated=? WHERE id=?',
                               ('sending' if allowed else 'skipped', time.time(), row['id']))
                if not allowed:
                    continue
                if self.stop_event.is_set():
                    with self.store.connect() as db:
                        db.execute('UPDATE message_outbox SET state="pending",updated=? WHERE id=?', (time.time(), row['id']))
                    break
                result = self.sender(row['channel'], payload['target'], payload['text'], {
                    'event': row['event'], 'audience':row['audience'], 'branch_id': row['branch_id'], 'idempotency_key': row['id'],
                    'queued_at':row['created'],
                    'welcome': payload.get('welcome'), 'client_token': payload.get('token'),
                    'access_revision':payload.get('revision'),
                    'thread_id':payload.get('thread_id'), 'desk_message_id':payload.get('desk_message_id'),
                    'preference_channel': ('messengers' if row['audience'] == 'client' and row['channel'] in {'chatpush','yclients'} else payload.get('preference_channel'))})
                state = result.get('delivery') or result.get('status', 'unknown')
                with self.store.connect() as db:
                    db.execute("""UPDATE message_outbox SET state=CASE WHEN state='submitting_sms' AND ?='queued'
                                  THEN state ELSE ? END,updated=?,result=? WHERE id=? AND state NOT IN ('expired','cancelled')""",
                               (state, state, time.time(), json.dumps(result), row['id']))
                if state in {'failed', 'unknown', 'error'} and row['event'] != 'delivery_failed':
                    self.event('delivery_failed', row['branch_id'], {
                        'event_id': row['id'], 'message': 'Канал: ' + row['channel'] + '. Проверьте подключение и адрес получателя.'})
        if self.stop_event.is_set():
            return
        for notice in self.billing.due_notices():
            self.event(notice['event_type'], notice['branch_id'], {**notice.get('payload', {}), 'event_id': notice['id']})
            self.billing.acknowledge_notice(notice['id'])
        self.bridge_telephony()
        self.reconcile_hardware()
        if self.support and not self.stop_event.is_set():
            self.support.process_once(limit=5)

    def effect_status(self, channel, idempotency_key):
        effect_id=hashlib.sha256(json.dumps([channel,idempotency_key]).encode()).hexdigest()
        with self.store.connect() as db:
            row=db.execute('SELECT state,result FROM message_effects WHERE id=?',(effect_id,)).fetchone()
        if not row:return None
        result=json.loads(row['result'] or '{}')
        return {'status':row['state'],'delivery':row['state'],'code':result.get('code'),'confirmed':False}

    def _channel_ready(self, channel):
        # Startup/network recovery is not a failed delivery attempt. Leave the
        # durable row pending until its bot is ready, without blocking others.
        if self.sender != self.send:
            return True  # Injected transport owns its own readiness contract.
        if channel in {'telegram', 'max'}:
            module = __import__('telegram_bot' if channel == 'telegram' else 'max_bot')
            return bool(module.status().get('ready'))
        if channel == 'email':
            from smtp_settings import SmtpSettings
            return bool(SmtpSettings().effective().get('enabled'))
        if channel == 'yclients':
            return bool(config.YCLIENTS_ENABLED)
        return True

    def reconcile_hardware(self):
        from native_gate import reconcile_results
        reconcile_results(self)
        self._reconcile_sms_billing()
        if self.hardware is None:
            return
        status = self.hardware.status()
        modem = status.get('modem', {}).get('state')
        if modem in {'ok', 'error'} and modem != self._last_modem:
            if modem == 'error' or self._last_modem == 'error':
                self.event('modem_error' if modem == 'error' else 'modem_recovered', None, {})
            self._last_modem = modem
        completed = {r['command_id']: r for r in status.get('recent', [])}
        if not completed:
            return
        with self.store.connect() as db:
            for row in db.execute("SELECT * FROM message_effects WHERE state IN ('queued','submitting_sms')").fetchall():
                result = json.loads(row['result'] or '{}')
                command = completed.get(result.get('command_id'))
                if command:
                    result.update(status=command['status'], delivery=command['status'], code=command.get('code'))
                    db.execute('UPDATE message_effects SET state=?,result=? WHERE id=?', (command['status'], json.dumps(result), row['id']))
            for row in db.execute("SELECT id,result FROM message_outbox WHERE state IN ('queued','submitting_sms')").fetchall():
                result = json.loads(row['result'] or '{}')
                command = completed.get(result.get('command_id'))
                if command:
                    result.update(status=command['status'], delivery=command['status'], code=command.get('code'))
                    db.execute('UPDATE message_outbox SET state=?,result=?,updated=? WHERE id=?',
                               (command['status'], json.dumps(result), time.time(), row['id']))

    def _reconcile_sms_billing(self):
        """The private journal survives eviction from the modem's recent queue."""
        if self.telephony is None:
            return
        pending_messages=self.billing.sms.pending()
        if not pending_messages:return
        records=self.telephony.store.read().get('records',{})
        for pending in pending_messages:
            record=records.get(pending['id'])
            if not record or record.get('status') in {'queued','processing'}:
                continue
            self.billing.sms.finish_sms(pending['id'],record.get('status','unknown'),segments=record.get('segments'))

    def bridge_telephony(self):
        if self.telephony is None:
            return
        records = self.telephony.store.read().get('records', {})
        with self.store.connect() as db:
            # Share the same transactional claim with the callback worker. Its
            # notification_bridge marker must exist before publishing any call.
            deferred = self.claim_verification_calls(db, records.values()) if self.claim_verification_calls else set()
            initialized = db.execute('SELECT 1 FROM notification_bridge WHERE id="initialized"').fetchone()
            if not initialized:
                for record in records.values():
                    if record['id'] in deferred:
                        continue
                    if record.get('direction') == 'incoming' and (record.get('kind') != 'sms' or record.get('status') == 'received'):
                        db.execute('INSERT OR IGNORE INTO notification_bridge VALUES(?,?)', (record['id'], time.time()))
                db.execute('INSERT INTO notification_bridge VALUES("initialized",?)', (time.time(),))
                return
            for record in records.values():
                if record.get('direction') != 'incoming' or record['id'] in deferred or db.execute('SELECT 1 FROM notification_bridge WHERE id=?', (record['id'],)).fetchone():
                    continue
                if record['kind'] == 'sms' and record.get('status') != 'received':
                    continue
                if record['kind'] == 'call' and not record.get('phone'):
                    received = record.get('received_at') or record.get('timestamp')
                    try:
                        if time.time() - datetime.fromisoformat(received).timestamp() < 5:
                            continue
                    except (ValueError, TypeError):
                        pass
                self.event('sms_received' if record['kind'] == 'sms' else 'call_received', None, {
                    'event_id': record['id'], 'phone': record.get('phone') or 'Номер скрыт',
                    'time': record.get('received_at'), 'text': record.get('text')})
                db.execute('INSERT INTO notification_bridge VALUES(?,?)', (record['id'], time.time()))

    def migrate_legacy_outbox(self):
        """Move only unsent legacy notices, with crash-safe per-channel deduplication."""
        import sqlite3
        from pathlib import Path
        path = Path(self.store.path).parent / 'runtime.sqlite3'
        if not path.exists():
            return
        with sqlite3.connect(path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbox'").fetchone():
                return
            db.execute('UPDATE outbox SET state="unknown",error="interrupted_send" WHERE state="sending"')
            db.commit()
            rows = db.execute('SELECT * FROM outbox WHERE state="pending" ORDER BY created').fetchall()
            for row in rows:
                # The new insert commits first. A crash before this marker repeats
                # that insert harmlessly; sent/unknown records are never replayed.
                self.enqueue(json.loads(row['payload']), only_channel=row['channel'],created=row['created'])
                db.execute('UPDATE outbox SET state="migrated",updated=? WHERE id=? AND state="pending"',
                           (time.time(), row['id']))
                db.commit()

    def recover(self):
        self.migrate_legacy_outbox()
        records=self.telephony.store.read().get('records',{}) if self.telephony else {}
        self.billing.sms.recover(records)
        with self.store.connect() as db:
            result = json.dumps({'status': 'unknown', 'delivery': 'unknown', 'code': 'runtime_interrupted'})
            db.execute('UPDATE message_outbox SET state="unknown",result=? WHERE state IN ("sending","queued","submitting_sms")', (result,))
            db.execute('UPDATE message_effects SET state="unknown",result=? WHERE state IN ("sending","queued","submitting_sms")', (result,))
            expire_waiting(db)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.recover()
        # Establish the historical baseline synchronously, before run.py starts
        # the sole modem reader. Partial messages stay eligible for completion.
        self.bridge_telephony()
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name='gatebot-product-notifications', daemon=True)
        self.thread.start()
        self.menu_thread = threading.Thread(target=self._run_menus, name='gatebot-menu-refresh', daemon=True)
        self.menu_thread.start()

    def _run_menus(self):
        # A slow email or long forwarded SMS must not hold a 20-second menu
        # cooldown, or leave an expired gate button visible for that delivery.
        while not self.stop_event.is_set():
            for refresh in self._menu_refreshers:
                if self.stop_event.is_set():
                    break
                try:
                    refresh()
                except Exception as error:
                    import logger
                    logger.event('BOT_MENU_REFRESH_ERROR', level='ERROR', details={'error_type': type(error).__name__})
            self.stop_event.wait(1)

    def _run(self):
        while not self.stop_event.is_set():
            try:
                self.process_once()
                self._last_error = None
            except Exception as error:
                import logger
                self._last_error = type(error).__name__
                logger.event('NOTIFICATION_WORKER_ERROR', level='ERROR', details={'error_type': self._last_error})
            self.stop_event.wait(2)

    def request_stop(self):
        self.stop_event.set()

    def stop(self):
        self.request_stop()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=20)
        if self.menu_thread and self.menu_thread is not threading.current_thread():
            self.menu_thread.join(timeout=20)
        return not any(thread and thread.is_alive() for thread in (self.thread, self.menu_thread))

    def status(self):
        return {'worker_alive': bool(self.thread and self.thread.is_alive()),
                'menu_worker_alive': bool(self.menu_thread and self.menu_thread.is_alive()),
                'outbound_enabled': config.outbound_enabled('client') or config.outbound_enabled('admin'),
                'client_outbound_enabled':config.outbound_enabled('client'), 'admin_outbound_enabled':config.outbound_enabled('admin'),
                'last_error_type': self._last_error}
