"""Locust load generator for HookRelay.

Before the swarm starts it mints one customer (admin key) and creates a handful
of endpoints pointing at the in-cluster receiver. Each task then enqueues one
event against a random endpoint. The swarm stops itself after LOAD_EVENTS
requests (locust 2.32 has no total-iterations flag), with --run-time as a cap:

    locust -f load/locustfile.py --headless -u 50 -r 50 --run-time 10m \
           --host http://api:8000
"""
import os
import random
import threading
import urllib.request
import uuid

from locust import HttpUser, events, task

ADMIN_API_KEY = os.environ["ADMIN_API_KEY"]
API_HOST = os.environ.get("LOAD_API_HOST", "http://api:8000")
RECEIVER_URL = os.environ.get("LOAD_RECEIVER_URL", "http://receiver:9000")
N_ENDPOINTS = int(os.environ.get("LOAD_ENDPOINTS", "5"))
TARGET_EVENTS = int(os.environ.get("LOAD_EVENTS", "10000"))

_state: dict = {"api_key": None, "endpoint_ids": []}
_counter = {"done": 0}
_counter_lock = threading.Lock()


@events.request.add_listener
def _count_requests(name, **_kwargs):
    # Locust 2.32 has no fixed-total flag, so stop the run ourselves once
    # TARGET_EVENTS enqueue calls have completed (success or failure).
    if name != "/events":
        return
    with _counter_lock:
        _counter["done"] += 1
        reached = _counter["done"] >= TARGET_EVENTS
    if reached and _runner is not None:
        _runner.quit()


_runner = None


@events.init.add_listener
def _capture_runner(environment, **_kwargs):
    global _runner
    _runner = environment.runner


def _post(path, body, headers):
    data = body.encode()
    req = urllib.request.Request(f"{API_HOST}{path}", data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=10) as resp:
        import json
        return json.loads(resp.read())


@events.test_start.add_listener
def _provision(environment, **_kwargs):
    customer = _post(
        "/customers", '{"name": "loadtest"}', {"X-API-Key": ADMIN_API_KEY}
    )
    api_key = customer["api_key"]
    endpoint_ids = []
    for _ in range(N_ENDPOINTS):
        endpoint = _post(
            "/endpoints", f'{{"url": "{RECEIVER_URL}"}}', {"X-API-Key": api_key}
        )
        endpoint_ids.append(endpoint["id"])
    _state["api_key"] = api_key
    _state["endpoint_ids"] = endpoint_ids
    print(f"provisioned customer + {len(endpoint_ids)} endpoints", flush=True)


class EventProducer(HttpUser):
    def on_start(self):
        self.api_key = _state["api_key"]
        self.endpoint_ids = _state["endpoint_ids"]

    @task
    def enqueue(self):
        endpoint_id = random.choice(self.endpoint_ids)
        self.client.post(
            "/events",
            data=f'{{"endpoint_id": {endpoint_id}, "payload": {{"n": 1}}}}',
            headers={
                "Content-Type": "application/json",
                "X-API-Key": self.api_key,
                "Idempotency-Key": uuid.uuid4().hex,
            },
            name="/events",
        )
