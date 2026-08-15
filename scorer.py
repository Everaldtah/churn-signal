"""
Churn scoring engine for churn-signal.

Algorithm (weights must sum to 1.0):
  - days_since_last_login   40 %   (recency signal)
  - login_frequency_trend   30 %   (last-30-day logins vs prior-30-day logins)
  - feature_breadth         20 %   (how many distinct feature types used)
  - support_ticket_count    10 %   (more tickets => higher risk)

Each sub-score is normalised to 0-100 before weighting, where 100 means
maximum churn risk.

The function returns a dict:
  {
    "customer_id": str,
    "score": float (0-100),
    "risk_level": "low" | "medium" | "high" | "critical",
    "breakdown": {
        "days_since_last_login": {"value": ..., "sub_score": ..., "weight": 0.4},
        "login_frequency_trend": {"value": ..., "sub_score": ..., "weight": 0.3},
        "feature_breadth":       {"value": ..., "sub_score": ..., "weight": 0.2},
        "support_tickets":       {"value": ..., "sub_score": ..., "weight": 0.1},
    },
    "computed_at": str (ISO-8601),
  }
"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from config import DB_PATH
from ingestion import get_connection

# ---------------------------------------------------------------------------
# Constants / tunables
# ---------------------------------------------------------------------------

WEIGHT_RECENCY = 0.40
WEIGHT_TREND = 0.30
WEIGHT_BREADTH = 0.20
WEIGHT_SUPPORT = 0.10

# A customer not seen in this many days scores 100 on recency
MAX_DAYS_RECENCY = 60

# The maximum number of distinct feature types before breadth stops improving score
MAX_FEATURE_TYPES = 10

# Support tickets above this number score 100 on the support signal
MAX_TICKETS = 5


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _risk_level(score: float) -> str:
    if score >= 85:
        return "critical"
    if score >= 70:
        return "high"
    if score >= 40:
        return "medium"
    return "low"


def _days_since(ts_str: Optional[str], now: datetime) -> Optional[float]:
    if ts_str is None:
        return None
    dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    delta = now - dt
    return max(delta.total_seconds() / 86400, 0.0)


# ---------------------------------------------------------------------------
# Sub-score calculators
# ---------------------------------------------------------------------------

def _score_recency(last_login_ts: Optional[str], now: datetime) -> tuple[float, float]:
    """
    Returns (days_value, sub_score_0_100).
    If we have never seen a login, assume worst case (MAX_DAYS_RECENCY days).
    """
    days = _days_since(last_login_ts, now)
    if days is None:
        days = MAX_DAYS_RECENCY

    sub_score = min(days / MAX_DAYS_RECENCY * 100.0, 100.0)
    return round(days, 1), round(sub_score, 2)


def _score_trend(
    customer_id: str,
    conn: sqlite3.Connection,
    now: datetime,
) -> tuple[float, float]:
    """
    Compare login count in last 30 days vs prior 30 days.

    trend_ratio = recent_logins / (prior_logins + 1)   (add 1 to avoid /0)
    sub_score = 100 when trend_ratio == 0, 0 when trend_ratio >= 1.5
    Returns (trend_ratio, sub_score).
    """
    cutoff_recent = (now - timedelta(days=30)).isoformat()
    cutoff_prior = (now - timedelta(days=60)).isoformat()

    recent_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM events
        WHERE customer_id = ?
          AND event_type = 'login'
          AND ts >= ?
          AND ts <  ?
        """,
        (customer_id, cutoff_recent, now.isoformat()),
    ).fetchone()

    prior_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM events
        WHERE customer_id = ?
          AND event_type = 'login'
          AND ts >= ?
          AND ts <  ?
        """,
        (customer_id, cutoff_prior, cutoff_recent),
    ).fetchone()

    recent = recent_row["cnt"] if recent_row else 0
    prior = prior_row["cnt"] if prior_row else 0

    trend_ratio = recent / (prior + 1)

    # 0 -> 100 risk (no logins), 1.5+ -> 0 risk (logins growing or stable)
    if trend_ratio >= 1.5:
        sub_score = 0.0
    else:
        sub_score = (1.0 - trend_ratio / 1.5) * 100.0

    return round(trend_ratio, 3), round(sub_score, 2)


def _score_breadth(distinct_features: int) -> tuple[int, float]:
    """
    More distinct feature types used => lower risk.
    sub_score = 100 when 0 features used, 0 when >= MAX_FEATURE_TYPES.
    """
    sub_score = max(0.0, (1.0 - distinct_features / MAX_FEATURE_TYPES) * 100.0)
    return distinct_features, round(sub_score, 2)


def _score_support(support_tickets: int) -> tuple[int, float]:
    """
    More support tickets => higher risk.
    sub_score = 0 when 0 tickets, 100 when >= MAX_TICKETS.
    """
    sub_score = min(support_tickets / MAX_TICKETS * 100.0, 100.0)
    return support_tickets, round(sub_score, 2)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compute_score(
    customer_id: str,
    db_path: str = DB_PATH,
    reference_time: Optional[datetime] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """
    Compute the churn risk score for *customer_id*.

    If *reference_time* is given it is used as "now" (useful for testing).
    Pass *conn* to score several customers over one open connection; when it is
    omitted a connection is opened and closed for this call alone.
    Returns the full scoring dict described in the module docstring.
    Raises ValueError if the customer is not found.
    """
    if conn is not None:
        return _compute_score(customer_id, conn, reference_time)
    with closing(get_connection(db_path)) as owned_conn:
        return _compute_score(customer_id, owned_conn, reference_time)


def _compute_score(
    customer_id: str,
    conn: sqlite3.Connection,
    reference_time: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Score one customer over an already-open connection."""
    now = reference_time or datetime.now(timezone.utc)

    stats_row = conn.execute(
        """
        SELECT customer_id, last_login, distinct_features, support_tickets
        FROM customer_stats
        WHERE customer_id = ?
        """,
        (customer_id,),
    ).fetchone()

    if stats_row is None:
        raise ValueError(f"Customer '{customer_id}' not found in customer_stats")

    # --- individual sub-scores ---
    days_val, recency_sub = _score_recency(stats_row["last_login"], now)
    trend_val, trend_sub = _score_trend(customer_id, conn, now)
    breadth_val, breadth_sub = _score_breadth(stats_row["distinct_features"] or 0)
    tickets_val, tickets_sub = _score_support(stats_row["support_tickets"] or 0)

    # --- weighted composite ---
    score = (
        WEIGHT_RECENCY * recency_sub
        + WEIGHT_TREND * trend_sub
        + WEIGHT_BREADTH * breadth_sub
        + WEIGHT_SUPPORT * tickets_sub
    )
    score = round(min(max(score, 0.0), 100.0), 2)

    return {
        "customer_id": customer_id,
        "score": score,
        "risk_level": _risk_level(score),
        "breakdown": {
            "days_since_last_login": {
                "value": days_val,
                "sub_score": recency_sub,
                "weight": WEIGHT_RECENCY,
                "description": (
                    f"{days_val} day(s) since last login "
                    f"(cap={MAX_DAYS_RECENCY}d => risk sub-score {recency_sub})"
                ),
            },
            "login_frequency_trend": {
                "value": trend_val,
                "sub_score": trend_sub,
                "weight": WEIGHT_TREND,
                "description": (
                    f"Login trend ratio last-30d/prior-30d = {trend_val} "
                    f"(>=1.5 is healthy => risk sub-score {trend_sub})"
                ),
            },
            "feature_breadth": {
                "value": breadth_val,
                "sub_score": breadth_sub,
                "weight": WEIGHT_BREADTH,
                "description": (
                    f"{breadth_val} distinct feature type(s) used "
                    f"(max={MAX_FEATURE_TYPES} => risk sub-score {breadth_sub})"
                ),
            },
            "support_tickets": {
                "value": tickets_val,
                "sub_score": tickets_sub,
                "weight": WEIGHT_SUPPORT,
                "description": (
                    f"{tickets_val} support ticket(s) "
                    f"(cap={MAX_TICKETS} => risk sub-score {tickets_sub})"
                ),
            },
        },
        "computed_at": now.isoformat(),
    }


def get_at_risk_customers(
    threshold: float = 70.0,
    db_path: str = DB_PATH,
    reference_time: Optional[datetime] = None,
) -> list[Dict[str, Any]]:
    """
    Score every known customer and return those above *threshold*, sorted
    by descending score.  Customers that cannot be scored are skipped.

    The whole sweep runs over a single connection — scoring each customer on
    its own connection made this O(n) connections against the same file.
    """
    results: list[Dict[str, Any]] = []
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute("SELECT customer_id FROM customer_stats").fetchall()
        for row in rows:
            try:
                result = _compute_score(row["customer_id"], conn, reference_time)
            except ValueError:
                continue
            if result["score"] >= threshold:
                results.append(result)

    results.sort(key=lambda r: r["score"], reverse=True)
    return results
