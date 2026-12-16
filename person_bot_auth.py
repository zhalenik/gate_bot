"""Short-lived proofs exchanged between the browser, private bot and Mini App."""
import hashlib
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
    username = ((config.BOT_USERNAME if platform == 'telegram' else config.MAX_BOT_USERNAME) or '').lstrip('@')
    if not re.fullmatch(r'[A-Za-z0-9_]{1,100}', username):
        raise ValueError(f'Бот {DISPLAY[platform]} пока не настроен.')
    url = ('https://t.me/' if platform == 'telegram' else 'https://max.ru/') + username
    return url + ('?start=' + quote(ticket) if ticket else '')


def client_bot_urls(ticket=''):
    """Only show links backed by a fresh successful runtime probe, without doing I/O."""
    from bot_health import snapshot
    states = snapshot()
    urls = {}
    for platform in PLATFORMS:
        if states.get(platform, {}).get('state') != 'ok':
            continue
        try:
            urls[platform] = bot_url(platform, ticket)
        except ValueError:
            continue  # Valid bot token but no usable public username.
    return urls


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PersonBotAuth:
    def __init__(self, identity):
        self.identity = identity
        self.store = identity.product
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS person_browser_login(
                ticket TEXT PRIMARY KEY, browser TEXT NOT NULL, platform TEXT NOT NULL, owner_phone TEXT,
                expected_phone TEXT, user_id TEXT, approved_phone TEXT, expires REAL NOT NULL)''')
            # The previous table contained only five-minute pairing challenges.
            db.execute('DROP TABLE IF EXISTS person_bot_pair')
            db.execute('''CREATE TABLE IF NOT EXISTS person_bot_consent(
                platform TEXT NOT NULL,user_id TEXT NOT NULL,phone TEXT NOT NULL,nonce TEXT NOT NULL,
                versions TEXT NOT NULL,expires REAL NOT NULL,PRIMARY KEY(platform,user_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS person_web_handoff(
                ticket TEXT PRIMARY KEY, platform TEXT NOT NULL,user_id TEXT NOT NULL,phone TEXT NOT NULL,
                expires REAL NOT NULL,branch_id TEXT)''')
            if 'pair_ticket' not in {r['name'] for r in db.execute('PRAGMA table_info(person_web_handoff)')}:
                db.execute('ALTER TABLE person_web_handoff ADD COLUMN pair_ticket TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS person_mini_session(
                token TEXT PRIMARY KEY, proof TEXT NOT NULL UNIQUE, platform TEXT NOT NULL,
                user_id TEXT NOT NULL,expires REAL NOT NULL)''')

    def _prune(self, db):
        for table in ('person_browser_login', 'person_bot_consent', 'person_web_handoff', 'person_mini_session'):
            db.execute(f'DELETE FROM {table} WHERE expires<=?', (self.identity.clock(),))

    def registered_phone(self, platform, user_id):
        people = self.identity.people
        phone = people.bot_phone(platform, user_id)
        return phone if phone and people.is_registered(phone) else None

    def new_pair(self, platform, owner_phone, expected_phone=None, previous=None):
        ticket, browser = 'gbw_' + secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        link = bot_url(platform, ticket)
        with self.store.connect() as db:
            self._prune(db)
            if previous:
                db.execute('DELETE FROM person_browser_login WHERE browser=?', (digest(previous['browser']),))
            db.execute('INSERT INTO person_browser_login(ticket,browser,platform,owner_phone,expected_phone,expires) '
                       'VALUES(?,?,?,?,?,?)', (digest(ticket), digest(browser), platform, owner_phone,
                                                owner_phone or expected_phone, self.identity.clock() + TTL))
        return {'ticket': ticket, 'browser': browser, 'url': link, 'platform': platform}

    def start(self, platform, user_id, ticket):
        with self.store.connect() as db:
            self._prune(db)
            row = db.execute('SELECT * FROM person_browser_login WHERE ticket=? AND platform=?',
                             (digest(ticket), platform)).fetchone()
            if not row or row['user_id'] not in (None, user_id) or row['approved_phone']:
                raise ValueError(EXPIRED)
            phone = self.identity.people.bot_phone(platform, user_id)
            if phone and row['expected_phone'] and phone != row['expected_phone']:
                raise ValueError('Этот аккаунт бота подключён к другому номеру.')
            db.execute('DELETE FROM person_browser_login WHERE platform=? AND user_id=? AND ticket<>?',
                       (platform, user_id, row['ticket']))
            db.execute('UPDATE person_browser_login SET user_id=? WHERE ticket=?', (user_id, row['ticket']))
            if not phone:
                return {'request_contact': True, 'text': 'Поделитесь своим номером, чтобы GateBot мог вас опознать.'}
            if not self.identity.people.is_registered(phone):
                return self.own_contact(platform, user_id, phone)
            return self.pair_action(platform, user_id, phone)

    def pending_pair(self, db, platform, user_id):
        return db.execute('SELECT * FROM person_browser_login WHERE platform=? AND user_id=? AND expires>? '
                          'AND approved_phone IS NULL', (platform, user_id, self.identity.clock())).fetchone()

    def pair_action(self, platform, user_id, phone):
        with self.store.connect() as db:
            row = self.pending_pair(db, platform, user_id)
            if not row:
                return None
            if row['expected_phone'] and row['expected_phone'] != phone:
                raise ValueError('Номер в боте отличается от номера профиля.')
            url = self.handoff(platform, user_id, pair_ticket=row['ticket'])
            return {'text': 'Разрешите вход на устройстве, где вы открыли GateBot. Продолжайте, только если сами начали вход.',
                    'actions': [{'label': 'Подтвердить вход и открыть кабинет', 'url': url}]}

    def finish_pair(self, saved, current_phone):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_browser_login WHERE ticket=? AND browser=? AND expires>?',
                             (digest(saved['ticket']), digest(saved['browser']), self.identity.clock())).fetchone()
            if not row or row['owner_phone'] != current_phone:
                raise ValueError(EXPIRED)
            if not row['approved_phone']:
                return None
            phone = self.registered_phone(row['platform'], row['user_id'])
            if phone != row['approved_phone'] or row['expected_phone'] and row['expected_phone'] != phone:
                raise ValueError(EXPIRED)
            db.execute('DELETE FROM person_browser_login WHERE ticket=?', (row['ticket'],))
            return phone

    def own_contact(self, platform, user_id, phone):
        phone = valid_phone(phone)
        people = self.identity.people
        with self.store.connect() as db:
            pair = self.pending_pair(db, platform, user_id)
            if pair and pair['expected_phone'] and pair['expected_phone'] != phone:
                raise ValueError('Номер в боте отличается от номера профиля.')
        if people.is_registered(phone):
            people.register_contact(platform, user_id, phone, None)
            return self.pair_action(platform, user_id, phone) or {'message': 'Номер подтверждён.'}
        with self.store.connect() as db:
            self._prune(db)
            documents = legal.current(db, legal.PERSON_DOCS)
            versions = {doc['kind']: doc['version'] for doc in documents}
            nonce = secrets.token_urlsafe(16)
            db.execute('INSERT OR REPLACE INTO person_bot_consent VALUES(?,?,?,?,?,?)',
                       (platform, user_id, phone, digest(nonce), json.dumps(versions), self.identity.clock() + TTL))
        consent, terms = documents
        return {'text': 'Регистрация · 1 из 2. Прочитайте согласие и политику обработки персональных данных.',
                'actions': [{'label': doc['title'], 'url': config.BASE_URL.rstrip('/') + doc['url']}
                            for doc in (consent, consent['policy'], terms)]
                           + [{'label': 'Даю согласие на обработку данных', 'callback': 'person:agree:' + nonce}]}

    def agree(self, platform, user_id, nonce):
        with self.store.connect() as db:
            row = db.execute('SELECT versions FROM person_bot_consent WHERE platform=? AND user_id=? AND nonce=? AND expires>?',
                             (platform, user_id, digest(nonce), self.identity.clock())).fetchone()
            if not row:
                raise ValueError('Запрос устарел. Поделитесь своим номером ещё раз.')
            legal.choices(db, 'person_registration', json.loads(row['versions']))
            new_nonce = secrets.token_urlsafe(16)
            db.execute('UPDATE person_bot_consent SET nonce=? WHERE platform=? AND user_id=?',
                       (digest('terms:'+new_nonce), platform, user_id))
            terms = legal.current(db, ('terms',))[0]
            return {'text': 'Регистрация · 2 из 2. Примите условия Пользовательского соглашения.',
                    'actions': [{'label': terms['title'], 'url': config.BASE_URL.rstrip('/') + terms['url']},
                                {'label': 'Принимаю условия', 'callback':'person:terms:'+new_nonce}]}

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
            pair = self.pending_pair(db, platform, user_id)
            if pair and pair['expected_phone'] and pair['expected_phone'] != row['phone']:
                raise ValueError('Номер в боте отличается от номера профиля.')
            self.identity.people.register_contact(platform, user_id, row['phone'], json.loads(row['versions']),
                                                  discover=not (pair and pair['expected_phone']))
            db.execute('DELETE FROM person_bot_consent WHERE platform=? AND user_id=?', (platform, user_id))
            return self.pair_action(platform, user_id, row['phone']) or {'message': 'Личный кабинет создан.'}

    def handoff(self, platform, user_id, branch_id=None, *, pair_ticket=None):
        with self.store.connect() as db:
            self._prune(db)
            phone = self.registered_phone(platform, user_id)
            if not phone:
                raise ValueError('Сначала подтвердите номер телефона в боте.')
            if branch_id is not None and (not isinstance(branch_id,str) or not branch_id.isdigit() or
                    not any(str(card['branch_id']) == branch_id for card in self.identity.people.cards(phone).values())):
                raise PermissionError('Филиал недоступен.')
            if pair_ticket:
                db.execute('DELETE FROM person_web_handoff WHERE pair_ticket=?', (pair_ticket,))
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO person_web_handoff(ticket,platform,user_id,phone,expires,branch_id,pair_ticket) VALUES(?,?,?,?,?,?,?)',
                       (digest(token), platform, user_id, phone, self.identity.clock() + TTL, branch_id, pair_ticket))
        return config.BASE_URL.rstrip('/') + '/person/bot/enter#' + token

    def read_handoff(self, token, *, consume=False, current_phone=None, browser=None, approve_only=False):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM person_web_handoff WHERE ticket=? AND expires>?',
                             (digest(token), self.identity.clock())).fetchone()
            if not row or self.registered_phone(row['platform'], row['user_id']) != row['phone']:
                raise ValueError(EXPIRED)
            if current_phone and row['phone'] != current_phone:
                raise ValueError('Вы уже вошли под другим номером. Для смены профиля сначала выйдите из кабинета.')
            origin_browser = False
            if row['pair_ticket']:
                pair = db.execute('SELECT * FROM person_browser_login WHERE ticket=? AND expires>?',
                                  (row['pair_ticket'], self.identity.clock())).fetchone()
                if (not pair or pair['approved_phone'] or pair['user_id'] != row['user_id'] or pair['platform'] != row['platform']
                        or pair['expected_phone'] and pair['expected_phone'] != row['phone']):
                    raise ValueError(EXPIRED)
                if consume:
                    db.execute('UPDATE person_browser_login SET approved_phone=? WHERE ticket=?',
                               (row['phone'], row['pair_ticket']))
                origin_browser = bool(browser and digest(browser) == pair['browser'])
            if consume:
                db.execute('DELETE FROM person_web_handoff WHERE ticket=?', (row['ticket'],))
            continuation = None
            if consume and approve_only and row['pair_ticket'] and not origin_browser and not current_phone:
                # The desktop has been approved. A new browser on the scanning phone
                # can explicitly choose this account without another SMS or bot link.
                continuation = self.handoff(row['platform'], row['user_id']).split('#', 1)[1]
            return row['phone'], row['branch_id'], bool(row['pair_ticket']), origin_browser, continuation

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
                return self.agree(platform, user_id, value.removeprefix('person:agree:'))
            if value.startswith('person:terms:'):
                return self.confirm_contact(platform, user_id, digest(value.removeprefix('person:')))
            if value == 'person:register':
                phone = self.identity.people.bot_phone(platform, user_id)
                if phone:
                    return self.own_contact(platform, user_id, phone)
            raise ValueError('Обновите меню бота.')
        except ValueError as error:
            return {'message': str(error)}
