"""
churn-signal – FastAPI application entry point.

Endpoints
---------
GET  /health
POST /events
POST /events/batch
GET  /customers/{customer_id}/score
GET  /customers/at-risk
GET  /customers/{customer_id}/timeline
POST /alerts/configure
"""

import os
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

load_dotenv()

DB_PATH: str = os.getenv("DATABASE_URL", "churn_signal.db")
# Strip the SQLAlchemy-style prefix if someone copied from .env.example verbatim
if DB_PATH.startswith("sqlite:///"):
    DB_PATH = DB_PATH.replace("sqlite:///", "").lstrip("./")
if not DB_PATH:
    DB_PATH = "churn_signal.db"

from ingestion import (
    UsageEvent,
    get_event_timeline,
    ingest_event,
    ingest_events_batch,
    init_db,
    list_all_customer_ids,
)
from scorer import compute_score, get_at_risk_customers
from alerts import add_alert_config, fire_alerts_for_score, list_alert_configs


# ---------------------------------------------------------------------------
# Lifespan – initialise DB on startup
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(DB_PATH)
    yield


app = FastAPI(
    title="churn-signal",
    description=(
        "Customer churn prediction API for B2B SaaS companies. "
        "Ingest usage events, get churn risk scores, surface at-risk accounts."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class AlertConfigRequest(BaseModel):
    webhook_url: str
    threshold: Optional[float] = None
    secret: Optional[str] = None

    @field_validator("threshold")
    @classmethod
    def threshold_range(cls, v):
        if v is not None and not (0 <= v <= 100):
            raise ValueError("threshold must be between 0 and 100")
        return v


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health", tags=["System"])
def health():
    """Liveness / readiness check."""
    return {"status": "ok", "service": "churn-signal"}


@app.post("/events", status_code=201, tags=["Events"])
def post_event(event: UsageEvent):
    """
    Ingest a single usage event.

    The event is persisted to SQLite and the customer_stats aggregate table is
    updated immediately.  If the updated score crosses any active alert
    threshold, webhooks are fired synchronously.
    """
    event_id = ingest_event(event, db_path=DB_PATH)

    # Score the customer after ingestion and fire any triggered alerts
    alert_results: List[Dict[str, Any]] = []
    try:
        score_result = compute_score(event.customer_id, db_path=DB_PATH)
        alert_results = fire_alerts_for_score(score_result, db_path=DB_PATH)
    except ValueError:
        pass  # Customer may not have enough data yet; that's fine.

    return {
        "event_id": event_id,
        "customer_id": event.customer_id,
        "alerts_fired": len(alert_results),
        "alert_results": alert_results,
    }


@app.post("/events/batch", status_code=201, tags=["Events"])
def post_events_batch(events: List[UsageEvent]):
    """
    Bulk ingest a list of usage events in a single SQLite transaction.

    Webhooks are fired once per affected customer whose score crosses a
    threshold after the batch is committed.
    """
    summary = ingest_events_batch(events, db_path=DB_PATH)

    all_alert_results: Dict[str, List[Dict[str, Any]]] = {}
    for customer_id in summary.get("customers_updated", []):
        try:
            score_result = compute_score(customer_id, db_path=DB_PATH)
            fired = fire_alerts_for_score(score_result, db_path=DB_PATH)
            if fired:
                all_alert_results[customer_id] = fired
        except ValueError:
            continue

    summary["alert_results"] = all_alert_results
    return summary


@app.get("/customers/at-risk", tags=["Customers"])
def get_at_risk(
    threshold: float = Query(
        default=70.0,
        ge=0.0,
        le=100.0,
        description="Minimum churn score to be considered at-risk (0-100).",
    )
):
    """
    Return all customers with a churn risk score >= threshold, sorted by
    descending score.
    """
    results = get_at_risk_customers(threshold=threshold, db_path=DB_PATH)
    return {
        "threshold": threshold,
        "count": len(results),
        "customers": results,
    }


@app.get("/customers/{customer_id}/score", tags=["Customers"])
def get_score(customer_id: str):
    """
    Compute and return the churn risk score for a single customer with a full
    breakdown of each scoring signal.
    """
    try:
        result = compute_score(customer_id, db_path=DB_PATH)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return result


@app.get("/customers/{customer_id}/timeline", tags=["Customers"])
def get_timeline(
    customer_id: str,
    limit: int = Query(
        default=100,
        ge=1,
        le=1000,
        description="Maximum number of events to return (most recent first).",
    ),
):
    """
    Return the event history for a customer, most-recent first.
    """
    events = get_event_timeline(customer_id, db_path=DB_PATH, limit=limit)
    if not events:
        # Check whether the customer exists at all
        known = list_all_customer_ids(db_path=DB_PATH)
        if customer_id not in known:
            raise HTTPException(
                status_code=404,
                detail=f"Customer '{customer_id}' not found.",
            )
    return {
        "customer_id": customer_id,
        "count": len(events),
        "events": events,
    }


@app.post("/alerts/configure", status_code=201, tags=["Alerts"])
def configure_alert(req: AlertConfigRequest):
    """
    Register a webhook URL to receive churn-risk alerts.

    When any customer's score reaches or exceeds *threshold* (default 70),
    churn-signal will POST a signed JSON payload to *webhook_url*.
    """
    default_threshold = float(os.getenv("DEFAULT_ALERT_THRESHOLD", "70"))
    threshold = req.threshold if req.threshold is not None else default_threshold

    try:
        config_id = add_alert_config(
            webhook_url=req.webhook_url,
            threshold=threshold,
            secret=req.secret,
            db_path=DB_PATH,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "id": config_id,
        "webhook_url": req.webhook_url,
        "threshold": threshold,
        "active": True,
        "message": "Alert configuration saved successfully.",
    }


@app.get("/alerts/configs", tags=["Alerts"])
def list_configs():
    """List all configured webhook alert targets."""
    configs = list_alert_configs(db_path=DB_PATH)
    return {"count": len(configs), "configs": configs}
