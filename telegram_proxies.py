"""Telegram transport profiles. Network checks only use explicitly trusted endpoints."""
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from storage import config
from storage.sql_documents import read_document, write_document
from system_settings_catalog import normalize_proxy_url

DOCUMENT = 'telegram_proxy_profiles'
_guard = threading.Lock()
_route = None
_generation = 0
CHECK_BATCH = 3
_manual_check = threading.Lock()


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
    return normalize_proxy_url(value)


def key(url):
    return hashlib.sha256(url.encode()).hexdigest()


def probe(url):
    import httpx
    start = time.monotonic()
    try:
        with httpx.Client(proxy=url, timeout=httpx.Timeout(2.5), trust_env=False, follow_redirects=False) as transport:
            response = transport.head(config.TELEGRAM_API_BASE_URL.rstrip('/') + '/')
        if 200 <= response.status_code < 400:
            return {'state':'ok', 'ms':max(1, round(1000 * (time.monotonic() - start)))}
        if response.status_code == 407:
            return {'state':'down'}
        # A rate limit or an error from Telegram does not establish a bad proxy.
        return {'state':'unknown'}
    except (httpx.TransportError, OSError):
        return {'state':'down'}
    except Exception:
        # Some SOCKS backends raise their own exceptions for malformed replies.
        # An inconclusive measurement must never delete a saved profile.
        return {'state':'unknown'}


def latency(url):
    return probe(url).get('ms')


class Profiles:
    def __init__(self, identity):
        self.identity = identity

    def _read(self, db, *, remember=False):
        data = read_document(db, DOCUMENT)
        url = config.TELEGRAM_PROXY_URL
        default = key(url) if url else ''
        if not data:
            return {'active':default, 'urls':{default:url} if url else {}, 'default':default}
        decoded = json.loads(self.identity._fernet().decrypt(data['cipher'].encode()))
        if decoded.get('default') != default:
            if 'default' in decoded:
                # The owner edited the standalone proxy field between restarts.
                if url:
                    decoded['urls'][default] = url
                decoded['active'] = default
            decoded['default'] = default
            if remember:
                self._write(db, decoded)
        return decoded

    def _write(self, db, data):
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
            data = self._read(db, remember=True)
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

    def check_batch(self, ids):
        if not isinstance(ids, list) or not 1 <= len(ids) <= CHECK_BATCH or not all(isinstance(item, str) for item in ids):
            raise ValueError('Выберите до трёх профилей для проверки')
        # Only stored profile IDs can reach the outbound transport. Release the
        # SQLite transaction before waiting on any remote endpoint.
        urls = self.read()['urls']
        known = {item:urls[item] for item in ids if item in urls}
        results = {item:{'state':'unknown'} for item in ids}
        if known and not _manual_check.acquire(blocking=False):
            return None
        if known:
            try:
                with ThreadPoolExecutor(max_workers=CHECK_BATCH) as pool:
                    results.update(zip(known, pool.map(probe, known.values())))
            finally:
                _manual_check.release()
        return results

    def monitor(self, stop):
        following = 0
        while not stop.is_set():
            if config.TELEGRAM_PROXY_ENABLED:
                data = self.read()
                urls, active = data['urls'], data['active']
                scheduled = config.TELEGRAM_PROXY_PERIODIC and time.monotonic() >= following
                failover = config.TELEGRAM_PROXY_FAILOVER and active and len(urls)>1
                current = probe(urls[active]) if failover and not scheduled else {}
                if scheduled or current.get('state') == 'down':
                    timings = {}
                    for item, url in urls.items():
                        if stop.is_set():
                            return
                        measured = current if item == active and current else probe(url)
                        if measured['state'] != 'unknown':
                            timings[item] = measured.get('ms')
                    self.mutate('apply_results', (timings, scheduled and config.TELEGRAM_PROXY_PRUNE), source=active)
                    following = time.monotonic() + 60 * config.TELEGRAM_PROXY_INTERVAL
            stop.wait(60)


def parse_lines(raw, scheme):
    if not isinstance(raw, str) or scheme not in ('http','https','socks5'):
        raise ValueError('Проверьте тип и список адресов')
    urls = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            urls.append(normalize_proxy_url(line.strip(), scheme))
        except ValueError as error:
            raise ValueError(f'Строка {number}. {error}') from None
    if not urls:
        raise ValueError('Введите один адрес на строку')
    return urls
