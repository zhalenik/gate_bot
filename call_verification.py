"""Two-minute inbound call challenges. Only run.py starts the callback worker."""
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import math
import re
import secrets
import socket
import threading
from urllib.parse import urlsplit
import uuid

import urllib3

from api_events import record_call
from identity_service import valid_phone
from telephony_store import instant


WINDOW = 120
# A RING just before the deadline can acquire a caller ID in a later serial read.
# Retain the challenge briefly without extending the eligible first-ring time.
CALLER_ID_GRACE = 20
RETRIES = (3, 15, 60)


class CallError(ValueError):
    def __init__(self, code, status=400, wait=None):
        super().__init__(code)
        self.code, self.status, self.wait = code, status, wait


def destination(url):
    """Allow only public HTTPS DNS names. Pin a checked address on each attempt."""
    if (not isinstance(url, str) or not re.fullmatch(r'https://[!-~]{1,2040}', url)
            or '\\' in url or '#' in url):
        raise CallError('invalid_webhook')
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if (parts.username is not None or parts.netloc.lower() not in (host, host+':443')
                or host.split('.')[-2:] in (['yclients', 'ru'], ['yclients', 'com'])
                or len(host) > 253 or not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host)
                or parts.path.startswith('//')):
            raise CallError('invalid_webhook')
    except ValueError:
        raise CallError('invalid_webhook') from None
    try:
        addresses = [ipaddress.ip_address(info[4][0]) for info in
                     socket.getaddrinfo(host + '.', 443, type=socket.SOCK_STREAM)]
    except OSError:
        raise CallError('webhook_unavailable', 503) from None
    if not addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved
                            or getattr(ip, 'ipv4_mapped', None) for ip in addresses):
        raise CallError('invalid_webhook')
    path = (parts.path or '/') + ('?' + parts.query if parts.query else '')
    return host, str(min(addresses, key=lambda ip: ip.version)), path


