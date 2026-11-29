"""Installation-wide three-character identifiers for individual branch gates."""
import hashlib
import secrets
import sqlite3
import string
from contextlib import closing, nullcontext
from storage.product_store import ProductStore

ALPHABET = string.ascii_uppercase + string.digits
CAPACITY = len(ALPHABET) ** 3


def stable_button_id(branch, position, button):
    return button.get('stable_id') or hashlib.sha256(f'{branch}:gate:{position}'.encode()).hexdigest()[:24]


def _code(number):
    base = len(ALPHABET)
    return ALPHABET[number // (base * base)] + ALPHABET[number // base % base] + ALPHABET[number % base]


def _keys(branches):
    return {(str(branch['branch_id']), stable_button_id(branch['branch_id'], position, button))
            for branch in branches for position, button in enumerate(branch.get('buttons', []))
            if button.get('type') == 'gate'}


def _existing(db, keys):
    branch_ids = {key[0] for key in keys}
    query = 'SELECT branch_id,stable_id,gate_index FROM gate_indices'
    rows = (db.execute(query+' WHERE branch_id=?', tuple(branch_ids)) if len(branch_ids)==1 else db.execute(query))
    return {(branch,stable):index for branch,stable,index in rows}


def indices_for_display(store, branches):
    keys = _keys(branches)
    if not keys:
        return {}
    path = (store.path.parent/'application.sqlite3').resolve()
    if path.is_file():
        transaction = ProductStore.connection_for(path)
        source = nullcontext(transaction) if transaction is not None else closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True))
        with source as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='gate_indices'").fetchone():
                result = _existing(db,keys)
                if keys.issubset(result):
                    return result
    # First read after upgrading an existing installation or importing legacy data.
    with store.product().connect() as db:
        return gate_indices(db,branches)


def gate_indices(db, branches):
    keys = _keys(branches)
    if not keys:
        return {}
    db.execute('CREATE TABLE IF NOT EXISTS gate_indices(branch_id TEXT NOT NULL,stable_id TEXT NOT NULL,'
               'gate_index TEXT NOT NULL UNIQUE CHECK(length(gate_index)=3),PRIMARY KEY(branch_id,stable_id))')
    # A keyboard can outlive a branch. Keep only retired codes after its deletion.
    db.execute('CREATE TABLE IF NOT EXISTS retired_gate_indices(gate_index TEXT PRIMARY KEY)')
    db.execute('CREATE TRIGGER IF NOT EXISTS retire_gate_index AFTER DELETE ON gate_indices BEGIN '
               'INSERT OR IGNORE INTO retired_gate_indices VALUES(OLD.gate_index); END')
    result = _existing(db,keys)
    missing = keys.difference(result)
    if missing:
        occupied = {row[0] for row in db.execute('SELECT gate_index FROM gate_indices UNION ALL SELECT gate_index FROM retired_gate_indices')}
        if len(occupied) + len(missing) > CAPACITY:
            raise ValueError('Все трёхсимвольные индексы ворот заняты')
        cursor = secrets.randbelow(CAPACITY)
        for key in sorted(missing):
            while _code(cursor) in occupied:
                cursor = (cursor + 1) % CAPACITY
            index = _code(cursor)
            db.execute('INSERT INTO gate_indices VALUES(?,?,?)', (*key, index))
            result[key] = index
            occupied.add(index)
    return result
