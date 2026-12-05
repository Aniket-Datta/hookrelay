"""SSRF guard tests: blocked targets, scheme/credential rejection, DNS-rebind pin."""
import socket

import pytest
from httpcore._backends.sync import SyncBackend

from app import sender
from app.sender import _PinnedBackend, send


@pytest.fixture
def no_private(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_TARGETS", raising=False)


def _fake_getaddrinfo(ip):
    def _gai(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 0))]

    return _gai


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254"])
def test_send_blocks_private_targets(monkeypatch, no_private, ip):
    monkeypatch.setattr(sender.socket, "getaddrinfo", _fake_getaddrinfo(ip))
    ok, status, error, _ = send("http://evil.test/x", ["s"], 1, b"{}")
    assert ok is False and status is None
    assert error.startswith("blocked")


def test_send_rejects_non_http_scheme(no_private):
    ok, status, error, _ = send("file:///etc/passwd", ["s"], 1, b"{}")
    assert ok is False and status is None and error.startswith("blocked")


def test_send_rejects_credentials_in_url(no_private):
    ok, status, error, _ = send("http://user:pass@example.com/x", ["s"], 1, b"{}")
    assert ok is False and status is None and error.startswith("blocked")


def test_pinned_backend_connects_to_validated_ip(monkeypatch):
    # DNS rebinding defence: connect() must target the pre-validated IP, never a
    # freshly re-resolved hostname that an attacker could flip to a private IP.
    recorded = {}

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        recorded["host"] = host
        return object()

    monkeypatch.setattr(SyncBackend, "connect_tcp", fake_connect)
    _PinnedBackend("203.0.113.9").connect_tcp("attacker.example", 443)
    assert recorded["host"] == "203.0.113.9"
