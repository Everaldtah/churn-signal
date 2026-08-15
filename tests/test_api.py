"""HTTP surface, exercised through the real FastAPI app."""

import ipaddress

import pytest
from fastapi.testclient import TestClient

import alerts
import main
from conftest import NOW


@pytest.fixture()
def client(db_path, monkeypatch):
    """A TestClient bound to a throwaway database."""
    monkeypatch.setattr(main, "DB_PATH", db_path)
    monkeypatch.setattr(alerts, "DB_PATH", db_path)
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def public_dns(monkeypatch):
    monkeypatch.setattr(
        alerts, "_resolved_addresses", lambda host: [ipaddress.ip_address("93.184.216.34")]
    )


def _event_body(customer_id="acme", event_type="login", when=None, **metadata):
    return {
        "customer_id": customer_id,
        "event_type": event_type,
        "timestamp": (when or NOW).isoformat(),
        "metadata": metadata,
    }


class TestHealth:
    def test_returns_ok(self, client):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


class TestPostEvent:
    def test_accepts_a_valid_event(self, client):
        response = client.post("/events", json=_event_body())
        assert response.status_code == 201
        body = response.json()
        assert body["customer_id"] == "acme"
        assert body["event_id"] > 0
        assert body["alerts_queued"] == 0

    @pytest.mark.parametrize(
        "body",
        [
            {"event_type": "login", "timestamp": "2026-01-31T12:00:00Z"},  # no customer_id
            {"customer_id": "acme", "timestamp": "2026-01-31T12:00:00Z"},  # no event_type
            {"customer_id": "acme", "event_type": "login"},  # no timestamp
            {"customer_id": " ", "event_type": "login", "timestamp": "2026-01-31T12:00:00Z"},
            {"customer_id": "acme", "event_type": "login", "timestamp": "not-a-date"},
        ],
    )
    def test_rejects_malformed_events(self, client, body):
        assert client.post("/events", json=body).status_code == 422


class TestBatchIngest:
    def test_reports_a_per_customer_summary(self, client):
        response = client.post(
            "/events/batch",
            json=[_event_body("a"), _event_body("b", "report"), _event_body("a", "export")],
        )
        assert response.status_code == 201
        body = response.json()
        assert body["inserted"] == 3
        assert body["failed"] == 0
        assert set(body["customers_updated"]) == {"a", "b"}

    def test_empty_batch_is_accepted(self, client):
        response = client.post("/events/batch", json=[])
        assert response.status_code == 201
        assert response.json()["inserted"] == 0

    def test_one_bad_row_rejects_the_whole_request(self, client):
        """Validation happens before any write, so a batch is all-or-nothing."""
        response = client.post("/events/batch", json=[_event_body("a"), {"customer_id": "b"}])
        assert response.status_code == 422
        assert client.get("/customers/a/score").status_code == 404


class TestScoreEndpoint:
    def test_unknown_customer_is_404(self, client):
        assert client.get("/customers/ghost/score").status_code == 404

    def test_returns_score_and_breakdown(self, client):
        client.post("/events", json=_event_body())
        body = client.get("/customers/acme/score").json()

        assert body["customer_id"] == "acme"
        assert 0.0 <= body["score"] <= 100.0
        assert body["risk_level"] in {"low", "medium", "high", "critical"}
        assert len(body["breakdown"]) == 4


class TestAtRiskEndpoint:
    def test_defaults_to_a_threshold_of_seventy(self, client):
        body = client.get("/customers/at-risk").json()
        assert body["threshold"] == 70.0
        assert body["customers"] == []

    @pytest.mark.parametrize("threshold", [-1, 101, "high"])
    def test_rejects_out_of_range_thresholds(self, client, threshold):
        assert client.get("/customers/at-risk", params={"threshold": threshold}).status_code == 422

    def test_surfaces_a_stale_account(self, client):
        # An account with a single old feature event and no login at all.
        client.post("/events", json=_event_body("stale", "report", NOW.replace(year=2025)))
        body = client.get("/customers/at-risk", params={"threshold": 50}).json()
        assert body["count"] == 1
        assert body["customers"][0]["customer_id"] == "stale"


