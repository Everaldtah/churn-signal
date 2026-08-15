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

import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from pydantic import BaseModel, field_validator

from alerts import (
    add_alert_config,
    dispatch_alert,
    list_alert_configs,
    select_matching_configs,
)
from config import DB_PATH, DEFAULT_ALERT_THRESHOLD, warn_on_insecure_config
from ingestion import (
    UsageEvent,
    get_event_timeline,
    ingest_event,
    ingest_events_batch,
    init_db,
    list_all_customer_ids,
)
from scorer import compute_score, get_at_risk_customers

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lifespan – initialise DB on startup
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    warn_on_insecure_config()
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


def _queue_alerts(
    customer_id: str,
    background: BackgroundTasks,
) -> int:
    """
    Score *customer_id* and schedule a webhook POST for every config it crosses.

    Returns how many webhooks were queued. Dispatch happens after the response
    is sent: a single unresponsive receiver used to hold the ingest request open
    for the full webhook timeout, which is how a slow customer endpoint turns
    into an ingest outage.
    """
    try:
        score_result = compute_score(customer_id, db_path=DB_PATH)
    except ValueError:
        # Customer may not have enough data to score yet; nothing to alert on.
        return 0

    configs = select_matching_configs(score_result, db_path=DB_PATH)
    for config in configs:
        background.add_task(dispatch_alert, score_result, config, DB_PATH)
    return len(configs)


@app.post("/events", status_code=201, tags=["Events"])
def post_event(event: UsageEvent, background: BackgroundTasks):
    """
    Ingest a single usage event.

    The event is persisted to SQLite and the customer_stats aggregate table is
    updated immediately.  If the updated score crosses any active alert
    threshold, webhooks are queued and delivered after this response is sent.
    """
    event_id = ingest_event(event, db_path=DB_PATH)
    alerts_queued = _queue_alerts(event.customer_id, background)

    return {
        "event_id": event_id,
        "customer_id": event.customer_id,
        "alerts_queued": alerts_queued,
    }


@app.post("/events/batch", status_code=201, tags=["Events"])
def post_events_batch(events: List[UsageEvent], background: BackgroundTasks):
    """
    Bulk ingest a list of usage events in a single SQLite transaction.

    Webhooks are queued once per affected customer whose score crosses a
    threshold, and delivered after this response is sent.
    """
    summary = ingest_events_batch(events, db_path=DB_PATH)

    queued: Dict[str, int] = {}
    for customer_id in summary.get("customers_updated", []):
        count = _queue_alerts(customer_id, background)
        if count:
            queued[customer_id] = count

    summary["alerts_queued"] = queued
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
    threshold = (
        req.threshold if req.threshold is not None else DEFAULT_ALERT_THRESHOLD
    )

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
