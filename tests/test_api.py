"""API-level tests: auth, validation, idempotency, history, and listing."""
from app import db

AUTH = {"X-API-Key": "test-key"}


def _make_endpoint(client, url="https://example.com/hook"):
    r = client.post("/endpoints", json={"url": url}, headers=AUTH)
    assert r.status_code == 201
    return r.json()["id"]


def _make_event(client, endpoint_id, key, payload=None):
    r = client.post("/events",
                    json={"endpoint_id": endpoint_id, "payload": payload or {"a": 1}},
                    headers={**AUTH, "Idempotency-Key": key})
    assert r.status_code == 202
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


def test_bad_body_is_unprocessable(client):
    endpoint_id = _make_endpoint(client)
    r = client.post("/events",
                    json={"endpoint_id": "not-an-int", "payload": {}},
                    headers={**AUTH, "Idempotency-Key": "k1"})
    assert r.status_code == 422


def test_unknown_endpoint_is_not_found(client):
    r = client.post("/events",
                    json={"endpoint_id": 9999, "payload": {"a": 1}},
                    headers={**AUTH, "Idempotency-Key": "k1"})
    assert r.status_code == 404


def test_event_create_is_accepted(client):
    endpoint_id = _make_endpoint(client)
    r = client.post("/events",
                    json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
                    headers={**AUTH, "Idempotency-Key": "k1"})
    assert r.status_code == 202
    assert r.json()["duplicate"] is False


def test_idempotent_replay_returns_same_event(client):
    endpoint_id = _make_endpoint(client)
    headers = {**AUTH, "Idempotency-Key": "same-key"}
    body = {"endpoint_id": endpoint_id, "payload": {"a": 1}}

    first = client.post("/events", json=body, headers=headers)
    second = client.post("/events", json=body, headers=headers)

    assert first.status_code == 202 and first.json()["duplicate"] is False
    assert second.status_code == 200 and second.json()["duplicate"] is True
    assert first.json()["id"] == second.json()["id"]


def test_same_key_different_payload_conflicts(client):
    endpoint_id = _make_endpoint(client)
    headers = {**AUTH, "Idempotency-Key": "same-key"}

    client.post("/events", json={"endpoint_id": endpoint_id, "payload": {"a": 1}},
                headers=headers)
    clash = client.post("/events",
                        json={"endpoint_id": endpoint_id, "payload": {"a": 2}},
                        headers=headers)

    assert clash.status_code == 409


def test_attempts_list_404_for_unknown_event(client):
    r = client.get("/events/9999/attempts", headers=AUTH)
    assert r.status_code == 404


def test_attempts_list_empty_for_new_event(client):
    endpoint_id = _make_endpoint(client)
    event_id = _make_event(client, endpoint_id, "k1")
    r = client.get(f"/events/{event_id}/attempts", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"items": [], "next_after_id": None}


def test_events_list_filters_by_endpoint(client):
    ep_a = _make_endpoint(client, "https://a.example.com")
    ep_b = _make_endpoint(client, "https://b.example.com")
    _make_event(client, ep_a, "a1")
    _make_event(client, ep_b, "b1")

    r = client.get("/events", params={"endpoint_id": ep_a}, headers=AUTH)
    items = r.json()["items"]
    assert r.status_code == 200
    assert [e["endpoint_id"] for e in items] == [ep_a]


def test_events_list_keyset_pagination(client):
    endpoint_id = _make_endpoint(client)
    ids = [_make_event(client, endpoint_id, f"k{i}") for i in range(3)]

    first = client.get("/events", params={"limit": 2}, headers=AUTH).json()
    assert [e["id"] for e in first["items"]] == ids[:2]
    assert first["next_after_id"] == ids[1]

    second = client.get("/events",
                        params={"limit": 2, "after_id": first["next_after_id"]},
                        headers=AUTH).json()
    assert [e["id"] for e in second["items"]] == ids[2:]


def test_replay_dead_404_for_unknown_endpoint(client):
    r = client.post("/endpoints/9999/replay-dead", headers=AUTH)
    assert r.status_code == 404


def test_replay_dead_requeues_all_dead_events(client):
    endpoint_id = _make_endpoint(client)
    dead_ids = [_make_event(client, endpoint_id, f"d{i}") for i in range(2)]
    live_id = _make_event(client, endpoint_id, "live")
    for event_id in dead_ids:
        _mark_dead(event_id)

    r = client.post(f"/endpoints/{endpoint_id}/replay-dead", headers=AUTH)
    body = r.json()
    assert r.status_code == 200
    assert body["replayed"] == 2
    assert sorted(body["ids"]) == sorted(dead_ids)

    dead_now = client.get("/events", params={"status": "dead"}, headers=AUTH).json()
    assert dead_now["items"] == []
    assert client.get(f"/events/{live_id}", headers=AUTH).json()["status"] == "pending"
