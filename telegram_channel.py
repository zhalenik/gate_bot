"""Read a public Telegram channel with an operator-authorized MTProto session."""
import asyncio
import ipaddress
import json
import logging
import re
import threading
import time
from urllib.parse import unquote, urlsplit

from storage.sql_documents import read_document, write_document
from telegram_proxies import Profiles, key, latency
from storage import config

DOCUMENT = 'telegram_channel_reader'
DEFAULT_CHANNEL = 'freeproxysock5'
POLL_SECONDS = 12 * 3600
BATCH = 40
_operation = threading.Lock()
_poll = threading.Lock()


def channel_name(value):
    match = re.fullmatch(r'(?:(?:https://)?t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9])/?', str(value).strip())
    if not match:
        raise ValueError('Укажите публичное имя канала Telegram')
    return match[1].lower()


def endpoint(line):
    match = re.fullmatch(r'(?:socks5://)?(\[[0-9a-fA-F:]+\]|[0-9.]+):([0-9]{1,5})', line.strip())
    if not match or not 1 <= int(match[2]) <= 65535:
        return None
    try:
        ip = ipaddress.ip_address(match[1].strip('[]'))
    except ValueError:
        return None
    if not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None):
        return None
    return f'[{ip}]:{int(match[2])}' if ip.version == 6 else f'{ip}:{int(match[2])}'


def make_client(data):
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    route = None
    if data['use_proxy']:
        configured = data.get('proxy_route', '')
        proxy = urlsplit(configured)
        if proxy.scheme not in ('http', 'socks5') or not proxy.hostname or not proxy.port:
            raise ValueError('Для чтения канала выберите HTTP или SOCKS5 прокси Telegram либо прямое подключение.')
        route = {'proxy_type':proxy.scheme, 'addr':proxy.hostname, 'port':proxy.port,
                 'username':unquote(proxy.username or '') or None, 'password':unquote(proxy.password or '') or None,
                 'rdns':True}
    transport_log = logging.getLogger('gatebot.mtproto')
    transport_log.propagate = False
    if not transport_log.handlers:
        transport_log.addHandler(logging.NullHandler())
    return TelegramClient(StringSession(data.get('token') or ''), data['api_id'], data['api_hash'],
                          proxy=route, timeout=6, request_retries=0, connection_retries=0,
                          auto_reconnect=False, receive_updates=False, flood_sleep_threshold=0,
                          base_logger=transport_log, device_model='GateBot')


async def remote(data, action, credential=None):
    from telethon import errors, types
    client = make_client(data)
    try:
        await client.connect()
        if action == 'begin':
            sent = await client.send_code_request(data['phone'])
            return {'token':client.session.save(), 'challenge':sent.phone_code_hash, 'step':'code'}
        if action in ('code', 'password'):
            try:
                if action == 'code':
                    await client.sign_in(data['phone'], credential, phone_code_hash=data['challenge'])
                else:
                    await client.sign_in(password=credential)
            except errors.SessionPasswordNeededError:
                return {'token':client.session.save(), 'step':'password'}
            return {'step':'connected', 'token':client.session.save(), 'challenge':'', 'expires':0, 'next':0, 'retry':0}
        if action == 'logout':
            if await client.is_user_authorized() and not await client.log_out():
                raise ValueError('Telegram не подтвердил завершение сеанса. Повторите попытку.')
            return {}
        try:
            entity = await client.get_entity(data['channel'])
        except ValueError:
            raise ValueError('Публичный канал не найден.') from None
        if not isinstance(entity, types.Channel) or not entity.broadcast or not entity.username:
            raise ValueError('Источник должен быть публичным каналом Telegram.')
        previous = data['cursor']
        if data.get('channel_id') and data['channel_id'] != entity.id:
            raise ValueError('Владелец имени канала изменился. Укажите и сохраните источник заново.')
        messages = [(item.id, item.raw_text or '') async for item in client.iter_messages(entity,
            limit=BATCH if previous is not None else 1, min_id=previous or 0, reverse=previous is not None)]
        return {'messages':messages, 'channel_id':entity.id}
    finally:
        await asyncio.wait_for(client.disconnect(),3)


