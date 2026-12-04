import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, HttpUrl

from app import db, queries

API_KEY = os.environ["API_KEY"]


@asynccontextmanager
async def lifespan(_app):
    db.init_schema()
    yield


app = FastAPI(title="HookRelay", lifespan=lifespan)


def auth(x_api_key: str = Header()):
    if not hmac.compare_digest(x_api_key.encode(), API_KEY.encode()):
        raise HTTPException(401, "invalid API key")


class EndpointIn(BaseModel):
    url: HttpUrl


class EventIn(BaseModel):
    endpoint_id: int
    payload: dict


@app.get("/health")
def health():
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.post("/endpoints", status_code=201, dependencies=[Depends(auth)])
def create_endpoint(body: EndpointIn):
    secret = secrets.token_hex(32)
    with db.connect() as conn:
        row = conn.execute(queries.INSERT_ENDPOINT, (str(body.url), secret)).fetchone()
    return {"id": row["id"], "secret": secret}


@app.post("/events", status_code=202, dependencies=[Depends(auth)])
def create_event(body: EventIn, response: Response,
                 idempotency_key: str = Header(min_length=1, max_length=200)):
    payload = json.dumps(body.payload, sort_keys=True, separators=(",", ":"))
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM endpoints WHERE id = %s",
                            (body.endpoint_id,)).fetchone():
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


@app.get("/events", dependencies=[Depends(auth)])
def list_events(status: str | None = None, endpoint_id: int | None = None,
                after_id: int = 0, limit: int = Query(50, ge=1, le=200)):
    params = {"status": status, "endpoint_id": endpoint_id,
              "after_id": after_id, "limit": limit}
    with db.connect() as conn:
        rows = conn.execute(queries.LIST_EVENTS, params).fetchall()
    return _page(rows)


@app.get("/events/{event_id}", dependencies=[Depends(auth)])
def get_event(event_id: int):
    with db.connect() as conn:
        row = conn.execute(queries.GET_EVENT, (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "event not found")
    return row


@app.get("/events/{event_id}/attempts", dependencies=[Depends(auth)])
def list_attempts(event_id: int, after_id: int = 0,
                  limit: int = Query(50, ge=1, le=200)):
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM events WHERE id = %s",
                            (event_id,)).fetchone():
            raise HTTPException(404, "event not found")
        rows = conn.execute(queries.LIST_ATTEMPTS,
                            {"event_id": event_id, "after_id": after_id,
                             "limit": limit}).fetchall()
    return _page(rows)


@app.post("/events/{event_id}/replay", dependencies=[Depends(auth)])
def replay(event_id: int):
    with db.connect() as conn:
        row = conn.execute(queries.REPLAY, (event_id,)).fetchone()
    if not row:
        raise HTTPException(409, "only dead events can be replayed")
    return {"id": row["id"], "status": "pending"}


@app.post("/endpoints/{endpoint_id}/replay-dead", dependencies=[Depends(auth)])
def replay_dead(endpoint_id: int):
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM endpoints WHERE id = %s",
                            (endpoint_id,)).fetchone():
            raise HTTPException(404, "endpoint not found")
        rows = conn.execute(queries.REPLAY_DEAD, (endpoint_id,)).fetchall()
    ids = [r["id"] for r in rows]
    return {"endpoint_id": endpoint_id, "replayed": len(ids), "ids": ids}
