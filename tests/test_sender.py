import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.core import verify
from app.sender import send


@pytest.fixture(autouse=True)
def allow_private(monkeypatch):
    monkeypatch.setenv("ALLOW_PRIVATE_TARGETS", "true")


@pytest.fixture
def server():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            seen["headers"] = self.headers
            self.send_response(int(self.path.strip("/")))
            self.send_header("Location", "/200")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", seen
    httpd.shutdown()


def test_success_is_signed(server):
    url, seen = server
    assert send(url + "/200", ["s"], 7, b"{}")[:2] == (True, 200)
    ts = int(seen["headers"]["X-HookRelay-Timestamp"])
    # Header is space-joined "v1,<hex>" tokens (one per signing secret); take v1's.
    sig = seen["headers"]["X-HookRelay-Signature"].split()[0].split(",", 1)[1]
    assert verify("s", ts, seen["body"], sig, now=ts)


@pytest.mark.parametrize("code", [302, 500])
def test_redirects_and_errors_fail(server, code):
    url, _ = server
    assert send(f"{url}/{code}", ["s"], 7, b"{}")[:2] == (False, code)
