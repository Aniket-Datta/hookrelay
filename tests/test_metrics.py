import app.api as api


def test_metrics_open_when_no_key_configured(client, rds):
    assert api.METRICS_API_KEY is None
    resp = client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text
    assert "hookrelay_events" in body
    assert "hookrelay_oldest_pending_age_seconds" in body
    assert "hookrelay_open_circuits" in body


def test_metrics_requires_key_when_configured(client, rds, monkeypatch):
    monkeypatch.setattr(api, "METRICS_API_KEY", "secret")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-API-Key": "wrong"}).status_code == 401


def test_metrics_accepts_x_api_key(client, rds, monkeypatch):
    monkeypatch.setattr(api, "METRICS_API_KEY", "secret")
    resp = client.get("/metrics", headers={"X-API-Key": "secret"})
    assert resp.status_code == 200
    assert "hookrelay_events" in resp.text


def test_metrics_accepts_bearer_token(client, rds, monkeypatch):
    monkeypatch.setattr(api, "METRICS_API_KEY", "secret")
    resp = client.get("/metrics", headers={"Authorization": "Bearer secret"})
    assert resp.status_code == 200
    assert "hookrelay_events" in resp.text
