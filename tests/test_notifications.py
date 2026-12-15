"""Regression tests for delivery preparation, stale grants and orderly shutdown."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from link_manager import LinkManager, set_notify_hook
from notifications import NotificationDispatcher
from runtime_state import RuntimeState
from storage import config
import logger


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(config, "OUTBOUND_ENABLED", True)
    set_notify_hook(None)
    links = LinkManager(tmp_path / "links.json")
    token = links.create_link({"branch_id": 1, "gate_access": True, "mailing_enabled": True})
    links.bind_identity("max", 101, token=token)
    state = RuntimeState(tmp_path / "runtime.sqlite3")
    sends = []

    def send(payload):
        sends.append(payload)
        return True

    dispatcher = NotificationDispatcher({"max": send}, state, {"max": lambda: {"ready": True}}, links)
    yield links, token, state, dispatcher, sends
    set_notify_hook(None)


def enqueue(links, token, state, event="granted"):
    payload = dict(links.load_links()[token], token=token, event=event)
    return state.enqueue("max", payload)


def test_expired_grant_does_not_send_if_scheduler_has_not_cleaned_it_up(delivery):
    links, token, state, dispatcher, sends = delivery
    links.set_expiry_at(token, "2000-01-01T23:59:59+03:00")
    enqueue(links, token, state)
    dispatcher.process_once()
    assert not sends and state.notification_counts() == {"failed": 1}


def test_revocation_notice_does_not_describe_currently_active_access(delivery):
    links, token, state, dispatcher, sends = delivery
    enqueue(links, token, state, "revoked")
    dispatcher.process_once()
    assert not sends and state.notification_counts() == {"failed": 1}


def test_permission_read_failure_keeps_unsent_notification_pending(delivery, monkeypatch):
    links, token, state, dispatcher, sends = delivery
    enqueue(links, token, state)
    original = links.load_links

    def unavailable():
        raise OSError("synthetic-private-details")

    monkeypatch.setattr(links, "load_links", unavailable)
    with pytest.raises(OSError):
        dispatcher.process_once()
    assert state.notification_counts() == {"pending": 1} and not sends
    monkeypatch.setattr(links, "load_links", original)
    dispatcher.process_once()
    assert len(sends) == 1 and state.notification_counts() == {"sent": 1}


@pytest.mark.parametrize("disabled", ["outbound", "not_ready"])
def test_disabled_delivery_never_claims_or_sends(delivery, monkeypatch, disabled):
    links, token, state, dispatcher, sends = delivery
    enqueue(links, token, state)
    if disabled == "outbound":
        monkeypatch.setattr(config, "OUTBOUND_ENABLED", False)
    else:
        dispatcher.ready["max"] = lambda: {"ready": False}
    dispatcher.process_once()
    assert not sends and state.notification_counts() == {"pending": 1}


class StopAfterCycles:
    def __init__(self, count):
        self.count, self.delays = count, []

    def is_set(self):
        return len(self.delays) >= self.count

    def wait(self, timeout):
        self.delays.append(timeout)
        return self.is_set()


def test_worker_survives_readiness_error_and_reports_only_safe_error_type(delivery):
    links, token, state, dispatcher, sends = delivery
    enqueue(links, token, state)
    attempts = []

    def readiness():
        attempts.append(True)
        if len(attempts) == 1:
            raise OSError("PRIVATE READINESS DETAILS")
        return {"ready": True}

    dispatcher.ready["max"] = readiness
    dispatcher._stop = StopAfterCycles(2)
    dispatcher._run()
    assert len(sends) == 1 and state.notification_counts() == {"sent": 1}
    assert dispatcher.status()["consecutive_failures"] == 0
    assert dispatcher.status()["last_success_at"] is not None
    records = logger.read_events()
    errors = [r for r in records if r["event"] == "NOTIFICATION_WORKER_ERROR"]
    assert len(errors) == 1 and errors[0]["details"]["error_type"] == "OSError"
    assert "PRIVATE READINESS" not in str(records)


def test_worker_backoff_is_bounded_after_repeated_database_errors(delivery, monkeypatch):
    _, _, _, dispatcher, _ = delivery

    def broken():
        raise RuntimeError("Synthetic database failure")

    monkeypatch.setattr(dispatcher, "process_once", broken)
    dispatcher._stop = StopAfterCycles(7)
    dispatcher._run()
    assert dispatcher._stop.delays == [2, 4, 8, 16, 30, 30, 30]
    assert dispatcher.status()["consecutive_failures"] == 7
    assert dispatcher.status()["last_error_type"] == "RuntimeError"


@pytest.mark.parametrize('restart_requested', [False, True])
def test_supervisor_uses_shared_service_and_stops_intake_before_workers(delivery, monkeypatch, restart_requested):
    import run
    import scheduler
    import notifications
    import sim800c
    import telegram_channel

    order = []
    service = SimpleNamespace(stop_accepting=lambda: order.append("stop_accepting"),
                              authorize_command=lambda *a, **kw: True, command_finished=lambda *a: None)
    scheduler_stub = SimpleNamespace(start=lambda: None, stop=lambda: order.append("scheduler"))
    notifications_stub = SimpleNamespace(start=lambda: None, stop=lambda: order.append("notifications"),
                                         access_transition=lambda payload: None, event=lambda *a: None, request_stop=lambda: None)
    verification_stops = []
    products = SimpleNamespace(identity=object(), notifications=notifications_stub, bootstrap_console_identity=lambda auth: None,
                               attach=lambda service: None, index_clients=lambda: None,
                               call_verification=SimpleNamespace(run=lambda stop: verification_stops.append(stop.wait(5))),
                               yclients_client_jobs=SimpleNamespace(
                                   start=lambda: order.append("client_ids_start"),
                                   stop=lambda: order.append("client_ids") or True),
                               billing=SimpleNamespace(recover=lambda: None))
    monkeypatch.setitem(sys.modules, "app", SimpleNamespace(
        app=object(), link_manager=object(), branch_manager=object(), access_service=service,
        admin_auth=object(), product_services=lambda: products))
    monkeypatch.setattr(sim800c, "_get_queue", lambda: SimpleNamespace())
    monkeypatch.setattr(sim800c, "monitor_status", lambda stop: None)
    monkeypatch.setattr(scheduler, "Scheduler", lambda *args, **kwargs: scheduler_stub)
    monkeypatch.setattr(notifications, "NotificationDispatcher", lambda *args, **kwargs: notifications_stub)
    channel_stops = []
    def channel_reader(identity):
        assert identity is products.identity
        return SimpleNamespace(monitor=lambda stop: channel_stops.append(stop.wait(5)))
    monkeypatch.setattr(telegram_channel, "ChannelReader", channel_reader)
    server = SimpleNamespace(run=lambda: None, close=lambda: order.append("listener"))
    def create_server(*args, **kwargs):
        from billing_portal_web import MAX_PDF_BYTES
        from branch_appearance_web import MAX_APPEARANCE_REQUEST_BYTES
        from branch_logos import MAX_UPLOAD_BYTES
        assert kwargs['max_request_body_size'] == MAX_APPEARANCE_REQUEST_BYTES + 1
        assert kwargs['max_request_body_size'] > max(MAX_PDF_BYTES, MAX_UPLOAD_BYTES) + 65536
        assert kwargs['max_request_header_size'] == 32 * 1024
        if restart_requested:
            assert kwargs['trusted_proxy'] == '192.0.2.10'
            assert kwargs['trusted_proxy_headers'] == {'x-forwarded-for'} and kwargs['trusted_proxy_count'] == 1
        else:
            assert 'trusted_proxy' not in kwargs
        return server
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(create_server=create_server))
    monkeypatch.setattr(run.signal, "signal", lambda *args: None)
    monkeypatch.setattr(config, 'TRUSTED_REVERSE_PROXY_IP', '192.0.2.10' if restart_requested else '')
    monkeypatch.setattr(config, "BOT_ENABLED", False)
    monkeypatch.setattr(config, "MAX_BOT_ENABLED", False)

    def stop_modem(**kwargs):
        order.append("sim800")
        return True

    monkeypatch.setattr(sim800c, "shutdown", stop_modem)
    if restart_requested:
        import runtime_control
        original = runtime_control.bind_restart
        def trigger(callback):
            original(callback)
            if callback:
                callback()
        monkeypatch.setattr(runtime_control, 'bind_restart', trigger)
        monkeypatch.setattr(run.os, 'execve', lambda executable, args, environment: order.append("restart"))
        run.main()
    else:
        with pytest.raises(RuntimeError, match="Web server stopped"):
            run.main()
    assert order == ["client_ids_start", "stop_accepting"] + (["stop_accepting"] if restart_requested else []) + [
        "listener", "sim800", "scheduler", "client_ids", "notifications"] + (["restart"] if restart_requested else [])
    assert channel_stops == [True]
    assert verification_stops == [True]


@pytest.mark.parametrize('final_status', [0, 1])
def test_windows_launcher_restarts_only_after_explicit_worker_exit(monkeypatch, final_status):
    import subprocess
    import run
    statuses = iter([run.WINDOWS_RESTART_EXIT, final_status])
    launches = []

    class Child:
        def __init__(self, command, **options):
            launches.append((command, options))
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            pass
        def wait(self):
            return next(statuses)

    monkeypatch.setattr(subprocess, 'Popen', Child)
    assert run.supervise_windows() == final_status
    assert len(launches) == 2
    for command, options in launches:
        assert command == [sys.executable, str(Path(run.__file__).resolve()), '--runtime-worker']
        assert options == {'env':config.PROCESS_ENVIRONMENT}


def test_windows_launcher_exits_on_console_interrupt(monkeypatch):
    import subprocess
    import run
    from unittest.mock import MagicMock
    factory = MagicMock()
    factory.return_value.__enter__.return_value.wait.side_effect = [KeyboardInterrupt, 0]
    monkeypatch.setattr(subprocess, 'Popen', factory)
    assert run.supervise_windows() == 0
    factory.assert_called_once()