def send_webhook(url, secret, event):
    host, address, path = destination(url)
    body = json.dumps(event, separators=(',', ':'), sort_keys=True).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {'Host': host, 'Content-Type': 'application/json', 'X-GateBot-Signature': 'sha256=' + digest,
               'Idempotency-Key': event['request_id']}
    with urllib3.HTTPSConnectionPool(address, port=443, server_hostname=host, assert_hostname=host,
                                     cert_reqs='CERT_REQUIRED', timeout=urllib3.Timeout(connect=3, read=4)) as pool:
        response = pool.request('POST', path, body=body, headers=headers, redirect=False,
                                retries=False, preload_content=False)
        try:
            return 200 <= response.status < 300
        finally:
            response.close()


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class CallVerification:
    def __init__(self, notifications):
        self.notices = notifications
        self.store = notifications.store
        self.clock = notifications.identity.clock
        self._last_scan = None
        self._active = threading.Event()
        self._active.set()  # Resume persisted requests once at startup.
        from service_api import prepare
        with self.store.connect() as db:
            prepare(db)
            db.execute("""CREATE TABLE IF NOT EXISTS service_call_checks (
                id TEXT PRIMARY KEY, token_id INTEGER NOT NULL REFERENCES service_api_tokens(id) ON DELETE CASCADE,
                caller_hash TEXT NOT NULL, modem TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
                payload TEXT NOT NULL, received REAL, attempts INTEGER NOT NULL DEFAULT 0, send_after REAL)""")
            db.execute('CREATE INDEX IF NOT EXISTS call_check_due ON service_call_checks(send_after)')
        notifications.claim_verification_calls = self.claim_calls

    def create(self, token_id, body):
        if not isinstance(body, dict) or set(body) - {'phone','webhook_url','webhook_secret','reference'}:
            raise CallError('invalid_request')
        try:
            phone = valid_phone(body.get('phone'))
        except ValueError:
            raise CallError('invalid_phone') from None
        secret = body.get('webhook_secret', secrets.token_urlsafe(32))
        reference = body.get('reference', '')
        if not isinstance(secret, str) or not re.fullmatch(r'[!-~]{16,256}', secret):
            raise CallError('invalid_webhook_secret')
        if not isinstance(reference, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{0,128}', reference):
            raise CallError('invalid_reference')
        url = body.get('webhook_url')
        destination(url)
        hardware = self.notices.hardware
        modems = hardware.verification_modems(self.clock()) if hardware else {}
        if not modems:
            raise CallError('modem_unavailable', 503)
        digest = self.notices.identity._hash('call:' + phone)
        key = uuid.uuid4().hex
        with self.store.connect() as db:
            now = self.clock()
            if not db.execute('SELECT 1 FROM service_api_tokens WHERE id=?', (token_id,)).fetchone():
                raise CallError('invalid_token', 401)
            waiting = db.execute('SELECT modem,caller_hash,expires FROM service_call_checks WHERE received IS NULL AND expires>?',
                                 (now,)).fetchall()
            for active in waiting:
                if active['caller_hash'] == digest:
                    raise CallError('call_pending', 409, math.ceil(active['expires'] - now))
            # Several distinct callers can be identified on the same line.
            counts = {key: 0 for key in modems}
            for active in waiting:
                if active['modem'] in counts:
                    counts[active['modem']] += 1
            modem = min(counts, key=counts.get)
            receiver = valid_phone(modems[modem])
            payload = self.notices._encrypt({'phone': phone, 'modem_phone': receiver, 'url': url,
                                             'secret': secret, 'reference': reference})
            db.execute("""INSERT INTO service_call_checks(id, token_id, caller_hash, modem, created, expires, payload)
                          VALUES(?,?,?,?,?,?,?)""", (key, token_id, digest, modem, now, now+WINDOW, payload))
        result = {'request_id': key, 'modem_phone': receiver, 'expires_at': iso(now+WINDOW), 'expires_in': WINDOW}
        self._active.set()
        if 'webhook_secret' not in body:
            result['webhook_secret'] = secret
        return result

    def claim_calls(self, db, records):
        """Either reader can win. Claim a single ring and schedule its callback atomically."""
        now = self.clock()
        by_modem = {}
        for row in db.execute('SELECT id,token_id,modem,caller_hash,created,expires FROM service_call_checks WHERE received IS NULL'):
            by_modem.setdefault(row['modem'], []).append(row)
        deferred = set()
        if not by_modem:
            return deferred
        matches = {}
        for record in records:
            if record.get('kind') != 'call' or record.get('direction') != 'incoming':
                continue
            checks = by_modem.get(record.get('modem_id'))
            if not checks:
                continue
            at = instant(record.get('timestamp'))
            if not now - WINDOW - 300 <= at <= now:
                continue
            eligible = [row for row in checks if row['created'] <= at < row['expires']]
            if not eligible:
                continue
            key = record['id']
            if db.execute('SELECT 1 FROM notification_bridge WHERE id=?', (key,)).fetchone():
                continue
            if not record.get('phone'):
                if record.get('status') != 'ended' and now - at < CALLER_ID_GRACE:
                    deferred.add(key)
                continue
            try:
                digest = self.notices.identity._hash('call:' + valid_phone(record['phone']))
            except ValueError:
                continue
            for row in eligible:
                if row['caller_hash'] != digest:
                    continue
                previous = matches.get(row['id'])
                if previous is None or at < previous[0]:
                    matches[row['id']] = (at, key, row['token_id'])
        for request_id, (at, key, token_id) in matches.items():
            db.execute('UPDATE service_call_checks SET received=?,send_after=? WHERE id=? AND received IS NULL',
                       (at, now, request_id))
            # Keep the private call archive intact. This marker outlives the
            # challenge, including a successful webhook followed by a restart.
            db.execute('INSERT INTO notification_bridge VALUES(?,?)', (key, now))
            record_call(db, 'matched', token_id, request_id)
        return deferred

    def _match(self, pending):
        journal = self.notices.telephony.store
        try:
            revision = journal.path.stat().st_mtime_ns
        except FileNotFoundError:
            return
        marker = (revision, pending)
        if self._last_scan == marker:
            return
        records = journal.read().get('records', {}).values()
        with self.store.connect() as db:
            self.claim_calls(db, records)
        self._last_scan = marker

    def process_once(self):
        with self.store.connect() as db:
            if not db.execute('SELECT 1 FROM service_call_checks LIMIT 1').fetchone():
                self._active.clear()
                self._last_scan = None
                return False
            pending = tuple(r['id'] for r in db.execute('SELECT id FROM service_call_checks WHERE received IS NULL ORDER BY id'))
        if pending:
            self._match(pending)
        with self.store.connect() as db:
            # Match by time of the first ring, including after a short restart.
            now = self.clock()
            stale = db.execute("""SELECT id,token_id,received FROM service_call_checks WHERE
                               (received IS NULL AND expires<=?) OR expires<=? OR (attempts>? AND send_after<=?)""",
                               (now-CALLER_ID_GRACE, now-300, len(RETRIES), now)).fetchall()
            for old in stale:
                record_call(db, 'expired' if old['received'] is None else 'failed', old['token_id'], old['id'])
                db.execute('DELETE FROM service_call_checks WHERE id=?', (old['id'],))
            row = db.execute('SELECT * FROM service_call_checks WHERE send_after<=? ORDER BY send_after LIMIT 1', (now,)).fetchone()
            if not row:
                return False
            db.execute('UPDATE service_call_checks SET attempts=attempts+1,send_after=? WHERE id=?', (now+30, row['id']))
        success = False
        try:
            data = self.notices._decrypt(row['payload'])
            event = {'event':'call_received', 'request_id':row['id'], 'phone':data['phone'],
                     'modem_phone':data['modem_phone'], 'received_at':iso(row['received'])}
            if data['reference']:
                event['reference'] = data['reference']
            success = send_webhook(data['url'], data['secret'], event)
        except Exception:
            # Never log the callback URI, signature or the caller's phone.
            pass
        attempt = row['attempts']
        with self.store.connect() as db:
            result = 'delivered' if success else ('retry' if attempt < len(RETRIES) else 'failed')
            record_call(db, result, row['token_id'], row['id'])
            if success or attempt >= len(RETRIES):
                db.execute('DELETE FROM service_call_checks WHERE id=?', (row['id'],))
            else:
                db.execute('UPDATE service_call_checks SET send_after=? WHERE id=?',
                           (self.clock()+RETRIES[attempt], row['id']))
        if not success:
            import logger
            logger.event('CALL_CALLBACK_FAILED', level='WARNING', details={'attempt': attempt+1, 'retry':attempt<len(RETRIES)})
        return True

    def run(self, stop):
        while not stop.is_set():
            try:
                if self._active.is_set() and self.process_once():
                    continue
            except Exception as error:
                import logger
                logger.event('CALL_VERIFICATION_ERROR', level='ERROR', details={'error_type':type(error).__name__})
            stop.wait(1)
