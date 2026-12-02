"""C1: src.utils connectivity probe must not mutate process-global socket state."""
import socket

import pytest

from src import utils


@pytest.fixture
def default_timeout_none():
    previous = socket.getdefaulttimeout()
    socket.setdefaulttimeout(None)
    yield
    socket.setdefaulttimeout(previous)


def test_is_internet_available_preserves_global_socket_timeout(monkeypatch, default_timeout_none):
    class _Conn:
        closed = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            _Conn.closed = True
            return False

        def connect(self, addr):  # legacy path: socket.socket(...).connect
            return None

        def close(self):
            _Conn.closed = True

    def _fake_create_connection(address, timeout=None, *args, **kwargs):
        assert timeout == 3.0
        return _Conn()

    monkeypatch.setattr(socket, "create_connection", _fake_create_connection)
    monkeypatch.setattr(socket, "socket", lambda *a, **k: _Conn())

    assert utils.is_internet_available() is True
    assert socket.getdefaulttimeout() is None
    assert _Conn.closed, "probe socket must be closed, not leaked"


def test_is_internet_available_false_on_error_without_touching_timeout(monkeypatch, default_timeout_none):
    def _boom(*args, **kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "socket", _boom)

    assert utils.is_internet_available() is False
    assert socket.getdefaulttimeout() is None
