"""Revalidate the verified QR device and printed code immediately before dialling."""
from dataclasses import dataclass
from hashlib import sha256
import time

from link_manager import normalize_phone
from physical_gates import physical_gate_phone


def digest(token):
    return sha256(token.encode()).hexdigest()


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS qr_command_proofs(
        request_id TEXT PRIMARY KEY, branch_id TEXT NOT NULL, gate_id TEXT NOT NULL,
        member_hash TEXT NOT NULL, local_qr_hash TEXT, shared_qr_hash TEXT, session_hash TEXT,
        created REAL NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS qr_command_proof_age ON qr_command_proofs(created)')


@dataclass(frozen=True)
class QrCommandProof:
    branch_id: str
    gate_id: str
    member_hash: str
    local_qr_hash: str | None
    shared_qr_hash: str | None
    session_hash: str | None

    def request_key(self, request_id):
        # ':' is outside the public idempotency-key alphabet.
        scope = (self.member_hash, self.branch_id, self.gate_id, self.local_qr_hash or '',
                 self.shared_qr_hash or '', request_id)
        return 'qr:' + digest(':'.join(scope))

    @classmethod
    def load(cls, db, request_id):
        row = db.execute('SELECT branch_id,gate_id,member_hash,local_qr_hash,shared_qr_hash,session_hash '
                         'FROM qr_command_proofs WHERE request_id=?', (request_id,)).fetchone()
        return cls(*row) if row else None

    def save(self, db, request_id):
        now = time.time()
        # All hardware commands have a maximum lifetime of one hour.
        db.execute('DELETE FROM qr_command_proofs WHERE created<?', (now - 86400,))
        db.execute('INSERT INTO qr_command_proofs VALUES(?,?,?,?,?,?,?,?)',
                   (request_id, self.branch_id, self.gate_id, self.member_hash,
                    self.local_qr_hash, self.shared_qr_hash, self.session_hash, now))

    def allows(self, db, token, card, gate, now):
        if str(card['branch_id']) != self.branch_id or gate.stable_id != self.gate_id:
            return False
        phone = normalize_phone(card.get('phone'))
        device = db.execute('SELECT 1 FROM gate_qr_devices WHERE token_hash=? AND branch_id=? '
                            'AND client_token=? AND phone=? AND revoked=0 AND expires>?',
                            (self.member_hash, self.branch_id, token, phone, now)).fetchone()
        if not device:
            return False
        local = db.execute('SELECT enabled,token FROM gate_qr_links WHERE branch_id=? AND gate_id=?',
                           (self.branch_id, self.gate_id)).fetchone()
        if local and not local['enabled']:
            return False
        if (digest(local['token']) if local else None) != self.local_qr_hash:
            return False
        if not self.shared_qr_hash:
            return local is not None
        target = physical_gate_phone(gate)
        group = db.execute('SELECT token FROM physical_qr WHERE phone=? AND enabled=1', (target,)).fetchone()
        if not group or digest(group['token']) != self.shared_qr_hash:
            return False
        # A legacy branch device uses only its own verified membership. A
        # multi-branch verification also needs its live physical-gate session.
        if not self.session_hash:
            return True
        return bool(db.execute('SELECT 1 FROM physical_qr_sessions WHERE token_hash=? '
                               'AND gate_phone=? AND phone=? AND expires>?',
                               (self.session_hash, target, phone, now)).fetchone())
