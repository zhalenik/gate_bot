"""A QR action keeps its device and QR generation requirements until dial time."""
import pytest

from access_service import AccessService
from storage import config
from test_billing_queue_integration import finish, queue_for
from test_gate_qr import identities, qr, shared_gate, verify


def enable_billing(qr):
    base = qr.base
    base.billing.grant_gift('11', 5, actor='owner', days=2, mode='replace')
    qr.access = AccessService(base.links, base.branches, billing=base.billing, identity=base.service)
    qr.svc.access = qr.access


@pytest.mark.parametrize('action', [
    'unchanged', 'change_phone', 'rotate', 'forget', 'shared_unchanged',
    'shared_forget', 'shared_rotate', 'shared_revoke_and_restore', 'legacy_forget',
])
def test_recheck_qr_device_before_modem(qr, monkeypatch, action):
    monkeypatch.setattr(config, 'GATE_DRY_RUN', False)
    enable_billing(qr)
    if action == 'legacy_forget':
        device = verify(qr)
        shared_gate(qr)
    else:
        if action.startswith('shared_'):
            shared_gate(qr)
        device = verify(qr)
    queue, modem = queue_for(qr, monkeypatch)
    try:
        accepted = qr.svc.open(qr.raw, device, 'queued-qr-000001')
        assert accepted['status'] == 'success' and modem.ready.wait(2)
        if action == 'change_phone':
            qr.base.links.update_user('example-client', {'phone': '+15550177777'})
        elif action in ('rotate', 'shared_rotate'):
            qr.svc.admin_view('owner', '11', qr.gate.stable_id, 'rotate')
        elif action in ('forget', 'shared_forget', 'legacy_forget'):
            qr.svc.forget_device(qr.raw, device)
        elif action == 'shared_revoke_and_restore':
            for operation in ('revoke', 'create'):
                qr.svc.admin_view('north', '11', qr.gate.stable_id, operation)
        finish(queue, modem)
        expected = int(action in ('unchanged', 'shared_unchanged'))
        assert modem.attempts == expected
        view = qr.base.billing.subscription_view('11')
        assert view['reserved'] == 0 and view['spent'] == expected
        with qr.base.product.connect() as db:
            proof = tuple(db.execute('SELECT * FROM qr_command_proofs').fetchone())
            assert device not in proof and qr.raw not in proof
    finally:
        modem.release.set()
        queue.shutdown()


def test_forget_before_admission_never_enqueues(qr, monkeypatch):
    enable_billing(qr)
    device = verify(qr)
    open_for_token = qr.access.open_for_token

    def forget_then_admit(*args, **kwargs):
        qr.svc.forget_device(qr.raw, device)
        return open_for_token(*args, **kwargs)

    monkeypatch.setattr(qr.access, 'open_for_token', forget_then_admit)
    assert qr.svc.open(qr.raw, device, 'queued-qr-000002')['http_status'] == 403
    with qr.base.product.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM hardware_commands').fetchone()[0] == 0
