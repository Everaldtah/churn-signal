"""
seed_data.py – Populate churn-signal's SQLite database with demo data.

Creates 20 fictional B2B customers spread across four health segments:
  - Healthy    (5 customers) – frequent logins, broad feature usage, no tickets
  - Coasting   (5 customers) – moderate usage, slight decline
  - At-Risk    (5 customers) – low login frequency, narrow feature usage
  - Churning   (5 customers) – essentially dormant, multiple support tickets

Generates ~500 realistic usage events spread over the last 90 days.

Usage:
    python seed_data.py
    python seed_data.py --db path/to/custom.db
"""

import argparse
import json
import os
import random
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

# Ensure local modules are importable when running the script directly
sys.path.insert(0, os.path.dirname(__file__))

from faker import Faker
from ingestion import UsageEvent, init_db, ingest_events_batch

fake = Faker()
random.seed(42)
Faker.seed(42)

NOW = datetime.now(timezone.utc)
NINETY_DAYS_AGO = NOW - timedelta(days=90)

FEATURE_TYPES = [
    "login",
    "dashboard_view",
    "report_export",
    "api_call",
    "user_invite",
    "integration_setup",
    "billing_view",
    "settings_update",
    "data_import",
    "webhook_config",
    "support_ticket",
    "feature_flag_toggle",
]


# ---------------------------------------------------------------------------
# Customer profiles
# ---------------------------------------------------------------------------

def _make_customers() -> List[dict]:
    """Return a list of 20 customer profile dicts."""
    customers = []

    # Healthy – 5 customers
    for _ in range(5):
        customers.append({
            "id": f"cust_{fake.uuid4()[:8]}",
            "name": fake.company(),
            "segment": "healthy",
            # parameters driving event generation
            "login_days_per_week": random.uniform(4, 7),
            "features_used": random.randint(7, 12),
            "last_login_days_ago": random.uniform(0, 3),
            "ticket_count": random.randint(0, 1),
            "trend": "stable_or_growing",
        })

    # Coasting – 5 customers
    for _ in range(5):
        customers.append({
            "id": f"cust_{fake.uuid4()[:8]}",
            "name": fake.company(),
            "segment": "coasting",
            "login_days_per_week": random.uniform(2, 4),
            "features_used": random.randint(4, 7),
            "last_login_days_ago": random.uniform(4, 14),
            "ticket_count": random.randint(0, 2),
            "trend": "slight_decline",
        })

    # At-Risk – 5 customers
    for _ in range(5):
        customers.append({
            "id": f"cust_{fake.uuid4()[:8]}",
            "name": fake.company(),
            "segment": "at_risk",
            "login_days_per_week": random.uniform(0.5, 2),
            "features_used": random.randint(2, 4),
            "last_login_days_ago": random.uniform(15, 35),
            "ticket_count": random.randint(1, 3),
            "trend": "declining",
        })

    # Churning – 5 customers
    for _ in range(5):
        customers.append({
            "id": f"cust_{fake.uuid4()[:8]}",
            "name": fake.company(),
            "segment": "churning",
            "login_days_per_week": random.uniform(0, 0.5),
            "features_used": random.randint(1, 2),
            "last_login_days_ago": random.uniform(36, 85),
            "ticket_count": random.randint(3, 6),
            "trend": "abandoned",
        })

    return customers


# ---------------------------------------------------------------------------
# Event generation
# ---------------------------------------------------------------------------

def _random_ts(days_ago_min: float, days_ago_max: float) -> str:
    """Return a random ISO-8601 UTC timestamp in the given window."""
    offset_seconds = random.uniform(
        days_ago_max * 86400,
        days_ago_min * 86400,
    )
    dt = NOW - timedelta(seconds=offset_seconds)
    return dt.isoformat()


