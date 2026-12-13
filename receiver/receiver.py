"""Fake customer server that fails on purpose and records what it received.

Records every successfully-acknowledged (HTTP 200) delivery by event id so the
load-test audit can diff produced-vs-received and count duplicates.
"""
import json
import os
import random
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAIL_RATE = float(os.getenv("FAIL_RATE", "0.5"))

_lock = threading.Lock()
_received: Counter = Counter()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/reset":
            with _lock:
                _received.clear()
            self.send_response(200)
            self.end_headers()
            return
        code = 500 if random.random() < FAIL_RATE else 200
        event_id = self.headers.get("X-HookRelay-Event-Id")
        if code == 200 and event_id is not None:
            with _lock:
                _received[event_id] += 1
        print(f"event={event_id} -> {code} {body[:200]!r}", flush=True)
        self.send_response(code)
        self.end_headers()

    def do_GET(self):
        if self.path != "/received":
            self.send_response(404)
            self.end_headers()
            return
        with _lock:
            payload = json.dumps(dict(_received)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
