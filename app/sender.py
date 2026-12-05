"""One HTTP delivery attempt, guarded against SSRF and DNS rebinding."""
import os
import socket
import time
from urllib.parse import urlsplit

import httpx
from httpcore._backends.sync import SyncBackend

from app.core import SEND_TIMEOUT, is_blocked_ip, sign


class BlockedTargetError(Exception):
    """The target URL used a bad scheme or resolved to a disallowed address."""


def _allow_private() -> bool:
    return os.environ.get("ALLOW_PRIVATE_TARGETS", "").lower() in ("1", "true", "yes")


class _PinnedBackend(SyncBackend):
    """Connects to one pre-validated IP, ignoring the host it is handed.

    We resolve and vet the address once, then force the socket to that IP. A
    rebinding DNS server that answers with a public IP during validation and a
    private IP at connect time cannot win, because connect never re-resolves.
    TLS still uses the original hostname for SNI and certificate verification.
    """

    def __init__(self, ip: str) -> None:
        super().__init__()
        self._ip = ip

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return super().connect_tcp(self._ip, port, timeout, local_address, socket_options)


def _resolve_and_validate(host: str) -> str:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    ips = [info[4][0] for info in infos]
    if not ips:
        raise BlockedTargetError(f"could not resolve {host}")
    if not _allow_private():
        for ip in ips:
            if is_blocked_ip(ip):
                raise BlockedTargetError(f"blocked address {ip} for host {host}")
    return ips[0]


def send(url: str, signing_secrets, event_id: int, body: bytes, timeout: float = SEND_TIMEOUT):
    """Return (ok, http_status, error, duration_ms). timeout is per socket op, not a hard total.

    signing_secrets is an ordered list (current first, previous during a rotation
    grace window); each secret contributes one `v1,<hmac>` token to the signature
    header so a receiver can accept the new secret before dropping the old one.
    """
    ts = int(time.time())
    start = time.perf_counter()
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise BlockedTargetError(f"scheme {parts.scheme!r} is not allowed")
        if parts.username or parts.password:
            raise BlockedTargetError("credentials in the URL are not allowed")
        host = parts.hostname
        if not host:
            raise BlockedTargetError("URL has no host")
        ip = _resolve_and_validate(host)
    except BlockedTargetError as exc:
        return False, None, f"blocked: {exc}", _elapsed_ms(start)
    except Exception as exc:  # DNS failure, malformed URL
        return False, None, str(exc)[:500], _elapsed_ms(start)

    signature = " ".join(f"v1,{sign(s, ts, body)}" for s in signing_secrets)
    headers = {
        "Content-Type": "application/json",
        "X-HookRelay-Event-Id": str(event_id),
        "X-HookRelay-Timestamp": str(ts),
        "X-HookRelay-Signature": signature,
    }

    transport = httpx.HTTPTransport(retries=0)
    transport._pool._network_backend = _PinnedBackend(ip)
    try:
        with httpx.Client(transport=transport, timeout=timeout, follow_redirects=False) as client:
            response = client.post(url, content=body, headers=headers)
        ok = 200 <= response.status_code < 300
        error = None if ok else f"HTTP {response.status_code}"
        return ok, response.status_code, error, _elapsed_ms(start)
    except Exception as exc:  # network error, timeout, malformed response
        return False, None, str(exc)[:500], _elapsed_ms(start)


def _elapsed_ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)