def call(data, action, credential=None):
    from telethon import errors
    try:
        return asyncio.run(asyncio.wait_for(remote(data, action, credential), 20))
    except errors.FloodWaitError as error:
        raise WaitForTelegram(max(60,int(error.seconds))) from None
    except errors.UnauthorizedError:
        raise SessionExpired('Сеанс Telegram завершён. Выполните вход заново.') from None
    except (errors.PhoneCodeInvalidError, errors.PasswordHashInvalidError, errors.PhoneCodeExpiredError):
        raise ValueError('Код или пароль не принят. Проверьте ввод или запросите новый код.') from None
    except (errors.RPCError, ConnectionError, OSError, TimeoutError):
        raise ValueError('Telegram не подтвердил запрос. Проверьте сеть и параметры подключения.') from None


class WaitForTelegram(ValueError):
    def __init__(self, seconds):
        super().__init__('Telegram ограничил частоту запросов. Повторите позже.')
        self.seconds = seconds


class SessionExpired(ValueError):
    pass


class ChannelReader:
    def __init__(self, identity):
        self.identity = identity
        self.profiles = Profiles(identity)

    def invoke(self, data, action, credential=None):
        if data['use_proxy']:
            profiles = self.profiles.read()
            route = profiles['urls'].get(profiles['active'],'') if config.TELEGRAM_PROXY_ENABLED else ''
            data = {**data,'proxy_route':route}
        return call(data, action, credential)

    def read(self):
        with self.identity.product.connect() as db:
            document = read_document(db, DOCUMENT)
        if document:
            return json.loads(self.identity._fernet().decrypt(document['cipher'].encode()))
        return {'enabled':False,'channel':DEFAULT_CHANNEL,'channel_id':None,'trusted':[],'use_proxy':False,
                'api_id':0,'api_hash':'','phone':'','step':'disconnected','token':'','challenge':'',
                'cursor':None,'expires':0,'next':0,'retry':0,'attempts':0,'last':'','checked':0,'revision':0}

    def _save(self, data):
        cipher = self.identity._fernet().encrypt(json.dumps(data).encode()).decode()
        with self.identity.product.connect() as db:
            write_document(db, DOCUMENT, {'cipher':cipher})

    def public(self):
        data = self.read()
        view = {key:data[key] for key in ('enabled','channel','trusted','use_proxy','step','last','checked','revision')}
        if view['step'] in ('code','password') and data['expires'] <= time.time():
            view['step'] = 'expired'
        return {**view, 'configured':bool(data['api_id'] and data['api_hash'] and data['phone']),
                'phone_hint':data['phone'][-4:], 'retry_after':max(0,int(data['retry'] - time.time()))}

    def change(self, action, payload):
        with _operation:
            data = self.read()
            if action == 'save':
                if payload.get('revision') != data['revision']:
                    raise ValueError('Настройки изменились. Обновите страницу.')
                name = channel_name(payload.get('channel', ''))
                allowed = payload.get('trusted', '')
                if not isinstance(allowed, str) or len(allowed) > 65536:
                    raise ValueError('Проверьте список доверенных адресов')
                trusted = {endpoint(line) for line in allowed.splitlines() if line.strip()}
                if None in trusted:
                    raise ValueError('Укажите точные публичные IP и порты SOCKS5, по одному адресу на строку.')
                if any(type(payload.get(field)) is not bool for field in ('enabled','use_proxy')):
                    raise ValueError('Проверьте настройки подключения')
                from identity_service import valid_phone
                credentials = {}
                if payload.get('api_id'):
                    value = str(payload['api_id'])
                    if not re.fullmatch(r'[1-9][0-9]{0,9}',value) or int(value)>2147483647:
                        raise ValueError('Некорректный API ID')
                    credentials['api_id'] = int(value)
                if payload.get('phone'):
                    credentials['phone'] = valid_phone(payload['phone'])
                if payload.get('api_hash'):
                    if not isinstance(payload['api_hash'], str) or not re.fullmatch(r'[a-fA-F0-9]{32}',payload['api_hash']):
                        raise ValueError('Некорректный API hash')
                    credentials['api_hash'] = payload['api_hash']
                if data['step'] == 'connected' and any(value != data[k] for k,value in credentials.items()):
                    raise ValueError('Завершите текущий сеанс перед сменой учётной записи.')
                if credentials and data['step'] != 'connected':
                    data.update(token='', step='disconnected', challenge='')
                if name != data['channel'] or sorted(trusted) != data['trusted']:
                    data.update(cursor=None, channel_id=None)
                data.update(credentials)
                data.update(channel=name,trusted=sorted(trusted),enabled=payload['enabled'],use_proxy=payload['use_proxy'],
                            next=0,revision=data['revision']+1)
            elif action == 'sync':
                if data['step'] != 'connected' or not data['enabled']:
                    raise ValueError('Выполните вход и включите чтение канала.')
                data['next'] = 0
            elif action == 'logout':
                if data['step'] == 'connected':
                    self.invoke(data, 'logout')
                data.update(token='',challenge='',step='disconnected',expires=0,enabled=False,cursor=None,
                            channel_id=None,revision=data['revision']+1)
            elif action in ('begin','code','password'):
                if not (data['phone'] and data['api_id'] and data['api_hash']):
                    raise ValueError('Сохраните API ID, API hash и номер телефона.')
                now = time.time()
                if action == 'begin':
                    if data['step'] == 'connected' or data['retry']>now:
                        raise ValueError('Вход недоступен. Проверьте состояние и время повтора.')
                    data.update(token='', challenge='', attempts=0,retry=now+60,expires=now+600,step='disconnected')
                elif action != data['step'] or data['expires']<=now or data['attempts']>=5:
                    raise ValueError('Запросите новый код авторизации.')
                credential = payload.get('credential')
                if action != 'begin':
                    if not isinstance(credential,str) or not 1<=len(credential)<=1024:
                        raise ValueError('Введите код или пароль Telegram')
                    data['attempts'] += 1
                data['revision'] += 1
                self._save(data)
                try:
                    data.update(self.invoke(data,action,credential))
                except WaitForTelegram as error:
                    data['retry'] = now + error.seconds
                    data['expires'] = 0
                    self._save(data)
                    raise
            else:
                raise ValueError('Неизвестное действие')
            self._save(data)
        return self.public()

    def sync(self, stop):
        if not _poll.acquire(blocking=False):
            return
        try:
            self._sync(stop)
        finally:
            _poll.release()

    def _sync(self, stop):
        with _operation:
            data = self.read()
            if stop.is_set() or not data['enabled'] or data['step'] != 'connected' or max(data['next'],data['retry']) > time.time():
                return
            revision = data['revision']
            try:
                batch = self.invoke(data,'read')
            except ValueError as error:
                if isinstance(error,SessionExpired):
                    data.update(step='disconnected',token='',challenge='')
                if isinstance(error,WaitForTelegram):
                    data['retry'] = time.time() + error.seconds
                data.update(last=str(error), next=time.time()+getattr(error,'seconds',600),checked=time.time())
                self._save(data)
                return
        # A channel can only shortlist addresses the owner explicitly approved.
        # No probe, DNS resolution or outbound connection uses an arbitrary line.
        trusted = set(data['trusted'])
        known = set(self.profiles.read()['urls'])
        seen = set()
        imported = 0
        for _, body in batch['messages']:
            for line in body.splitlines():
                address = endpoint(line)
                if address not in trusted or address in seen:
                    continue
                seen.add(address)
                url = 'socks5://' + address
                if key(url) in known:
                    continue
                with _operation:
                    current = self.read()
                    if stop.is_set() or revision != current['revision']:
                        return
                    if latency(url) is not None:
                        self.profiles.mutate('add',[url])
                        imported += 1
        with _operation:
            current = self.read()
            if stop.is_set() or revision != current['revision']:
                return
            current.update(cursor=max((mid for mid,_ in batch['messages']),default=data['cursor'] or 0),
                           channel_id=batch['channel_id'], checked=time.time(),
                           next=time.time()+(0 if len(batch['messages'])==BATCH else POLL_SECONDS),
                           last=f'Публикаций прочитано: {len(batch["messages"])} · добавлено прокси: {imported}')
            self._save(current)

    def monitor(self, stop):
        # A new process checks for later messages even if the previous one
        # stopped less than twelve hours ago. The message cursor is durable.
        with _operation:
            data = self.read()
            if data['enabled'] and data['step']=='connected':
                data['next'] = max(0,data['retry'])
                self._save(data)
        while not stop.is_set():
            try:
                self.sync(stop)
            except Exception as error:
                import logger
                logger.event('TELEGRAM_CHANNEL_ERROR',level='WARNING',details={'error_type':type(error).__name__})
            stop.wait(30)
