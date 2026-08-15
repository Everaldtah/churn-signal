"""Webhook configuration, the SSRF guard, and signed dispatch."""

import hashlib
import hmac
import ipaddress
import json

import pytest

import alerts
from alerts import (
    UnsafeWebhookURL,
    _sign_payload,
    add_alert_config,
    assert_safe_webhook_url,
    dispatch_alert,
    fire_alerts_for_score,
    get_active_configs,
    list_alert_configs,
    select_matching_configs,
)
from ingestion import get_connection


@pytest.fixture()
def public_dns(monkeypatch):
    """Pretend every hostname resolves to a public address, so the guard's
    behaviour is tested without depending on real DNS in CI."""
    monkeypatch.setattr(
        alerts, "_resolved_addresses", lambda host: [ipaddress.ip_address("93.184.216.34")]
    )


def _score(customer_id="acme", score=88.0):
    return {
        "customer_id": customer_id,
        "score": score,
        "risk_level": "critical",
        "breakdown": {},
        "computed_at": "2026-01-31T12:00:00+00:00",
    }


class TestSsrfGuard:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/hook",
            "http://localhost/hook",
            "http://169.254.169.254/latest/meta-data/",  # cloud metadata service
            "http://10.0.0.5/hook",
            "http://192.168.1.20/hook",
            "http://0.0.0.0/hook",
        ],
    )
    def test_rejects_targets_inside_our_own_infrastructure(self, url):
        with pytest.raises(UnsafeWebhookURL):
            assert_safe_webhook_url(url)

    @pytest.mark.parametrize("url", ["ftp://example.com/hook", "file:///etc/passwd", "//example.com"])
    def test_rejects_non_http_schemes(self, url):
        with pytest.raises(UnsafeWebhookURL):
            assert_safe_webhook_url(url)

    def test_rejects_url_without_hostname(self):
        with pytest.raises(UnsafeWebhookURL):
            assert_safe_webhook_url("http:///hook")

    def test_allows_public_targets(self, public_dns):
        assert_safe_webhook_url("https://hooks.example.com/churn")

    def test_escape_hatch_permits_private_targets(self, monkeypatch):
        monkeypatch.setattr(alerts, "ALLOW_PRIVATE_WEBHOOKS", True)
        assert_safe_webhook_url("http://127.0.0.1/hook")


class TestAlertConfigs:
    def test_rejects_out_of_range_threshold(self, db_path, public_dns):
        for bad in (-1.0, 101.0):
            with pytest.raises(ValueError):
                add_alert_config("https://hooks.example.com/x", threshold=bad, db_path=db_path)

    def test_unsafe_url_is_rejected_at_registration(self, db_path):
        with pytest.raises(UnsafeWebhookURL):
            add_alert_config("http://127.0.0.1/hook", db_path=db_path)

    def test_saved_config_is_active_and_listed(self, db_path, public_dns):
        config_id = add_alert_config(
            "https://hooks.example.com/x", threshold=55.0, secret="s3cret", db_path=db_path
        )
        assert config_id > 0

        listed = list_alert_configs(db_path=db_path)
        assert len(listed) == 1
        assert listed[0]["threshold"] == 55.0
        assert listed[0]["active"] == 1

    def test_listing_does_not_leak_the_signing_secret(self, db_path, public_dns):
        add_alert_config("https://hooks.example.com/x", secret="s3cret", db_path=db_path)
        assert "secret" not in list_alert_configs(db_path=db_path)[0]

    def test_inactive_configs_are_excluded_from_dispatch(self, db_path, public_dns):
        add_alert_config("https://hooks.example.com/x", db_path=db_path)
        with get_connection(db_path) as conn:
            conn.execute("UPDATE alert_configs SET active = 0")
        assert get_active_configs(db_path=db_path) == []


class TestThresholdMatching:
    def test_only_configs_the_score_crosses_are_selected(self, db_path, public_dns):
        add_alert_config("https://a.example.com/x", threshold=50.0, db_path=db_path)
        add_alert_config("https://b.example.com/x", threshold=95.0, db_path=db_path)

        matched = select_matching_configs(_score(score=88.0), db_path=db_path)
        assert [c["threshold"] for c in matched] == [50.0]

    def test_score_exactly_on_the_threshold_fires(self, db_path, public_dns):
        add_alert_config("https://a.example.com/x", threshold=70.0, db_path=db_path)
        assert len(select_matching_configs(_score(score=70.0), db_path=db_path)) == 1


