"""
Event ingestion module for churn-signal.

Validates incoming events, persists them to SQLite, and keeps the
customer_stats aggregate table up-to-date so the scorer can run
quickly without scanning every raw event row.
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict

from pydantic import BaseModel, field_validator

from config import DB_PATH

# Event types that record account activity rather than product usage. They are
# scored by their own signals (recency, support volume) and must not inflate the
# feature-breadth count, or an account that only logs in and raises tickets
# would look like it is using two product features.
NON_FEATURE_EVENT_TYPES = ("login", "logout", "support_ticket")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class UsageEvent(BaseModel):
    customer_id: str
    event_type: str
    timestamp: str  # ISO-8601 string; we normalise to UTC internally
    metadata: Dict[str, Any] = {}

    @field_validator("customer_id")
    @classmethod
    def customer_id_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("customer_id must not be empty")
        return v

    @field_validator("event_type")
    @classmethod
    def event_type_not_empty(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError("event_type must not be empty")
        return v

    @field_validator("timestamp")
    @classmethod
    def timestamp_is_valid(cls, v: str) -> str:
        try:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"timestamp '{v}' is not a valid ISO-8601 string")
        return v


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str = DB_PATH) -> None:
    """Create all tables if they do not yet exist."""
    with closing(get_connection(db_path)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id   TEXT    NOT NULL,
                event_type    TEXT    NOT NULL,
                ts            TEXT    NOT NULL,   -- ISO-8601 UTC
                metadata_json TEXT    NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_events_customer
                ON events (customer_id, ts);

            CREATE TABLE IF NOT EXISTS customer_stats (
                customer_id         TEXT PRIMARY KEY,
                first_seen          TEXT NOT NULL,
                last_seen           TEXT NOT NULL,
                total_events        INTEGER NOT NULL DEFAULT 0,
                distinct_features   INTEGER NOT NULL DEFAULT 0,
                support_tickets     INTEGER NOT NULL DEFAULT 0,
                last_login          TEXT,
                updated_at          TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_configs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                webhook_url TEXT    NOT NULL,
                threshold   REAL    NOT NULL DEFAULT 70.0,
                secret      TEXT,
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alert_history (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id     TEXT NOT NULL,
                score           REAL NOT NULL,
                webhook_url     TEXT NOT NULL,
                sent_at         TEXT NOT NULL,
                status_code     INTEGER,
                response_body   TEXT
            );
            """
        )


# ---------------------------------------------------------------------------
# Core ingestion
# ---------------------------------------------------------------------------

def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalise_ts(ts: str) -> str:
    """Return an ISO-8601 UTC string regardless of the input offset."""
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def ingest_event(event: UsageEvent, db_path: str = DB_PATH) -> int:
    """
    Persist a single validated event and refresh customer_stats.

    Returns the new row id of the inserted event.
    """
    ts_utc = _normalise_ts(event.timestamp)
    metadata_json = json.dumps(event.metadata)

    with closing(get_connection(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO events (customer_id, event_type, ts, metadata_json) "
            "VALUES (?, ?, ?, ?)",
            (event.customer_id, event.event_type, ts_utc, metadata_json),
        )
        event_id = cur.lastrowid
        _refresh_customer_stats(conn, event.customer_id)

    return event_id


def ingest_events_batch(
    events: list[UsageEvent], db_path: str = DB_PATH
) -> Dict[str, Any]:
    """
    Persist a list of events efficiently in a single transaction.

    Returns a summary dict with counts of accepted and rejected rows.
    """
    inserted = 0
    errors: list[str] = []
    affected_customers: set[str] = set()

    with closing(get_connection(db_path)) as conn, conn:
        for ev in events:
            try:
                ts_utc = _normalise_ts(ev.timestamp)
                conn.execute(
                    "INSERT INTO events (customer_id, event_type, ts, metadata_json) "
                    "VALUES (?, ?, ?, ?)",
                    (ev.customer_id, ev.event_type, ts_utc, json.dumps(ev.metadata)),
                )
                inserted += 1
                affected_customers.add(ev.customer_id)
            except Exception as exc:
                errors.append(f"{ev.customer_id}/{ev.event_type}: {exc}")

        for cid in affected_customers:
            _refresh_customer_stats(conn, cid)

    return {
        "inserted": inserted,
        "failed": len(errors),
        "errors": errors,
        "customers_updated": list(affected_customers),
    }


# ---------------------------------------------------------------------------
# Stats aggregation
# ---------------------------------------------------------------------------

def _refresh_customer_stats(conn: sqlite3.Connection, customer_id: str) -> None:
    """
    Recompute aggregate stats for one customer from the events table.

    Called inside an active transaction so we do NOT call conn.commit().
    """
    placeholders = ", ".join("?" for _ in NON_FEATURE_EVENT_TYPES)
    row = conn.execute(
        f"""
        SELECT
            MIN(ts)                                             AS first_seen,
            MAX(ts)                                             AS last_seen,
            COUNT(*)                                            AS total_events,
            COUNT(DISTINCT CASE WHEN event_type NOT IN ({placeholders})
                                THEN event_type ELSE NULL END)  AS distinct_features,
            SUM(CASE WHEN event_type = 'support_ticket' THEN 1 ELSE 0 END)
                                                                AS support_tickets,
            MAX(CASE WHEN event_type = 'login' THEN ts ELSE NULL END)
                                                                AS last_login
        FROM events
        WHERE customer_id = ?
        """,
        (*NON_FEATURE_EVENT_TYPES, customer_id),
    ).fetchone()

    if row is None or row["first_seen"] is None:
        return

    now = _now_utc()
    conn.execute(
        """
        INSERT INTO customer_stats
            (customer_id, first_seen, last_seen, total_events,
             distinct_features, support_tickets, last_login, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(customer_id) DO UPDATE SET
            first_seen        = excluded.first_seen,
            last_seen         = excluded.last_seen,
            total_events      = excluded.total_events,
            distinct_features = excluded.distinct_features,
            support_tickets   = excluded.support_tickets,
            last_login        = excluded.last_login,
            updated_at        = excluded.updated_at
        """,
        (
            customer_id,
            row["first_seen"],
            row["last_seen"],
            row["total_events"],
            row["distinct_features"],
            row["support_tickets"] or 0,
            row["last_login"],
            now,
        ),
    )


# ---------------------------------------------------------------------------
# Read helpers used by main.py
# ---------------------------------------------------------------------------

def get_event_timeline(
    customer_id: str,
    db_path: str = DB_PATH,
    limit: int = 200,
) -> list[Dict[str, Any]]:
    """Return up to `limit` most-recent events for a customer."""
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT id, customer_id, event_type, ts, metadata_json
            FROM events
            WHERE customer_id = ?
            ORDER BY ts DESC
            LIMIT ?
            """,
            (customer_id, limit),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "customer_id": r["customer_id"],
            "event_type": r["event_type"],
            "timestamp": r["ts"],
            "metadata": json.loads(r["metadata_json"]),
        }
        for r in rows
    ]


def list_all_customer_ids(db_path: str = DB_PATH) -> list[str]:
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute("SELECT customer_id FROM customer_stats").fetchall()
    return [r["customer_id"] for r in rows]
