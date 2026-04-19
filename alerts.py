"""
Webhook alert module for churn-signal.

When a customer's churn score crosses the configured threshold this module
fires an HTTP POST to every active webhook URL stored in alert_configs.

Payload sent to each webhook:
  {
    "event":       "churn_risk_alert",
    "customer_id": str,
    "score":       float,
    "risk_level":  str,
    "breakdown":   dict,
    "computed_at": str,
    "threshold":   float,
  }

The request includes an X-Churn-Signal-Signature header containing an
HMAC-SHA256 hex digest of the JSON body, signed with the per-config secret
(falls back to WEBHOOK_SECRET env var when the config secret is blank).
"""

import hashlib
import hmac
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from dotenv import load_dotenv

from ingestion import get_connection

load_dotenv()

DEFAULT_SECRET = os.getenv("WEBHOOK_SECRET", "insecure_default_secret")
DEFAULT_THRESHOLD = float(os.getenv("DEFAULT_ALERT_THRESHOLD", "70"))


# ---------------------------------------------------------------------------
# Webhook config helpers
# ---------------------------------------------------------------------------

def add_alert_config(
    webhook_url: str,
    threshold: float = DEFAULT_THRESHOLD,
    secret: Optional[str] = None,
    db_path: str = "churn_signal.db",
) -> int:
    """
    Persist a new alert configuration and return its id.
    Raises ValueError on invalid input.
    """
    webhook_url = webhook_url.strip()
    if not webhook_url.startswith(("https://", "https://")):
        raise ValueError("webhook_url must start with https:// or https://")
    if not (0 <= threshold <= 100):
        raise ValueError("threshold must be between 0 and 100")

    conn = get_connection(db_path)
    with conn:
        cur = conn.execute(
            """
            INSERT INTO alert_configs (webhook_url, threshold, secret, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (webhook_url, threshold, secret or "", datetime.now(timezone.utc).isoformat()),
        )
        config_id = cur.lastrowid
    conn.close()
    return config_id


def list_alert_configs(db_path: str = "churn_signal.db") -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    rows = conn.execute(
        "SELECT id, webhook_url, threshold, active, created_at FROM alert_configs"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_active_configs(db_path: str = "churn_signal.db") -> List[sqlite3.Row]:
    conn = get_connection(db_path)
    rows = conn.execute(
        "SELECT * FROM alert_configs WHERE active = 1"
    ).fetchall()
    conn.close()
    return rows


# ---------------------------------------------------------------------------
# Signature
# ---------------------------------------------------------------------------

def _sign_payload(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _record_attempt(
    customer_id: str,
    score: float,
    webhook_url: str,
    status_code: Optional[int],
    response_body: str,
    db_path: str,
) -> None:
    conn = get_connection(db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO alert_history
                (customer_id, score, webhook_url, sent_at, status_code, response_body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                customer_id,
                score,
                webhook_url,
                datetime.now(timezone.utc).isoformat(),
                status_code,
                response_body[:2000],
            ),
        )
    conn.close()


def dispatch_alert(
    score_result: Dict[str, Any],
    config: sqlite3.Row,
    db_path: str = "churn_signal.db",
) -> Dict[str, Any]:
    """
    Send a single webhook POST for *score_result* using *config*.

    Returns a dict with "success", "status_code", and "error" keys.
    """
    payload: Dict[str, Any] = {
        "event": "churn_risk_alert",
        "customer_id": score_result["customer_id"],
        "score": score_result["score"],
        "risk_level": score_result["risk_level"],
        "breakdown": score_result["breakdown"],
        "computed_at": score_result["computed_at"],
        "threshold": config["threshold"],
    }
    body = json.dumps(payload, ensure_ascii=False).encode()
    secret = config["secret"] if config["secret"] else DEFAULT_SECRET
    signature = _sign_payload(body, secret)

    headers = {
        "Content-Type": "application/json",
        "X-Churn-Signal-Signature": signature,
        "User-Agent": "churn-signal/1.0",
    }

    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                config["webhook_url"],
                content=body,
                headers=headers,
            )
        _record_attempt(
            score_result["customer_id"],
            score_result["score"],
            config["webhook_url"],
            response.status_code,
            response.text,
            db_path,
        )
        return {
            "success": response.is_success,
            "status_code": response.status_code,
            "error": None,
        }
    except Exception as exc:
        _record_attempt(
            score_result["customer_id"],
            score_result["score"],
            config["webhook_url"],
            None,
            str(exc),
            db_path,
        )
        return {
            "success": False,
            "status_code": None,
            "error": str(exc),
        }


def fire_alerts_for_score(
    score_result: Dict[str, Any],
    db_path: str = "churn_signal.db",
) -> List[Dict[str, Any]]:
    """
    Check every active alert config; if the customer's score crosses that
    config's threshold, fire a webhook POST.

    Returns a list of dispatch result dicts (one per matching config).
    """
    configs = get_active_configs(db_path)
    results: List[Dict[str, Any]] = []
    for config in configs:
        if score_result["score"] >= config["threshold"]:
            result = dispatch_alert(score_result, config, db_path)
            result["webhook_url"] = config["webhook_url"]
            results.append(result)
    return results