class TestTimelineEndpoint:
    def test_unknown_customer_is_404(self, client):
        assert client.get("/customers/ghost/timeline").status_code == 404

    def test_returns_events_most_recent_first(self, client):
        client.post("/events", json=_event_body("acme", "login", NOW.replace(day=1)))
        client.post("/events", json=_event_body("acme", "report", NOW))

        body = client.get("/customers/acme/timeline").json()
        assert body["count"] == 2
        assert body["events"][0]["event_type"] == "report"

    @pytest.mark.parametrize("limit", [0, 1001])
    def test_rejects_out_of_range_limits(self, client, limit):
        assert client.get("/customers/acme/timeline", params={"limit": limit}).status_code == 422

    def test_metadata_survives_the_round_trip(self, client):
        client.post("/events", json=_event_body("acme", "report", rows=42))
        assert client.get("/customers/acme/timeline").json()["events"][0]["metadata"] == {"rows": 42}


class TestAlertConfiguration:
    def test_registers_a_public_webhook(self, client, public_dns):
        response = client.post(
            "/alerts/configure",
            json={"webhook_url": "https://hooks.example.com/churn", "threshold": 80},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["threshold"] == 80
        assert body["active"] is True

    def test_internal_webhook_target_is_refused(self, client):
        """A caller must not be able to point the API at its own network."""
        response = client.post(
            "/alerts/configure", json={"webhook_url": "http://169.254.169.254/latest/meta-data/"}
        )
        assert response.status_code == 422

    @pytest.mark.parametrize("threshold", [-5, 150])
    def test_rejects_out_of_range_threshold(self, client, public_dns, threshold):
        response = client.post(
            "/alerts/configure",
            json={"webhook_url": "https://hooks.example.com/churn", "threshold": threshold},
        )
        assert response.status_code == 422

    def test_defaults_to_the_configured_threshold(self, client, public_dns):
        response = client.post(
            "/alerts/configure", json={"webhook_url": "https://hooks.example.com/churn"}
        )
        assert response.json()["threshold"] == main.DEFAULT_ALERT_THRESHOLD

    def test_configs_are_listed(self, client, public_dns):
        client.post("/alerts/configure", json={"webhook_url": "https://hooks.example.com/churn"})
        body = client.get("/alerts/configs").json()
        assert body["count"] == 1
        assert body["configs"][0]["webhook_url"] == "https://hooks.example.com/churn"


class _FakeClient:
    calls = []

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, content=None, headers=None):
        _FakeClient.calls.append(url)

        class _R:
            status_code = 200
            text = "ok"
            is_success = True

        return _R()


class TestAlertDelivery:
    def test_ingest_queues_a_webhook_when_the_score_crosses(
        self, client, public_dns, monkeypatch
    ):
        _FakeClient.calls = []
        monkeypatch.setattr(alerts.httpx, "Client", _FakeClient)

        client.post("/alerts/configure", json={"webhook_url": "https://hooks.example.com/churn"})
        # A lone ancient feature event with no login scores well above 70.
        response = client.post("/events", json=_event_body("stale", "report", NOW.replace(year=2025)))

        assert response.status_code == 201
        assert response.json()["alerts_queued"] == 1
        # Background delivery runs once the response has been returned.
        assert _FakeClient.calls == ["https://hooks.example.com/churn"]

    def test_ingest_still_succeeds_when_the_receiver_is_down(
        self, client, public_dns, monkeypatch
    ):
        """A dead customer webhook must not turn into an ingest outage."""

        class _Dead(_FakeClient):
            def post(self, *a, **kw):
                raise ConnectionError("down")

        monkeypatch.setattr(alerts.httpx, "Client", _Dead)

        client.post("/alerts/configure", json={"webhook_url": "https://hooks.example.com/churn"})
        response = client.post("/events", json=_event_body("stale", "report", NOW.replace(year=2025)))

        assert response.status_code == 201
