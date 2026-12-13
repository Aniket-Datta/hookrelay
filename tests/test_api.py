"""API-level tests: auth, validation, idempotency, history, listing, isolation."""
from app import db


def _make_endpoint(client, auth, url="https://example.com/hook"):
    r = client.post("/endpoints", json={"url": url}, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _make_event(client, auth, endpoint_id, key, payload=None):
    r = client.post("/events",
                    json={"endpoint_id": endpoint_id, "payload": payload or {"a": 1}},
                    headers={**auth, "Idempotency-Key": key})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def _mark_dead(event_id):
    with db.connect() as conn:
        conn.execute("UPDATE events SET status = 'dead' WHERE id = %s", (event_id,))


def test_bad_api_key_is_rejected(client):
    r = client.post("/endpoints", json={"url": "https://example.com/hook"},
                    headers={"X-API-Key": "wrong"})
    assert r.status_code == 401


def test_missing_api_key_is_rejected(client):
    # The X-API-Key header has no default, so FastAPI rejects a missing one (422).
    r = client.post("/endpoints", json={"url": "https://example.com/hook"})
    assert r.status_code == 422


def test_create_customer_requires_admin_key(client):
    assert client.post("/customers", json={"name": "x"},
                       headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/customers", json={"name": "x"}).status_code == 422


def test_bad_body_is_unprocessable(client, auth):
    _make_endpoint(client, auth)
    r = client.post("/events",
                    json={"endpoint_id": "not-an-int", "payload": {}},
                    headers={**auth, "Idempotency-Key": "k1"})
    assert r.status_code == 422


def test_unknown_endpoint_is_not_found(client, auth):
    r = client.post("/events",
                    json={"endpoint_id": 9999, "payload": {"a": 1}},
                    headers={**auth, "Idempotency-Key": "k1"})
    assert r.status_code == 404


def test_event_create_is_accepted(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    r = client.post("/events",
                    json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
                    headers={**auth, "Idempotency-Key": "k1"})
    assert r.status_code == 202
    assert r.json()["duplicate"] is False


def test_idempotent_replay_returns_same_event(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    headers = {**auth, "Idempotency-Key": "same-key"}
    body = {"endpoint_id": endpoint_id, "payload": {"a": 1}}

    first = client.post("/events", json=body, headers=headers)
    second = client.post("/events", json=body, headers=headers)

    assert first.status_code == 202 and first.json()["duplicate"] is False
    assert second.status_code == 200 and second.json()["duplicate"] is True
    assert first.json()["id"] == second.json()["id"]


def test_same_key_different_payload_conflicts(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    headers = {**auth, "Idempotency-Key": "same-key"}

    client.post("/events", json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
                headers=headers)
    clash = client.post("/events",
                        json={"endpoint_id": endpoint_id, "payload": {"a": 2}},
                        headers=headers)

    assert clash.status_code == 409


def test_ingress_rate_limit_returns_429(client, auth, rds, monkeypatch):
    from app import ratelimit

    monkeypatch.setattr(ratelimit, "INGRESS_RATE", 1)
    monkeypatch.setattr(ratelimit, "INGRESS_BURST", 2)
    endpoint_id = _make_endpoint(client, auth)

    def post(key):
        return client.post(
            "/events",
            json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
            headers={**auth, "Idempotency-Key": key},
        )

    assert post("i1").status_code == 202
    assert post("i2").status_code == 202
    throttled = post("i3")
    assert throttled.status_code == 429
    assert throttled.headers.get("Retry-After")


def test_payload_too_large_is_rejected(client, auth, monkeypatch):
    import app.api as api

    monkeypatch.setattr(api, "MAX_PAYLOAD_BYTES", 10)
    endpoint_id = _make_endpoint(client, auth)
    r = client.post("/events",
                    json={"endpoint_id": endpoint_id, "payload": {"a": "x" * 64}},
                    headers={**auth, "Idempotency-Key": "big"})
    assert r.status_code == 413


def test_attempts_list_404_for_unknown_event(client, auth):
    r = client.get("/events/9999/attempts", headers=auth)
    assert r.status_code == 404


def test_attempts_list_empty_for_new_event(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    event_id = _make_event(client, auth, endpoint_id, "k1")
    r = client.get(f"/events/{event_id}/attempts", headers=auth)
    assert r.status_code == 200
    assert r.json() == {"items": [], "next_after_id": None}


def test_events_list_filters_by_endpoint(client, auth):
    ep_a = _make_endpoint(client, auth, "https://a.example.com")
    ep_b = _make_endpoint(client, auth, "https://b.example.com")
    _make_event(client, auth, ep_a, "a1")
    _make_event(client, auth, ep_b, "b1")

    r = client.get("/events", params={"endpoint_id": ep_a}, headers=auth)
    items = r.json()["items"]
    assert r.status_code == 200
    assert [e["endpoint_id"] for e in items] == [ep_a]


def test_events_list_keyset_pagination(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    ids = [_make_event(client, auth, endpoint_id, f"k{i}") for i in range(3)]

    first = client.get("/events", params={"limit": 2}, headers=auth).json()
    assert [e["id"] for e in first["items"]] == ids[:2]
    assert first["next_after_id"] == ids[1]

    second = client.get("/events",
                        params={"limit": 2, "after_id": first["next_after_id"]},
                        headers=auth).json()
    assert [e["id"] for e in second["items"]] == ids[2:]


def test_replay_dead_404_for_unknown_endpoint(client, auth):
    r = client.post("/endpoints/9999/replay-dead", headers=auth)
    assert r.status_code == 404


def test_replay_dead_requeues_all_dead_events(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    dead_ids = [_make_event(client, auth, endpoint_id, f"d{i}") for i in range(2)]
    live_id = _make_event(client, auth, endpoint_id, "live")
    for event_id in dead_ids:
        _mark_dead(event_id)

    r = client.post(f"/endpoints/{endpoint_id}/replay-dead", headers=auth)
    body = r.json()
    assert r.status_code == 200
    assert body["replayed"] == 2
    assert sorted(body["ids"]) == sorted(dead_ids)

    dead_now = client.get("/events", params={"status": "dead"}, headers=auth).json()
    assert dead_now["items"] == []
    assert client.get(f"/events/{live_id}", headers=auth).json()["status"] == "pending"


def test_rotate_secret_returns_new_secret(client, auth):
    endpoint_id = _make_endpoint(client, auth)
    r = client.post(f"/endpoints/{endpoint_id}/rotate-secret", headers=auth)
    assert r.status_code == 200
    assert r.json()["id"] == endpoint_id
    assert r.json()["secret"]


def test_rotate_secret_404_for_unknown_endpoint(client, auth):
    r = client.post("/endpoints/9999/rotate-secret", headers=auth)
    assert r.status_code == 404


def test_cross_customer_access_is_denied(client, auth, auth2):
    endpoint_id = _make_endpoint(client, auth)
    event_id = _make_event(client, auth, endpoint_id, "x1")
    _mark_dead(event_id)

    assert client.get(f"/events/{event_id}", headers=auth2).status_code == 404
    assert client.get(f"/events/{event_id}/attempts", headers=auth2).status_code == 404
    # The event is dead, so its owner could replay it; customer B still cannot.
    assert client.post(f"/events/{event_id}/replay", headers=auth2).status_code == 409
    posted = client.post("/events",
                         json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
                         headers={**auth2, "Idempotency-Key": "x"})
    assert posted.status_code == 404
    assert client.post(f"/endpoints/{endpoint_id}/replay-dead",
                       headers=auth2).status_code == 404
    assert client.post(f"/endpoints/{endpoint_id}/rotate-secret",
                       headers=auth2).status_code == 404