def _gen_events_for_customer(cust: dict) -> List[UsageEvent]:
    events: List[UsageEvent] = []
    feature_pool = random.sample(FEATURE_TYPES, min(cust["features_used"], len(FEATURE_TYPES)))
    # ensure login is in the pool if they have any logins
    if "login" not in feature_pool and cust["login_days_per_week"] > 0:
        feature_pool[0] = "login"

    # Determine how many days they were active
    # Divide 90 days into two halves: prior (60-90 days ago) and recent (0-30 days ago)
    # For declining accounts, recent activity is sparser

    trend = cust["trend"]

    # Number of active days in each 30-day window
    if trend == "stable_or_growing":
        prior_active_days = int(random.uniform(18, 25))
        recent_active_days = int(random.uniform(20, 28))
    elif trend == "slight_decline":
        prior_active_days = int(random.uniform(12, 18))
        recent_active_days = int(random.uniform(8, 14))
    elif trend == "declining":
        prior_active_days = int(random.uniform(6, 12))
        recent_active_days = int(random.uniform(1, 6))
    else:  # abandoned
        prior_active_days = int(random.uniform(1, 5))
        recent_active_days = 0

    # Generate events in prior window (60–30 days ago)
    for _ in range(prior_active_days):
        day_offset_within_window = random.uniform(30, 60)
        events_on_day = random.randint(1, 5)
        for _ in range(events_on_day):
            jitter = random.uniform(0, 0.9)  # within the same day
            ts = (NOW - timedelta(days=day_offset_within_window + jitter)).isoformat()
            event_type = random.choice(feature_pool)
            events.append(UsageEvent(
                customer_id=cust["id"],
                event_type=event_type,
                timestamp=ts,
                metadata={"source": "seed", "segment": cust["segment"]},
            ))

    # Generate events in the recent window (0–30 days ago)
    for _ in range(recent_active_days):
        day_offset_within_window = random.uniform(0, 30)
        # ensure at least one event respects last_login_days_ago for login events
        events_on_day = random.randint(1, 6)
        for _ in range(events_on_day):
            jitter = random.uniform(0, 0.9)
            ts = (NOW - timedelta(days=day_offset_within_window + jitter)).isoformat()
            event_type = random.choice(feature_pool)
            events.append(UsageEvent(
                customer_id=cust["id"],
                event_type=event_type,
                timestamp=ts,
                metadata={"source": "seed", "segment": cust["segment"]},
            ))

    # Ensure the last login timestamp matches the profile
    if cust["login_days_per_week"] > 0 and cust["last_login_days_ago"] < 90:
        login_ts = (NOW - timedelta(days=cust["last_login_days_ago"])).isoformat()
        events.append(UsageEvent(
            customer_id=cust["id"],
            event_type="login",
            timestamp=login_ts,
            metadata={"source": "seed_last_login", "segment": cust["segment"]},
        ))

    # Add support tickets
    for i in range(cust["ticket_count"]):
        ticket_ts = _random_ts(1, 89)
        events.append(UsageEvent(
            customer_id=cust["id"],
            event_type="support_ticket",
            timestamp=ticket_ts,
            metadata={
                "source": "seed",
                "ticket_number": i + 1,
                "subject": fake.sentence(nb_words=6),
            },
        ))

    return events


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def seed(db_path: str = "churn_signal.db") -> None:
    print(f"Initialising database at: {db_path}")
    init_db(db_path)

    customers = _make_customers()
    print(f"Generated {len(customers)} customers across 4 health segments.")

    all_events: List[UsageEvent] = []
    for cust in customers:
        cust_events = _gen_events_for_customer(cust)
        all_events.extend(cust_events)

    print(f"Generated {len(all_events)} total usage events. Ingesting…")
    result = ingest_events_batch(all_events, db_path=db_path)

    print(
        f"  Inserted : {result['inserted']} events\n"
        f"  Failed   : {result['failed']} events\n"
        f"  Customers: {len(result['customers_updated'])} updated"
    )

    if result["errors"]:
        print("  Errors encountered:")
        for err in result["errors"][:10]:
            print(f"    {err}")

    print("\nCustomer segments:")
    segment_counts = {}
    for c in customers:
        seg = c["segment"]
        segment_counts[seg] = segment_counts.get(seg, 0) + 1
    for seg, count in segment_counts.items():
        print(f"  {seg:12s}: {count} customers")

    print("\nCustomer IDs (use these with the API):")
    for c in customers:
        print(f"  [{c['segment']:12s}] {c['id']}  –  {c['name']}")

    print("\nSeed complete. Start the API with:")
    print("  uvicorn main:app --reload")
    print("\nThen try:")
    print(f"  curl http://localhost:8000/customers/at-risk")
    print(f"  curl http://localhost:8000/customers/{customers[10]['id']}/score")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed the churn-signal demo database.")
    parser.add_argument(
        "--db",
        default=os.getenv("DATABASE_URL", "churn_signal.db").replace("sqlite:///", "").lstrip("./") or "churn_signal.db",
        help="Path to the SQLite database file (default: churn_signal.db)",
    )
    args = parser.parse_args()
    seed(db_path=args.db)
