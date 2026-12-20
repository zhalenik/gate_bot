"""Persistent bot checkpoints and at-most-once claims for external effects.

The business access records remain owned by AccessService. This database stores
only delivery state. Each operation has its own SQLite connection, so the Flask
thread, bot threads, and local worker can share it safely.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from filelock import FileLock

CHAT_KEEP_SECONDS = 47 * 3600


class BotStateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite's busy timeout does not serialize simultaneous WAL mode
        # transitions on a newly created database, notably on Windows. Lock
        # bootstrap before opening a connection; normal operations retain
        # SQLite's own transactional concurrency after initialization.
        with FileLock(str(self.path) + ".init.lock", timeout=30), self._connect() as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bot_claims (
                    namespace TEXT NOT NULL,
                    event_key TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'claimed',
                    error_code TEXT,
                    completed_at REAL,
                    PRIMARY KEY (namespace, event_key)
                );
                CREATE TABLE IF NOT EXISTS bot_checkpoints (
                    namespace TEXT NOT NULL,
                    checkpoint_key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (namespace, checkpoint_key)
                );
                CREATE TABLE IF NOT EXISTS webhook_inbox (
                    id INTEGER PRIMARY KEY,
                    namespace TEXT NOT NULL, event_key TEXT NOT NULL,
                    received REAL NOT NULL, payload BLOB,
                    UNIQUE(namespace,event_key)
                );
                CREATE INDEX IF NOT EXISTS webhook_waiting ON webhook_inbox(namespace,id) WHERE payload IS NOT NULL;
                CREATE INDEX IF NOT EXISTS webhook_receipts ON webhook_inbox(received) WHERE payload IS NULL;
                CREATE TABLE IF NOT EXISTS chat_messages (
                    namespace TEXT NOT NULL, chat TEXT NOT NULL, message_id INTEGER NOT NULL,
                    sent REAL NOT NULL, PRIMARY KEY(namespace,chat,message_id)
                );
                CREATE INDEX IF NOT EXISTS chat_message_age ON chat_messages(sent);
            """)
            # Keep delivery state from earlier local builds. The immediate
            # transaction serializes startup migrations between the two bots.
            db.execute("BEGIN IMMEDIATE")
            chat_columns = {row[1] for row in db.execute('PRAGMA table_info(chat_messages)')}
            if 'cleanup_at' not in chat_columns:
                db.execute('ALTER TABLE chat_messages ADD COLUMN cleanup_at REAL')
                db.execute('UPDATE chat_messages SET cleanup_at=sent+?', (CHAT_KEEP_SECONDS,))
            if 'deletable_at' not in chat_columns:
                db.execute('ALTER TABLE chat_messages ADD COLUMN deletable_at REAL NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS chat_cleanup ON chat_messages(namespace,cleanup_at)')
            columns = {row[1] for row in db.execute("PRAGMA table_info(bot_claims)")}
            for name, definition in (
                ("outcome", "TEXT NOT NULL DEFAULT 'claimed'"),
                ("error_code", "TEXT"), ("completed_at", "REAL"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE bot_claims ADD COLUMN {name} {definition}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _chat_id(mid):
        # MAX returns opaque strings. Prefix them to avoid SQLite numeric affinity.
        return 'mid:' + mid if isinstance(mid, str) else mid

    def track_chat_message(self, namespace, chat, message_id, sent, *, deletable_at=0):
        if not (type(message_id) is int and message_id > 0 or isinstance(message_id,str) and message_id):
            return
        with self._connect() as db:
            db.execute('INSERT OR IGNORE INTO chat_messages '
                       '(namespace,chat,message_id,sent,cleanup_at,deletable_at) VALUES(?,?,?,?,?,?)',
                       (namespace, str(chat), self._chat_id(message_id), sent, sent + CHAT_KEEP_SECONDS, deletable_at))

    def request_telegram_cleanup(self, namespace, chat, through):
        """Queue this dialog up to /clear, returning only the first Bot API batch."""
        now = time.time()
        scope = (namespace, str(chat), through, now - 48 * 3600)
        with self._connect() as db:
            db.execute('UPDATE chat_messages SET cleanup_at=MAX(?,deletable_at) '
                       'WHERE namespace=? AND chat=? AND message_id<=? AND sent>?', (now, *scope))
            return [row[0] for row in db.execute(
                'SELECT message_id FROM chat_messages WHERE namespace=? AND chat=? AND message_id<=? '
                'AND sent>? AND cleanup_at<=? ORDER BY message_id DESC LIMIT 100', (*scope, now))]

    def pause_chat_cleanup(self, namespace, chat, retry_ids, delay):
        until = time.time() + delay
        with self._connect() as db:
            db.execute('UPDATE chat_messages SET cleanup_at=MAX(?,cleanup_at),deletable_at=MAX(?,deletable_at) '
                       'WHERE namespace=? AND chat=?', (until, until, namespace, str(chat)))
            # Menu replacement can request an early delete ahead of the normal 47-hour cleanup.
            db.executemany('UPDATE chat_messages SET cleanup_at=deletable_at '
                           'WHERE namespace=? AND chat=? AND message_id=?',
                           [(namespace, str(chat), mid) for mid in retry_ids])

    def message_time(self, namespace, chat, message_id):
        with self._connect() as db:
            row = db.execute('SELECT sent FROM chat_messages WHERE namespace=? AND chat=? AND message_id=?',
                             (namespace, str(chat), self._chat_id(message_id))).fetchone()
        return row[0] if row else None

    def reschedule_cleanup(self, namespace, chat, ids, delay=60):
        with self._connect() as db:
            db.executemany('UPDATE chat_messages SET cleanup_at=? WHERE namespace=? AND chat=? AND message_id=?',
                           [(time.time()+delay,namespace,str(chat),self._chat_id(mid)) for mid in ids])

    def due_cleanup(self, namespace, limit):
        now = time.time()
        with self._connect() as db:
            # MAX does not impose Telegram's 48-hour limit on deleting bot messages.
            if namespace.startswith('telegram:'):
                db.execute('DELETE FROM chat_messages WHERE namespace=? AND sent<=?', (namespace,now-48*3600))
            rows = db.execute('SELECT chat,message_id FROM chat_messages WHERE namespace=? AND cleanup_at<=? '
                              'ORDER BY cleanup_at LIMIT ?', (namespace,now,limit)).fetchall()
        grouped = {}
        for chat, mid in rows:
            grouped.setdefault(chat, []).append(mid.removeprefix('mid:') if isinstance(mid,str) else mid)
        return grouped

    def recent_chat_messages(self, namespace, chat):
        with self._connect() as db:
            return [r[0] for r in db.execute('SELECT message_id FROM chat_messages WHERE namespace=? AND chat=? AND sent>? ORDER BY message_id DESC',
                                              (namespace, str(chat), time.time() - 48 * 3600))]

    def forget_chat_messages(self, namespace, chat, ids):
        with self._connect() as db:
            db.executemany('DELETE FROM chat_messages WHERE namespace=? AND chat=? AND message_id=?',
                           [(namespace, str(chat), self._chat_id(mid)) for mid in ids])

    def claim(self, namespace: str, event_key: str, *, previous_key: str = '') -> bool:
        """Claim before effects; a crash never automatically repeats them.

        If a process stops after the claim but before dialing, that command is
        deliberately not retried automatically. MAX also claims nonphysical
        updates before replies or binding. The customer can act again, producing
        a new event key; the domain service rechecks access/cooldown.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if previous_key:
                migrated = db.execute(
                    'INSERT OR IGNORE INTO bot_claims(namespace,event_key,created_at,outcome,error_code,completed_at) '
                    'SELECT namespace,?,created_at,outcome,error_code,completed_at FROM bot_claims '
                    'WHERE namespace=? AND event_key=?', (event_key,namespace,previous_key))
                if migrated.rowcount:
                    return False
            cursor = db.execute(
                "INSERT OR IGNORE INTO bot_claims(namespace,event_key,created_at) VALUES (?,?,?)",
                (namespace, event_key, time.time()),
            )
            return cursor.rowcount == 1

    def seen(self, namespace: str, event_key: str) -> bool:
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM bot_claims WHERE namespace=? AND event_key=?",
                (namespace, event_key),
            ).fetchone() is not None

    def finish(self, namespace: str, event_key: str, outcome: str, error_code: str | None = None) -> None:
        if outcome not in {"handled", "failed", "unknown", "cancelled"}:
            raise ValueError("Invalid bot event outcome")
        if error_code is not None and not re.fullmatch(r"[A-Za-z0-9_.]{1,100}", error_code):
            error_code = "unclassified_error"
        with self._connect() as db:
            db.execute(
                "UPDATE bot_claims SET outcome=?,error_code=?,completed_at=? WHERE namespace=? AND event_key=?",
                (outcome, error_code, time.time(), namespace, event_key),
            )

    def event_state(self, namespace: str, event_key: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT outcome,error_code,created_at,completed_at FROM bot_claims WHERE namespace=? AND event_key=?",
                (namespace, event_key),
            ).fetchone()
        return dict(zip(("outcome", "error_code", "created_at", "completed_at"), row)) if row else None

    def get_checkpoint(self, namespace: str, key: str, default: Any = None) -> Any:
        with self._connect() as db:
            row = db.execute(
                "SELECT value FROM bot_checkpoints WHERE namespace=? AND checkpoint_key=?",
                (namespace, key),
            ).fetchone()
        return json.loads(row[0]) if row is not None else default

    def set_checkpoint(self, namespace: str, key: str, value: Any, *, expected=None) -> None:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self._connect() as db:
            if expected is not None:
                # A background edit must not replace the menu a newer command just published.
                db.execute('UPDATE bot_checkpoints SET value=? WHERE namespace=? AND checkpoint_key=? AND value=?',
                           (encoded, namespace, key, json.dumps(expected, ensure_ascii=False, allow_nan=False)))
                return
            db.execute(
                "INSERT INTO bot_checkpoints(namespace,checkpoint_key,value) VALUES (?,?,?) "
                "ON CONFLICT(namespace,checkpoint_key) DO UPDATE SET value=excluded.value",
                (namespace, key, encoded),
            )

    def checkpoints(self, namespace, prefix=''):
        with self._connect() as db:
            rows = db.execute('SELECT checkpoint_key,value FROM bot_checkpoints WHERE namespace=? '
                              'AND substr(checkpoint_key,1,?)=?', (namespace,len(prefix),prefix)).fetchall()
        return [(key, json.loads(value)) for key, value in rows]

    def discard_checkpoint(self, namespace, key, *, expected=None):
        with self._connect() as db:
            encoded = json.dumps(expected, ensure_ascii=False, allow_nan=False) if expected is not None else None
            deleted = db.execute('DELETE FROM bot_checkpoints WHERE namespace=? AND checkpoint_key=? AND (? IS NULL OR value=?)',
                                 (namespace, key, encoded, encoded))
            return deleted.rowcount == 1

    def enqueue_webhook(self, namespace, key, payload):
        now = time.time()
        with self._connect() as db:
            db.execute('DELETE FROM webhook_inbox WHERE payload IS NULL AND received<?', (now-7*86400,))
            db.execute('INSERT OR IGNORE INTO webhook_inbox(namespace,event_key,received,payload) VALUES(?,?,?,?)',
                       (namespace,key,now,payload))

    def claim_webhook(self, namespace):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,received,payload FROM webhook_inbox WHERE namespace=? AND payload IS NOT NULL ORDER BY id LIMIT 1',
                             (namespace,)).fetchone()
            if row is None:
                return None
            # Keep the receipt, discard private content, and never repeat an
            # effect whose outcome became unknown after the worker claimed it.
            db.execute('UPDATE webhook_inbox SET payload=NULL WHERE id=?', (row[0],))
            return row[1],row[2]
