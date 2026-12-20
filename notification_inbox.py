"""Personal administrator inbox. The delivery queue is never mutated here."""
import json
import re
import time

from flask import abort, current_app
from itsdangerous import BadData, URLSafeTimedSerializer

from identity_service import ADMIN_EVENTS, admin_receives_event
from product_notifications import TITLES
from storage.sql_documents import read_document


PAGE_SIZE = 100
MAX_IDS = 500
MAX_AGE = 30 * 60


def _placeholders(values):
    return ','.join('?' for _ in values)


class Inbox:
    """All reads and writes share the same authorization predicate and transaction."""

    def __init__(self, services, db, username):
        self.db = db
        self.notices = services.notifications
        admin = services.identity.web_admin(username)
        branch = str(admin.get('branch_id') or '')
        self.person = admin.get('person_id')
        self.where = 'person_id=?'
        self.params = [self.person]
        self.types = [event for event in ADMIN_EVENTS if admin_receives_event(admin, branch, event)]
        if not admin.get('is_super'):
            if branch not in admin['branch_ids']:
                abort(403)
            self.where += f' AND branch_id=? AND event IN ({_placeholders(self.types)})'
            self.params.extend([branch, *self.types])
            settings = read_document(db, 'branches.json').get(branch, {})
            if not settings.get('yclients_enabled', True):
                self.types.remove('marketplace_disconnected')

    def _filter(self, events, unread):
        if (type(unread) is not bool or not isinstance(events, list) or len(events) > len(ADMIN_EVENTS)
                or any(not isinstance(e, str) or e not in self.types for e in events)):
            abort(400, description='Проверьте фильтр событий.')
        events = sorted(set(events))
        where, params = self.where, list(self.params)
        if events:
            where += f' AND event IN ({_placeholders(events)})'
            params.extend(events)
        if unread:
            where += ' AND read_at IS NULL'
        # A confirmation from another account, branch or filter cannot be reused.
        salt = json.dumps(['gatebot-inbox-v1', where, params])
        return where, params, URLSafeTimedSerializer(current_app.secret_key, salt=salt)

    @staticmethod
    def _load(signer, raw, kind):
        if isinstance(raw, str) and 0 < len(raw) <= 2048:
            try:
                payload = signer.loads(raw, max_age=MAX_AGE)
                if payload[0] == kind:
                    return payload[1:]
            except BadData:
                pass
        abort(400, description='Выбор событий устарел. Обновите список.')

    def page(self, args):
        if set(args) - {'event', 'unread', 'cursor'} or args.get('unread', '0') not in ('0', '1'):
            abort(400, description='Проверьте фильтр событий.')
        where, params, signer = self._filter(args.getlist('event'), args.get('unread') == '1')
        cursor = args.get('cursor')
        if cursor:
            snapshot, created, identifier = self._load(signer, cursor, 'page')
            last, cutoff = self._load(signer, snapshot, 'selection')
        else:
            # One high-water mark for all pages and for the subsequent bulk action.
            # created also guards against rowid reuse after deleting the newest rows.
            last = self.db.execute('SELECT coalesce(max(rowid),0) FROM notification_inbox').fetchone()[0]
            cutoff = time.time()
            snapshot = signer.dumps(['selection', last, cutoff])
        where += ' AND rowid<=? AND created<=?'
        params.extend([last, cutoff])
        totals = self.db.execute(f'SELECT count(*), count(*)-count(read_at) FROM notification_inbox WHERE {where}',
                                 params).fetchone()
        unread = self.db.execute(f'SELECT count(*) FROM notification_inbox WHERE {self.where} AND read_at IS NULL',
                                 self.params).fetchone()[0]
        if cursor:
            where += ' AND (created,id)<(?,?)'
            params.extend([created, identifier])
        rows = self.db.execute(f'SELECT * FROM notification_inbox WHERE {where} ORDER BY created DESC,id DESC LIMIT ?',
                               [*params, PAGE_SIZE + 1]).fetchall()
        items = [{**self.notices._decrypt(row['payload']), 'id': row['id'], 'event': row['event'],
                  'created': row['created'], 'read': row['read_at'] is not None} for row in rows[:PAGE_SIZE]]
        next_cursor = None
        if len(rows) > PAGE_SIZE:
            next_cursor = signer.dumps(['page', snapshot, items[-1]['created'], items[-1]['id']])
        return {'items': items, 'unread': unread, 'total': totals[0], 'unread_filtered': totals[1],
                'types': [{'event': e, 'title': TITLES[e]} for e in self.types],
                'snapshot': snapshot, 'next_cursor': next_cursor}

    def _apply(self, action, where, params):
        if action == 'read':
            return self.db.execute(f'UPDATE notification_inbox SET read_at=? WHERE {where} AND read_at IS NULL',
                                   [time.time(), *params]).rowcount
        if action == 'delete':
            return self.db.execute(f'DELETE FROM notification_inbox WHERE {where}', params).rowcount
        abort(400, description='Выберите действие с событиями.')

    def read_all(self):
        return self._apply('read', self.where, self.params)

    def bulk(self, body):
        action = body.get('action')
        if set(body) == {'action', 'ids'}:
            ids = body['ids']
            if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_IDS
                    or any(not isinstance(i, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', i) for i in ids)):
                abort(400, description='Выберите от 1 до 500 событий.')
            ids = list(dict.fromkeys(ids))
            where = self.where + f' AND id IN ({_placeholders(ids)})'
            params = [*self.params, *ids]
            count = self.db.execute(f'SELECT count(*) FROM notification_inbox WHERE {where}', params).fetchone()[0]
            if count != len(ids):
                abort(404, description='Одно из событий недоступно. Обновите список.')
        elif set(body) == {'action', 'events', 'unread', 'snapshot'}:
            where, params, signer = self._filter(body['events'], body['unread'])
            last, cutoff = self._load(signer, body['snapshot'], 'selection')
            where += ' AND rowid<=? AND created<=?'
            params.extend([last, cutoff])
        else:
            abort(400, description='Уточните выбор событий.')
        return self._apply(action, where, params)
