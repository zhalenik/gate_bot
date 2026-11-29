"""Short-lived proofs exchanged between the browser, private bot and Mini App."""
import hashlib
import hmac
import json
import re
import secrets
from urllib.parse import quote

import legal_documents as legal
from identity_service import valid_phone
from storage import config


PLATFORMS = ('telegram', 'max')
DISPLAY = {'telegram': 'Telegram', 'max': 'MAX'}
EXPIRED = 'Подтверждение истекло. Начните вход заново.'
TTL = 300


def bot_url(platform, ticket=''):
    if platform not in PLATFORMS:
        raise ValueError('Неизвестный бот')
    username = (config.BOT_USERNAME if platform == 'telegram' else config.MAX_BOT_USERNAME).lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_]{1,100}', username):
        raise ValueError(f'Бот {DISPLAY[platform]} пока не настроен.')
    url = ('https://t.me/' if platform == 'telegram' else 'https://max.ru/') + username
    return url + ('?start=' + quote(ticket) if ticket else '')


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PersonBotAuth:
    def __init__(self, identity):
        self.identity = identity
        self.store = identity.product
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS person_bot_pair(
                ticket TEXT PRIMARY KEY, browser TEXT NOT NULL, platform TEXT NOT NULL, owner_phone TEXT,
                user_id TEXT, code_hash TEXT, attempts INTEGER NOT NULL DEFAULT 0, expires REAL NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS person_bot_consent(
                platform TEXT NOT NULL,user_id TEXT NOT NULL,phone TEXT NOT NULL,nonce TEXT NOT NULL,
                versions TEXT NOT NULL,expires REAL NOT NULL,PRIMARY KEY(platform,user_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS person_web_handoff(
                ticket TEXT PRIMARY KEY, platform TEXT NOT NULL,user_id TEXT NOT NULL,phone TEXT NOT NULL,
                expires REAL NOT NULL,branch_id TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS person_mini_session(
                token TEXT PRIMARY KEY, proof TEXT NOT NULL UNIQUE, platform TEXT NOT NULL,
                user_id TEXT NOT NULL,expires REAL NOT NULL)''')

    def _prune(self, db):
        for table in ('person_bot_pair', 'person_bot_consent', 'person_web_handoff', 'person_mini_session'):
            db.execute(f'DELETE FROM {table} WHERE expires<=?', (self.identity.clock(),))

    def registered_phone(self, platform, user_id):
        people = self.identity.people
        phone = people.bot_phone(platform, user_id)
        return phone if phone and people.is_registered(phone) else None

    def new_pair(self, platform, owner_phone):
        ticket, browser = 'gbw_' + secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        link = bot_url(platform, ticket)
        with self.store.connect() as db:
            self._prune(db)
            db.execute('INSERT INTO person_bot_pair(ticket,browser,platform,owner_phone,expires) VALUES(?,?,?,?,?)',
                       (digest(ticket), digest(browser), platform, owner_phone, self.identity.clock() + TTL))
        return {'ticket': ticket, 'browser': browser, 'url': link, 'platform': platform}

    def start(self, platform, user_id, ticket):
        with self.store.connect() as db:
            self._prune(db)
            row = db.execute('SELECT * FROM person_bot_pair WHERE ticket=? AND platform=?',
                             (digest(ticket), platform)).fetchone()
            if not row or row['user_id'] not in (None, user_id) or row['attempts'] >= 5:
                raise ValueError(EXPIRED)
            db.execute('DELETE FROM person_bot_pair WHERE platform=? AND user_id=? AND ticket<>?',
                       (platform, user_id, row['ticket']))
            db.execute('UPDATE person_bot_pair SET user_id=? WHERE ticket=?', (user_id, row['ticket']))
            code = self.pairing_code(platform, user_id)
        return code or 'Поделитесь своим номером кнопкой в боте, чтобы продолжить вход в браузере.'

    def pairing_code(self, platform, user_id):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_bot_pair WHERE platform=? AND user_id=? AND expires>? AND attempts<5',
                             (platform, user_id, self.identity.clock())).fetchone()
            if not row or not (row['owner_phone'] or self.registered_phone(platform, user_id)):
                return ''
            code = f'{secrets.randbelow(1000000):06d}'
            db.execute('UPDATE person_bot_pair SET code_hash=? WHERE ticket=?',
                       (self.identity._code_hash(row['ticket'], code), row['ticket']))
            purpose = 'подключения бота к профилю' if row['owner_phone'] else 'входа'
            return f'Код для {purpose}: {code}. Введите его на открытой вами странице GateBot.'

    def finish_pair(self, saved, code, current_phone):
        ticket = digest(saved['ticket'])
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_bot_pair WHERE ticket=? AND browser=? AND expires>? AND attempts<5',
                             (ticket, digest(saved['browser']), self.identity.clock())).fetchone()
            if not row or row['owner_phone'] != current_phone:
                raise ValueError(EXPIRED)
            if row['code_hash'] and re.fullmatch('[0-9]{6}', code or '') and hmac.compare_digest(
                    row['code_hash'], self.identity._code_hash(ticket, code)):
                if current_phone:
                    if not self.identity.people.is_registered(current_phone):
                        raise ValueError(EXPIRED)
                    self.identity.people.bind_contact(row['platform'], row['user_id'], current_phone)
                phone = self.registered_phone(row['platform'], row['user_id'])
                if not phone or current_phone and current_phone != phone:
                    raise ValueError(EXPIRED)
                db.execute('DELETE FROM person_bot_pair WHERE ticket=?', (ticket,))
                return phone
            db.execute('UPDATE person_bot_pair SET attempts=attempts+1 WHERE ticket=?', (ticket,))
        raise ValueError('Неверный код. Проверьте сообщение в боте.')

    def own_contact(self, platform, user_id, phone):
        phone = valid_phone(phone)
        people = self.identity.people
        if people.is_registered(phone):
            people.register_contact(platform, user_id, phone, None)
            return {'message': self.pairing_code(platform, user_id) or 'Номер подтверждён.'}
        with self.store.connect() as db:
            self._prune(db)
            documents = legal.current(db, legal.PERSON_DOCS)
            versions = {doc['kind']: doc['version'] for doc in documents}
            nonce = secrets.token_urlsafe(16)
            db.execute('INSERT OR REPLACE INTO person_bot_consent VALUES(?,?,?,?,?,?)',
                       (platform, user_id, phone, digest(nonce), json.dumps(versions), self.identity.clock() + TTL))
        return {'text': 'Чтобы создать личный кабинет GateBot, ознакомьтесь с согласием на обработку персональных данных.',
                'actions': [{'label': doc['title'], 'url': config.BASE_URL.rstrip('/') + doc['url']} for doc in documents]
                           + [{'label': 'Даю согласие', 'callback': 'person:agree:' + nonce}]}

    def agree(self, platform, user_id, nonce):
        return self.confirm_contact(platform, user_id, digest(nonce))

    def pending_contact(self, platform, user_id):
        with self.store.connect() as db:
            row = db.execute('SELECT nonce,versions FROM person_bot_consent WHERE platform=? AND user_id=? AND expires>?',
                             (platform, user_id, self.identity.clock())).fetchone()
            if row:
                return {'id': row['nonce'], 'versions': json.loads(row['versions'])}
            return None

    def confirm_contact(self, platform, user_id, proof):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_bot_consent WHERE platform=? AND user_id=? AND nonce=? AND expires>?',
                             (platform, user_id, proof, self.identity.clock())).fetchone()
            if not row:
                raise ValueError('Запрос устарел. Поделитесь своим номером ещё раз.')
            self.identity.people.register_contact(platform, user_id, row['phone'], json.loads(row['versions']))
            db.execute('DELETE FROM person_bot_consent WHERE platform=? AND user_id=?', (platform, user_id))
            return self.pairing_code(platform, user_id) or 'Личный кабинет создан.'

    def handoff(self, platform, user_id, branch_id=None):
        with self.store.connect() as db:
            self._prune(db)
            phone = self.registered_phone(platform, user_id)
            if not phone:
                raise ValueError('Сначала подтвердите номер телефона в боте.')
            if branch_id is not None and (not isinstance(branch_id,str) or not branch_id.isdigit() or
                    not any(str(card['branch_id']) == branch_id for card in self.identity.people.cards(phone).values())):
                raise PermissionError('Филиал недоступен.')
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO person_web_handoff VALUES(?,?,?,?,?,?)',
                       (digest(token), platform, user_id, phone, self.identity.clock() + TTL, branch_id))
        return config.BASE_URL.rstrip('/') + '/person/bot/enter#' + token

    def read_handoff(self, token, *, consume=False, current_phone=None):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_web_handoff WHERE ticket=? AND expires>?',
                             (digest(token), self.identity.clock())).fetchone()
            if not row or self.registered_phone(row['platform'], row['user_id']) != row['phone']:
                raise ValueError(EXPIRED)
            if current_phone and row['phone'] != current_phone:
                raise ValueError('Вы уже вошли под другим номером. Для смены профиля сначала выйдите из кабинета.')
            if consume:
                db.execute('DELETE FROM person_web_handoff WHERE ticket=?', (row['ticket'],))
            return row['phone'], row['branch_id']

    def launch(self, platform, user_id, signature):
        with self.store.connect() as db:
            self._prune(db)
            proof = digest(platform + ':' + signature)
            if db.execute('SELECT 1 FROM person_mini_session WHERE proof=?', (proof,)).fetchone():
                raise ValueError('Этот запуск уже использован. Откройте приложение из бота ещё раз.')
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO person_mini_session VALUES(?,?,?,?,?)',
                       (digest(token), proof, platform, user_id, self.identity.clock() + 1800))
        return token

    def mini_user(self, token, platform):
        with self.store.connect() as db:
            row = db.execute('SELECT user_id FROM person_mini_session WHERE token=? AND platform=? AND expires>?',
                             (digest(token), platform, self.identity.clock())).fetchone()
            if not row:
                raise PermissionError('Откройте мини-приложение из своего бота ещё раз.')
            return row['user_id']

    def callback(self, platform, user_id, value):
        try:
            if value == 'person:web':
                return {'text': 'Открыть личный кабинет GateBot в браузере. Ссылка действует пять минут.',
                        'actions': [{'label': 'Открыть кабинет', 'url': self.handoff(platform, user_id)}]}
            if value.startswith('person:agree:'):
                return {'message': self.agree(platform, user_id, value.removeprefix('person:agree:'))}
            if value == 'person:register':
                phone = self.identity.people.bot_phone(platform, user_id)
                if phone:
                    return self.own_contact(platform, user_id, phone)
            raise ValueError('Обновите меню бота.')
        except ValueError as error:
            return {'message': str(error)}
