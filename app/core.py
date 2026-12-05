"""Pure logic: signing, retry timing, SSRF address checks. No I/O, easy to test."""
import hashlib
import hmac
import ipaddress
import random

BASE_DELAY = 2
MAX_DELAY = 300

# Keep SEND_TIMEOUT < LEASE_SECONDS: an attempt still in flight when the lease
# expires can be reclaimed and double-delivered. (urllib's timeout is per socket
# op, not a hard total, so leave a margin.)
LEASE_SECONDS = 30
SEND_TIMEOUT = 10

# After a secret rotation the previous secret keeps signing (alongside the new
# one) for this long, giving the receiver a window to switch over with no gap.
ROTATION_GRACE_SECONDS = 24 * 60 * 60


def sign(secret: str, timestamp: int, body: bytes) -> str:
    message = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify(secret: str, timestamp: int, body: bytes, signature: str,
           now: int, tolerance: int = 300) -> bool:
    if abs(now - timestamp) > tolerance:
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature)


def backoff_seconds(attempt: int, rand=random.random) -> float:
    """Exponential backoff with full jitter. attempt starts at 1.

    The retry delay is drawn uniformly from [0, ceiling], where the ceiling
    doubles each attempt and is capped at MAX_DELAY. Full jitter (AWS's
    recommended variant) spreads retries across the whole window, which
    de-synchronises many workers retrying a recovered endpoint better than
    equal jitter.
    """
    ceiling = min(MAX_DELAY, BASE_DELAY * 2 ** (attempt - 1))
    return rand() * ceiling


# 408 (Request Timeout) and 429 (Too Many Requests) are the receiver asking us to
# try again, so they stay retryable. Every other 4xx is a request the receiver will
# reject the same way forever (bad URL, auth, gone), so retrying only wastes budget.
RETRYABLE_4XX = {408, 429}


def classify(ok: bool, status_code) -> str:
    """Classify an attempt: 'delivered', 'permanent', or 'transient'.

    Connection errors and timeouts arrive with status_code=None and are treated
    as transient (the endpoint may recover). 5xx is always transient.
    """
    if ok:
        return "delivered"
    if status_code is not None and 400 <= status_code < 500 and status_code not in RETRYABLE_4XX:
        return "permanent"
    return "transient"


def next_status(ok: bool, status_code, attempts: int, max_attempts: int) -> str:
    kind = classify(ok, status_code)
    if kind == "delivered":
        return "delivered"
    if kind == "permanent":
        return "dead"  # skip the remaining retry budget: it will never succeed
    return "dead" if attempts >= max_attempts else "pending"


def is_blocked_ip(ip_str: str) -> bool:
    """True if an IP must never be a webhook target (SSRF guard).

    Blocks loopback, private (RFC 1918 + ULA), link-local (incl. the
    169.254.169.254 cloud metadata address), reserved, multicast, and the
    unspecified address. An unparseable value is blocked too, fail-closed.
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified)
