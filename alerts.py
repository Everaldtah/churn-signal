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
import ipaddress
import json
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from config import (
    ALLOW_PRIVATE_WEBHOOKS,
    DB_PATH,
    DEFAULT_ALERT_THRESHOLD,
    WEBHOOK_SECRET,
    WEBHOOK_TIMEOUT,
)
from ingestion import get_connection

DEFAULT_SECRET = WEBHOOK_SECRET
DEFAULT_THRESHOLD = DEFAULT_ALERT_THRESHOLD


# ---------------------------------------------------------------------------
# Webhook target validation (SSRF guard)
# ---------------------------------------------------------------------------

class UnsafeWebhookURL(ValueError):
    """Raised when a webhook target resolves somewhere we refuse to POST to."""


def _resolved_addresses(hostname: str) -> List[ipaddress._BaseAddress]:
    """Every IP *hostname* currently resolves to, as ipaddress objects."""
    infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def assert_safe_webhook_url(url: str) -> None:
    """
    Reject webhook targets that point back into infrastructure.

    Without this the API happily POSTs a signed payload to anything a caller
    registers, including 127.0.0.1 and the cloud metadata service at
    169.254.169.254 — a classic SSRF pivot. Set ALLOW_PRIVATE_WEBHOOKS=1 when
    the receiver genuinely lives on the same private network.
    """
    if ALLOW_PRIVATE_WEBHOOKS:
        return

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeWebhookURL("webhook_url must start with http:// or https://")

    hostname = parsed.hostname
    if not hostname:
        raise UnsafeWebhookURL("webhook_url must include a hostname")

    try:
        addresses = _resolved_addresses(hostname)
    except socket.gaierror as exc:
        raise UnsafeWebhookURL(f"webhook_url host '{hostname}' does not resolve: {exc}")

    for addr in addresses:
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise UnsafeWebhookURL(
                f"webhook_url host '{hostname}' resolves to non-public address "
                f"{addr}; set ALLOW_PRIVATE_WEBHOOKS=1 to permit this"
            )


# ---------------------------------------------------------------------------
# Webhook config helpers
# ---------------------------------------------------------------------------

def add_alert_config(
    webhook_url: str,
    threshold: float = DEFAULT_THRESHOLD,
    secret: Optional[str] = None,
    db_path: str = DB_PATH,
) -> int:
    """
    Persist a new alert configuration and return its id.
    Raises ValueError on invalid input.
    """
    webhook_url = webhook_url.strip()
    if not (0 <= threshold <= 100):
        raise ValueError("threshold must be between 0 and 100")
    assert_safe_webhook_url(webhook_url)

    with closing(get_connection(db_path)) as conn, conn:
        cur = conn.execute(
            """
            INSERT INTO alert_configs (webhook_url, threshold, secret, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (webhook_url, threshold, secret or "", datetime.now(timezone.utc).isoformat()),
        )
        config_id = cur.lastrowid
    return config_id


def list_alert_configs(db_path: str = DB_PATH) -> List[Dict[str, Any]]:
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, webhook_url, threshold, active, created_at FROM alert_configs"
        ).fetchall()
    return [dict(r) for r in rows]


def get_active_configs(db_path: str = DB_PATH) -> List[sqlite3.Row]:
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute("SELECT * FROM alert_configs WHERE active = 1").fetchall()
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
    with closing(get_connection(db_path)) as conn, conn:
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


def dispatch_alert(
    score_result: Dict[str, Any],
    config: sqlite3.Row,
    db_path: str = DB_PATH,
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
        # Re-checked at send time, not just at registration: DNS answers can
        # change between the two, which is how rebinding attacks get through.
        assert_safe_webhook_url(config["webhook_url"])
        with httpx.Client(timeout=WEBHOOK_TIMEOUT) as client:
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
    db_path: str = DB_PATH,
) -> List[Dict[str, Any]]:
    """
    Check every active alert config; if the customer's score crosses that
    config's threshold, fire a webhook POST.

    Returns a list of dispatch result dicts (one per matching config).
    """
    results: List[Dict[str, Any]] = []
    for config in select_matching_configs(score_result, db_path):
        result = dispatch_alert(score_result, config, db_path)
        result["webhook_url"] = config["webhook_url"]
        results.append(result)
    return results


def select_matching_configs(
    score_result: Dict[str, Any],
    db_path: str = DB_PATH,
) -> List[sqlite3.Row]:
    """
    Active configs whose threshold this score crosses.

    Split out from fire_alerts_for_score so a caller can learn how many alerts
    a score triggers without paying for the outbound HTTP first.
    """
    return [
        config
        for config in get_active_configs(db_path)
        if score_result["score"] >= config["threshold"]
    ]
