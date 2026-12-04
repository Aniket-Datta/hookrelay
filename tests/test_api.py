"""API-level tests: auth, validation, and idempotency against a real DB."""

AUTH = {"X-API-Key": "test-key"}


def _make_endpoint(client, url="https://example.com/hook"):
    r = client.post("/endpoints", json={"url": url}, headers=AUTH)
    assert r.status_code == 201
    return r.json()["id"]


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
