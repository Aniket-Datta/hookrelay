import hmac
import json
import math
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, HttpUrl

from app import crypto, db, logging_config, metrics, queries, ratelimit

logging_config.configure()

ADMIN_API_KEY = os.environ["ADMIN_API_KEY"]
MAX_PAYLOAD_BYTES = int(os.environ.get("MAX_PAYLOAD_BYTES", str(1024 * 1024)))
METRICS_API_KEY = os.environ.get("METRICS_API_KEY") or None

_METRICS_REGISTRY = metrics.api_registry()


@asynccontextmanager
async def lifespan(_app):
    db.get_pool()
    yield
    db.close_pool()


app = FastAPI(title="HookRelay", lifespan=lifespan)


def admin_auth(x_api_key: str = Header()):
    if not hmac.compare_digest(x_api_key.encode(), ADMIN_API_KEY.encode()):
        raise HTTPException(401, "invalid admin key")


def customer_auth(x_api_key: str = Header()) -> int:
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.GET_CUSTOMER_BY_KEY_HASH,
                           (crypto.hash_key(x_api_key),)).fetchone()
    if not row:
        raise HTTPException(401, "invalid API key")
    return row["id"]


def metrics_auth(authorization: str | None = Header(default=None),
                 x_api_key: str | None = Header(default=None)):
    if METRICS_API_KEY is None:
        return
    presented = x_api_key
    if presented is None and authorization and authorization.startswith("Bearer "):
        presented = authorization[len("Bearer "):]
    if presented is None or not hmac.compare_digest(presented.encode(),
                                                     METRICS_API_KEY.encode()):
        raise HTTPException(401, "invalid metrics key")


class CustomerIn(BaseModel):
    name: str


class EndpointIn(BaseModel):
    url: HttpUrl


class EventIn(BaseModel):
    endpoint_id: int
    payload: dict


@app.get("/health")
def health():
    with db.get_pool().connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/metrics", dependencies=[Depends(metrics_auth)])
def prometheus_metrics():
    return Response(metrics.render(_METRICS_REGISTRY),
                    media_type=metrics.CONTENT_TYPE_LATEST)


@app.post("/customers", status_code=201, dependencies=[Depends(admin_auth)])
def create_customer(body: CustomerIn):
    api_key = crypto.mint_token()
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.INSERT_CUSTOMER,
                           (body.name, crypto.hash_key(api_key))).fetchone()
    return {"id": row["id"], "api_key": api_key}


@app.post("/endpoints", status_code=201)
def create_endpoint(body: EndpointIn, customer_id: int = Depends(customer_auth)):
    secret = crypto.mint_token()
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.INSERT_ENDPOINT,
                           (customer_id, str(body.url), crypto.encrypt(secret))).fetchone()
    return {"id": row["id"], "secret": secret}


@app.post("/endpoints/{endpoint_id}/rotate-secret")
def rotate_secret(endpoint_id: int, customer_id: int = Depends(customer_auth)):
    secret = crypto.mint_token()
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.ROTATE_SECRET,
                           (crypto.encrypt(secret), endpoint_id, customer_id)).fetchone()
    if not row:
        raise HTTPException(404, "endpoint not found")
    return {"id": row["id"], "secret": secret}


@app.post("/events", status_code=202)
def create_event(body: EventIn, response: Response,
                 idempotency_key: str = Header(min_length=1, max_length=200),
                 customer_id: int = Depends(customer_auth)):
    allowed, retry_after = ratelimit.allow_ingress(customer_id)
    if not allowed:
        raise HTTPException(429, "rate limit exceeded",
                            headers={"Retry-After": str(max(1, math.ceil(retry_after)))})
    payload = json.dumps(body.payload, sort_keys=True, separators=(",", ":"))
    if len(payload.encode()) > MAX_PAYLOAD_BYTES:
        raise HTTPException(413, "payload too large")
    with db.get_pool().connection() as conn:
        if not conn.execute(queries.GET_ENDPOINT_FOR_CUSTOMER,
                            (body.endpoint_id, customer_id)).fetchone():
            raise HTTPException(404, "endpoint not found")
        row = conn.execute(queries.INSERT_EVENT,
                           (body.endpoint_id, idempotency_key, payload)).fetchone()
        if row:
            return {"id": row["id"], "duplicate": False}
        old = conn.execute(queries.FIND_EVENT,
                           (body.endpoint_id, idempotency_key)).fetchone()
    if old["payload"] != payload:
        raise HTTPException(409, "idempotency key reused with a different payload")
    response.status_code = 200
    return {"id": old["id"], "duplicate": True}


def _page(rows):
    return {"items": rows, "next_after_id": rows[-1]["id"] if rows else None}


@app.get("/events")
def list_events(status: str | None = None, endpoint_id: int | None = None,
                after_id: int = 0, limit: int = Query(50, ge=1, le=200),
                customer_id: int = Depends(customer_auth)):
    params = {"customer_id": customer_id, "status": status,
              "endpoint_id": endpoint_id, "after_id": after_id, "limit": limit}
    with db.get_pool().connection() as conn:
        rows = conn.execute(queries.LIST_EVENTS, params).fetchall()
    return _page(rows)


@app.get("/events/{event_id}")
def get_event(event_id: int, customer_id: int = Depends(customer_auth)):
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.GET_EVENT, (event_id, customer_id)).fetchone()
    if not row:
        raise HTTPException(404, "event not found")
    return row


@app.get("/events/{event_id}/attempts")
def list_attempts(event_id: int, after_id: int = 0,
                  limit: int = Query(50, ge=1, le=200),
                  customer_id: int = Depends(customer_auth)):
    with db.get_pool().connection() as conn:
        if not conn.execute(queries.GET_EVENT, (event_id, customer_id)).fetchone():
            raise HTTPException(404, "event not found")
        rows = conn.execute(queries.LIST_ATTEMPTS,
                            {"event_id": event_id, "after_id": after_id,
                             "limit": limit}).fetchall()
    return _page(rows)


@app.post("/events/{event_id}/replay")
def replay(event_id: int, customer_id: int = Depends(customer_auth)):
    with db.get_pool().connection() as conn:
        row = conn.execute(queries.REPLAY, (event_id, customer_id)).fetchone()
    if not row:
        raise HTTPException(409, "only dead events can be replayed")
    return {"id": row["id"], "status": "pending"}


@app.post("/endpoints/{endpoint_id}/replay-dead")
def replay_dead(endpoint_id: int, customer_id: int = Depends(customer_auth)):
    with db.get_pool().connection() as conn:
        if not conn.execute(queries.GET_ENDPOINT_FOR_CUSTOMER,
                            (endpoint_id, customer_id)).fetchone():
            raise HTTPException(404, "endpoint not found")
        rows = conn.execute(queries.REPLAY_DEAD, (endpoint_id, customer_id)).fetchall()
    ids = [r["id"] for r in rows]
    return {"endpoint_id": endpoint_id, "replayed": len(ids), "ids": ids}
