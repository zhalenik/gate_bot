"""The web process may request a restart only while the supervisor owns the runtime."""
from threading import Lock
from uuid import uuid4

_lock = Lock()
_restart = None
# Changes on every interpreter start, including execve with the same PID.
INSTANCE_ID = uuid4().hex


def bind_restart(callback):
    global _restart
    with _lock:
        _restart = callback


def restart_callback():
    with _lock:
        return _restart