class TestSignature:
    def test_signature_is_hmac_sha256_of_the_exact_body(self):
        body = b'{"event":"churn_risk_alert"}'
        expected = hmac.new(b"topsecret", body, hashlib.sha256).hexdigest()
        assert _sign_payload(body, "topsecret") == expected

    def test_different_secrets_produce_different_signatures(self):
        body = b"{}"
        assert _sign_payload(body, "a") != _sign_payload(body, "b")


class _FakeResponse:
    def __init__(self, status_code=200, text="ok"):
        self.status_code = status_code
        self.text = text

    @property
    def is_success(self):
        return 200 <= self.status_code < 300


class _FakeClient:
    """Stands in for httpx.Client so dispatch is tested without network I/O."""

    calls = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, content=None, headers=None):
        _FakeClient.calls.append({"url": url, "content": content, "headers": headers})
        return _FakeResponse()


@pytest.fixture()
def fake_http(monkeypatch):
    _FakeClient.calls = []
    monkeypatch.setattr(alerts.httpx, "Client", _FakeClient)
    return _FakeClient


class TestDispatch:
    def test_posts_signed_payload_and_records_history(self, db_path, public_dns, fake_http):
        add_alert_config(
            "https://hooks.example.com/x", threshold=70.0, secret="s3cret", db_path=db_path
        )
        config = get_active_configs(db_path=db_path)[0]

        result = dispatch_alert(_score(), config, db_path=db_path)

        assert result["success"] is True
        assert result["status_code"] == 200

        sent = fake_http.calls[0]
        payload = json.loads(sent["content"])
        assert payload["event"] == "churn_risk_alert"
        assert payload["customer_id"] == "acme"
        assert payload["threshold"] == 70.0
        # The signature must cover the bytes actually transmitted.
        assert sent["headers"]["X-Churn-Signal-Signature"] == _sign_payload(
            sent["content"], "s3cret"
        )

        with get_connection(db_path) as conn:
            history = conn.execute("SELECT * FROM alert_history").fetchall()
        assert len(history) == 1
        assert history[0]["status_code"] == 200

    def test_target_is_revalidated_at_send_time(self, db_path, public_dns, fake_http):
        """DNS answers can change between registration and delivery — rebinding
        must not turn a registered public URL into an internal POST."""
        add_alert_config("https://hooks.example.com/x", db_path=db_path)
        config = get_active_configs(db_path=db_path)[0]

        import ipaddress as _ip

        alerts._resolved_addresses = lambda host: [_ip.ip_address("127.0.0.1")]
        try:
            result = dispatch_alert(_score(), config, db_path=db_path)
        finally:
            alerts._resolved_addresses = lambda host: [_ip.ip_address("93.184.216.34")]

        assert result["success"] is False
        assert fake_http.calls == []

    def test_transport_failure_is_captured_not_raised(self, db_path, public_dns, monkeypatch):
        add_alert_config("https://hooks.example.com/x", db_path=db_path)
        config = get_active_configs(db_path=db_path)[0]

        class _Boom(_FakeClient):
            def post(self, *a, **kw):
                raise ConnectionError("receiver is down")

        monkeypatch.setattr(alerts.httpx, "Client", _Boom)

        result = dispatch_alert(_score(), config, db_path=db_path)

        assert result["success"] is False
        assert "receiver is down" in result["error"]

        with get_connection(db_path) as conn:
            history = conn.execute("SELECT * FROM alert_history").fetchall()
        assert len(history) == 1  # failures are still auditable

    def test_fire_alerts_returns_one_result_per_matching_config(
        self, db_path, public_dns, fake_http
    ):
        add_alert_config("https://a.example.com/x", threshold=50.0, db_path=db_path)
        add_alert_config("https://b.example.com/x", threshold=60.0, db_path=db_path)
        add_alert_config("https://c.example.com/x", threshold=99.0, db_path=db_path)

        results = fire_alerts_for_score(_score(score=88.0), db_path=db_path)

        assert len(results) == 2
        assert all(r["webhook_url"] for r in results)
