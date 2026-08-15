"""Event ingestion and the customer_stats aggregate."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from conftest import NOW, _event
from ingestion import (
    UsageEvent,
    get_connection,
    get_event_timeline,
    ingest_event,
    ingest_events_batch,
    list_all_customer_ids,
)


class TestUsageEventValidation:
    def test_rejects_blank_customer_id(self):
        with pytest.raises(ValidationError):
            UsageEvent(customer_id="   ", event_type="login", timestamp=NOW.isoformat())

    def test_rejects_blank_event_type(self):
        with pytest.raises(ValidationError):
            UsageEvent(customer_id="acme", event_type="  ", timestamp=NOW.isoformat())

    def test_rejects_unparseable_timestamp(self):
        with pytest.raises(ValidationError):
            UsageEvent(customer_id="acme", event_type="login", timestamp="last tuesday")

    def test_event_type_is_lowercased_and_trimmed(self):
        ev = UsageEvent(customer_id="acme", event_type="  LogIn ", timestamp=NOW.isoformat())
        assert ev.event_type == "login"

    def test_accepts_zulu_suffix(self):
        ev = UsageEvent(customer_id="acme", event_type="login", timestamp="2026-01-31T12:00:00Z")
        assert ev.timestamp.endswith("Z")


class TestIngestEvent:
    def test_returns_row_id_and_persists(self, db_path):
        event_id = ingest_event(_event("acme", "login", NOW), db_path=db_path)
        assert event_id > 0

        timeline = get_event_timeline("acme", db_path=db_path)
        assert len(timeline) == 1
        assert timeline[0]["event_type"] == "login"

    def test_offset_timestamps_are_normalised_to_utc(self, db_path):
        ingest_event(
            UsageEvent(
                customer_id="acme",
                event_type="login",
                timestamp="2026-01-31T12:00:00+02:00",
            ),
            db_path=db_path,
        )
        stored = get_event_timeline("acme", db_path=db_path)[0]["timestamp"]
        # 12:00 in +02:00 is 10:00 UTC.
        assert "10:00:00" in stored
        assert stored.endswith("+00:00")

    def test_metadata_round_trips(self, db_path):
        ingest_event(
            UsageEvent(
                customer_id="acme",
                event_type="report",
                timestamp=NOW.isoformat(),
                metadata={"rows": 42, "name": "Q1"},
            ),
            db_path=db_path,
        )
        assert get_event_timeline("acme", db_path=db_path)[0]["metadata"] == {
            "rows": 42,
            "name": "Q1",
        }


class TestCustomerStats:
    def test_login_and_support_tickets_do_not_count_as_features(self, db_path):
        """An account that only logs in and complains must not look like a
        two-feature power user."""
        ingest_events_batch(
            [
                _event("acme", "login", NOW),
                _event("acme", "logout", NOW),
                _event("acme", "support_ticket", NOW),
            ],
            db_path=db_path,
        )

        with get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT distinct_features, support_tickets FROM customer_stats WHERE customer_id = 'acme'"
            ).fetchone()

        assert row["distinct_features"] == 0
        assert row["support_tickets"] == 1

    def test_distinct_features_counts_unique_types_only(self, db_path):
        ingest_events_batch(
            [
                _event("acme", "report", NOW),
                _event("acme", "report", NOW - timedelta(days=1)),
                _event("acme", "export", NOW),
            ],
            db_path=db_path,
        )
        with get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT distinct_features, total_events FROM customer_stats WHERE customer_id = 'acme'"
            ).fetchone()

        assert row["distinct_features"] == 2
        assert row["total_events"] == 3

    def test_last_login_tracks_the_most_recent_login(self, db_path):
        ingest_events_batch(
            [
                _event("acme", "login", NOW - timedelta(days=9)),
                _event("acme", "login", NOW - timedelta(days=2)),
                _event("acme", "report", NOW),
            ],
            db_path=db_path,
        )
        with get_connection(db_path) as conn:
            last_login = conn.execute(
                "SELECT last_login FROM customer_stats WHERE customer_id = 'acme'"
            ).fetchone()["last_login"]

        assert last_login.startswith((NOW - timedelta(days=2)).date().isoformat())


class TestBatchIngest:
    def test_reports_counts_and_affected_customers(self, db_path):
        summary = ingest_events_batch(
            [_event("a", "login", NOW), _event("b", "report", NOW)],
            db_path=db_path,
        )
        assert summary["inserted"] == 2
        assert summary["failed"] == 0
        assert set(summary["customers_updated"]) == {"a", "b"}

    def test_empty_batch_is_a_no_op(self, db_path):
        summary = ingest_events_batch([], db_path=db_path)
        assert summary["inserted"] == 0
        assert list_all_customer_ids(db_path=db_path) == []


class TestTimeline:
    def test_returns_most_recent_first_and_honours_limit(self, db_path):
        ingest_events_batch(
            [_event("acme", "login", NOW - timedelta(days=d)) for d in range(5)],
            db_path=db_path,
        )
        timeline = get_event_timeline("acme", db_path=db_path, limit=3)
        assert len(timeline) == 3
        assert timeline[0]["timestamp"] > timeline[-1]["timestamp"]

    def test_unknown_customer_returns_empty(self, db_path):
        assert get_event_timeline("nobody", db_path=db_path) == []
