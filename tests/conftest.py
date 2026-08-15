"""Shared fixtures.

Every test runs against a throwaway SQLite file so the suite never touches a
developer's real churn_signal.db.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingestion import UsageEvent, ingest_events_batch, init_db  # noqa: E402

# Fixed "now" so score assertions do not drift as real time passes.
NOW = datetime(2026, 1, 31, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db_path(tmp_path):
    """An initialised, empty database."""
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


def _event(customer_id, event_type, when):
    return UsageEvent(
        customer_id=customer_id,
        event_type=event_type,
        timestamp=when.isoformat(),
    )


@pytest.fixture()
def seeded_db(db_path):
    """
    Three customers with deliberately different risk profiles:

      healthy  – logged in yesterday, wide feature use, no tickets
      lapsing  – last login 45 days ago, few features, several tickets
      silent   – events but no login at all
    """
    events = []

    for day in range(1, 25):
        events.append(_event("healthy", "login", NOW - timedelta(days=day)))
    for feature in ("report", "export", "dashboard", "invite", "api_call"):
        events.append(_event("healthy", feature, NOW - timedelta(days=2)))

    events.append(_event("lapsing", "login", NOW - timedelta(days=45)))
    events.append(_event("lapsing", "login", NOW - timedelta(days=50)))
    events.append(_event("lapsing", "report", NOW - timedelta(days=46)))
    for _ in range(6):
        events.append(_event("lapsing", "support_ticket", NOW - timedelta(days=3)))

    events.append(_event("silent", "report", NOW - timedelta(days=10)))

    ingest_events_batch(events, db_path=db_path)
    return db_path
