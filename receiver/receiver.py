"""Fake customer server that fails on purpose."""
import os
import random
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAIL_RATE = float(os.getenv("FAIL_RATE", "0.5"))


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        code = 500 if random.random() < FAIL_RATE else 200
        print(f"event={self.headers.get('X-HookRelay-Event-Id')} -> {code} "
              f"{body[:200]!r}", flush=True)
        self.send_response(code)
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
