"""Prometheus metrics for the worker and the API.

The worker owns cumulative counters/histograms it increments as it delivers
(ATTEMPTS, POSTPONES, DELIVERY_DURATION_MS) and exposes them on its own HTTP
port. The API exposes point-in-time gauges (queue depth, oldest-pending age,
open circuits) computed at scrape time straight from Postgres and Redis, so
they never drift from the source of truth.
"""

import logging

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily

from app import db, queries, redis_client

log = logging.getLogger("metrics")

# Worker-owned cumulative metrics (default global registry).
ATTEMPTS = Counter("hookrelay_attempts_total", "Delivery attempts by outcome",
                   ["outcome"])
POSTPONES = Counter("hookrelay_postpones_total", "Events postponed by reason",
                    ["reason"])
DELIVERY_DURATION_MS = Histogram(
    "hookrelay_delivery_duration_ms", "HTTP delivery attempt duration (ms)",
    buckets=(5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000))

_ALL_STATUSES = ("pending", "delivering", "delivered", "dead")

__all__ = ["ATTEMPTS", "POSTPONES", "DELIVERY_DURATION_MS", "CONTENT_TYPE_LATEST",
           "start_worker_server", "api_registry", "render"]


def start_worker_server(port: int) -> None:
    start_http_server(port)


def _open_circuits() -> int:
    """Count endpoints whose breaker is currently open (fail-safe to 0)."""
    try:
        client = redis_client.get_client()
        return sum(1 for key in client.scan_iter("cb:*")
                   if client.hget(key, "state") == "open")
    except Exception as exc:  # Redis down must never break a scrape.
        redis_client.warn_down(exc)
        return 0


class QueueCollector:
    def collect(self):
        counts = {status: 0 for status in _ALL_STATUSES}
        age = 0.0
        with db.get_pool().connection() as conn:
            for row in conn.execute(queries.COUNT_EVENTS_BY_STATUS).fetchall():
                counts[row["status"]] = row["n"]
            row = conn.execute(queries.OLDEST_PENDING_AGE).fetchone()
            if row and row["age"] is not None:
                age = float(row["age"])

        events = GaugeMetricFamily("hookrelay_events", "Events in the queue by status",
                                   labels=["status"])
        for status in _ALL_STATUSES:
            events.add_metric([status], counts[status])
        yield events

        oldest = GaugeMetricFamily("hookrelay_oldest_pending_age_seconds",
                                   "Age of the oldest undelivered event (seconds)")
        oldest.add_metric([], age)
        yield oldest

        circuits = GaugeMetricFamily("hookrelay_open_circuits",
                                     "Endpoints with an open circuit breaker")
        circuits.add_metric([], _open_circuits())
        yield circuits


def api_registry() -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(QueueCollector())
    return registry


def render(registry: CollectorRegistry) -> bytes:
    return generate_latest(registry)
