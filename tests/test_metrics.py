def test_metrics_endpoint_is_unauthenticated_and_exposes_gauges(client, rds):
    resp = client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text
    assert "hookrelay_events" in body
    assert "hookrelay_oldest_pending_age_seconds" in body
    assert "hookrelay_open_circuits" in body
