"""Structured JSON logging for the API and worker.

Every record becomes one JSON object per line (ts, level, logger, msg) plus any
structured fields passed via ``logging``'s ``extra=`` (event_id, attempt_no,
endpoint_id, customer_id, status, duration_ms, reason, ...). JSON lines are
trivial for Loki/Promtail or ``jq`` to parse, unlike free-form printf logs.
"""

import json
import logging
import time

# LogRecord's built-in attributes; anything else on the record came from extra=.
_RESERVED = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure() -> None:
    """Install the JSON formatter on the root logger (idempotent)."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
