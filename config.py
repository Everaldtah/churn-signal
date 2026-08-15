"""
Central configuration for churn-signal.

Every tunable is read from the environment exactly once, here, so the rest of
the codebase never calls os.getenv() at import time and stays testable.
"""

import logging
import os
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "churn_signal.db"

# Sentinel used when the operator has not configured a real signing secret.
INSECURE_DEFAULT_SECRET = "insecure_default_secret"


def resolve_db_path(raw: Optional[str] = None) -> str:
    """
    Turn a DATABASE_URL value into a plain filesystem path for sqlite3.connect.

    Accepts a bare path ("churn_signal.db"), a relative SQLAlchemy-style URL
    ("sqlite:///./churn_signal.db") or an absolute one
    ("sqlite:////var/data/churn.db" -> "/var/data/churn.db").
    """
    if raw is None:
        raw = os.getenv("DATABASE_URL", "")
    raw = raw.strip()
    if not raw:
        return DEFAULT_DB_PATH

    if raw.startswith("sqlite:///"):
        raw = raw[len("sqlite:///") :]
    # Only trim an explicit leading "./" — stripping the characters individually
    # would eat the leading slash of an absolute path.
    if raw.startswith("./"):
        raw = raw[2:]

    return raw or DEFAULT_DB_PATH


def _float_env(name: str, default: float) -> float:
    """Read a float from the environment, falling back on unparseable values."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using default %s", name, raw, default)
        return default


DB_PATH: str = resolve_db_path()

DEFAULT_ALERT_THRESHOLD: float = _float_env("DEFAULT_ALERT_THRESHOLD", 70.0)

WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "") or INSECURE_DEFAULT_SECRET

# Seconds to wait for a webhook endpoint before giving up.
WEBHOOK_TIMEOUT: float = _float_env("WEBHOOK_TIMEOUT", 10.0)

# When false, webhook targets resolving to private/loopback/link-local addresses
# are rejected. Only turn this on if your webhook receiver is genuinely on the
# same private network as the API.
ALLOW_PRIVATE_WEBHOOKS: bool = os.getenv("ALLOW_PRIVATE_WEBHOOKS", "").strip().lower() in {
    "1",
    "true",
    "yes",
}


def warn_on_insecure_config() -> None:
    """Emit startup warnings for settings that are unsafe outside local dev."""
    if WEBHOOK_SECRET == INSECURE_DEFAULT_SECRET:
        logger.warning(
            "WEBHOOK_SECRET is unset — webhook payloads are being signed with a "
            "publicly known default. Set WEBHOOK_SECRET before running in production."
        )
    if ALLOW_PRIVATE_WEBHOOKS:
        logger.warning(
            "ALLOW_PRIVATE_WEBHOOKS is enabled — webhook URLs pointing at private "
            "or loopback addresses will not be blocked (SSRF risk)."
        )
