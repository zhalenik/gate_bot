"""Telegram transport profiles. Network checks only use explicitly trusted endpoints."""
import hashlib
import threading
import time
from urllib.parse import urlsplit

from storage import config
from storage.sql_documents import read_document, write_document
from system_settings_catalog import BY_KEY, encode

DOCUMENT = 'telegram_proxy_profiles'
_guard = threading.Lock()
_route = None
_generation = 0


def effective_proxy(settings=config):
    if not getattr(settings, 'TELEGRAM_PROXY_ENABLED', True):
        return ''
    with _guard:
        return _route if _route is not None else settings.TELEGRAM_PROXY_URL


def apply_route(url):
    global _route, _generation
    with _guard:
        if _route != url:
            _route = url
            _generation += 1


class TransportStop:
    def __init__(self, stop):
        self.stop = stop
        self.version = _generation

    def is_set(self):
        return self.stop.is_set() or _generation != self.version


def checked_url(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError('Укажите адрес прокси')
    return encode(BY_KEY['TELEGRAM_PROXY_URL'], value)


def key(url):
    return hashlib.sha256(url.encode()).hexdigest()


def latency(url):
    import httpx
    start = time.monotonic()
    try:
        with httpx.Client(proxy=url, timeout=5, trust_env=False, follow_redirects=False) as transport:
            response = transport.head(config.TELEGRAM_API_BASE_URL.rstrip('/') + '/')
        return max(1, round(1000*(time.monotonic()-start))) if 200 <= response.status_code < 400 else None
    except (httpx.HTTPError, ValueError, OSError):
        return None


class Profiles:
    def __init__(self, identity):
        self.identity = identity

    def _read(self, db):
        data = read_document(db, DOCUMENT)
        if not data:
            url = config.TELEGRAM_PROXY_URL
            return {'active':key(url) if url else '', 'urls':{key(url):url} if url else {}}
        import json
        return json.loads(self.identity._fernet().decrypt(data['cipher'].encode()))

    def _write(self, db, data):
        import json
        cipher = self.identity._fernet().encrypt(json.dumps(data).encode()).decode()
        write_document(db, DOCUMENT, {'cipher':cipher})

    def read(self):
        with self.identity.product.connect() as db:
            return self._read(db)

    def mutate(self, action, values=None, *, source=None):
        with self.identity.product.connect() as db:
            data = self._read(db)
            urls = data['urls']
            if action == 'add':
                for url in values:
                    url = checked_url(url)
                    urls.setdefault(key(url), url)
            elif action == 'select' and values in urls:
                data['active'] = values
            elif action == 'remove':
                for item in values:
                    urls.pop(item, None)
            elif action == 'clear':
                urls.clear()
            elif action == 'apply_results':
                if data['active'] != source:
                    return
                timings, prune = values
                working = [(ms, item) for item, ms in timings.items() if ms is not None and item in urls]
                if working:
                    data['active'] = min(working)[1]
                if prune and working:
                    for item, ms in timings.items():
                        if ms is None:
                            urls.pop(item, None)
            else:
                raise ValueError('Профиль прокси недоступен')
            if data['active'] not in urls:
                data['active'] = next(iter(urls), '')
            self._write(db, data)
        self.activate()

    def activate(self):
        with self.identity.product.connect() as db:
            data = self._read(db)
            apply_route(data['urls'].get(data['active'], ''))

    def public(self):
        data = self.read()
        rows = []
        for item, url in data['urls'].items():
            parts = urlsplit(url)
            rows.append({'id':item, 'address':parts.scheme+'://'+parts.netloc.rsplit('@',1)[-1],
                         'active':item == data['active']})
        return rows

    def check(self, item):
        url = self.read()['urls'].get(item)
        if not url:
            raise ValueError('Профиль прокси недоступен')
        return latency(url)

    def monitor(self, stop):
        following = 0
        while not stop.is_set():
            if config.TELEGRAM_PROXY_ENABLED:
                data = self.read()
                urls, active = data['urls'], data['active']
                scheduled = config.TELEGRAM_PROXY_PERIODIC and time.monotonic() >= following
                failover = config.TELEGRAM_PROXY_FAILOVER and active and len(urls)>1
                if scheduled or (failover and latency(urls[active]) is None):
                    timings = {}
                    for item, url in urls.items():
                        if stop.is_set():
                            return
                        timings[item] = latency(url)
                    self.mutate('apply_results', (timings, scheduled and config.TELEGRAM_PROXY_PRUNE), source=active)
                    following = time.monotonic() + 60 * config.TELEGRAM_PROXY_INTERVAL
            stop.wait(60)


def parse_lines(raw, scheme):
    if not isinstance(raw, str) or scheme not in ('http','https','socks5'):
        raise ValueError('Проверьте тип и список адресов')
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise ValueError('Введите один адрес на строку')
    return [checked_url(line if '://' in line else scheme+'://'+line) for line in lines]
