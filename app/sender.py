"""One HTTP delivery attempt."""
import time
import urllib.error
import urllib.request

from app.core import SEND_TIMEOUT, sign


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def send(url: str, secret: str, event_id: int, body: bytes, timeout: float = SEND_TIMEOUT):
    """Return (ok, http_status, error). timeout is per socket op, not a hard total."""
    ts = int(time.time())
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-HookRelay-Event-Id": str(event_id),
        "X-HookRelay-Timestamp": str(ts),
        "X-HookRelay-Signature": sign(secret, ts, body),
    })
    try:
        with _opener.open(request, timeout=timeout) as response:
            return True, response.status, None
    except urllib.error.HTTPError as exc:
        return False, exc.code, f"HTTP {exc.code}"
    except Exception as exc:  # network error, timeout, malformed response
        return False, None, str(exc)[:500]
