# churn-signal

**Predict customer churn before it hits your MRR.**

churn-signal is a lightweight, self-hosted churn prediction API for B2B SaaS companies. Send user activity events from your product and get back risk scores, surfaced at-risk accounts, and automatic alerts to your customer success team — all with zero ML infrastructure required.

---

## The Problem

B2B SaaS companies lose **5–7 % of Monthly Recurring Revenue** to churn every single month. Most of that churn is predictable weeks in advance: users stop logging in, stop exploring features, and start opening support tickets. But without a system to surface these signals, customer success teams only find out when the cancellation email arrives.

churn-signal gives you a real-time early warning system built directly on the usage data you already produce.

---

## Features

- **Event ingestion** – Single and bulk endpoints to receive login, feature-usage, API-call, and support-ticket events
- **Rule-based churn scoring** – Transparent, explainable risk scores (0–100) with a per-signal breakdown
- **At-risk dashboard** – Query all customers above any risk threshold, sorted by severity
- **Event timeline** – Full activity history per customer for CS team investigation
- **Webhook alerts** – Configurable HTTP webhooks fire the moment a customer crosses your risk threshold; payloads are HMAC-SHA256 signed for security
- **SQLite persistence** – Zero external database dependency; deploy anywhere with a single file

---

## Scoring Algorithm

Each customer receives a composite score between 0 (no churn risk) and 100 (about to churn). The score is a weighted sum of four normalised signals:

| Signal | Weight | Description |
|---|---|---|
| Days since last login | **40 %** | 0 days → 0 risk. 60+ days → 100 risk. |
| Login frequency trend | **30 %** | Logins in last 30 days vs prior 30 days. Ratio ≥ 1.5 → 0 risk. Ratio = 0 → 100 risk. |
| Feature breadth | **20 %** | Distinct feature types used. 10+ → 0 risk. 0 → 100 risk. |
| Support ticket count | **10 %** | 0 tickets → 0 risk. 5+ tickets → 100 risk. |

**Risk levels:**
- `low` – 0–39
- `medium` – 40–69
- `high` – 70–84
- `critical` – 85–100

Every score response includes a `breakdown` dict showing the raw value, sub-score, and weight for each signal so your CS team understands *why* a customer is at risk.

---

## Tech Stack

| Layer | Technology |
|---|---|
| API framework | FastAPI |
| Data validation | Pydantic v2 |
| Database | SQLite (WAL mode) |
| HTTP client (webhooks) | httpx |
| Test data generation | Faker |
| Environment config | python-dotenv |
| Server | Uvicorn |

---

## Installation

### 1. Clone / download the project

```bash
git clone https://github.com/your-org/churn-signal.git
cd churn-signal
```

### 2. Create a virtual environment and install dependencies

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Configure environment

```bash
cp .env.example .env
# Edit .env to set WEBHOOK_SECRET and optionally DATABASE_URL
```

### 4. Seed the demo database

```bash
python seed_data.py
```

This creates `churn_signal.db` with 20 fictional customers across four health segments (healthy, coasting, at-risk, churning) and approximately 500 realistic usage events spread over the last 90 days. The script prints every customer ID so you can use them immediately with the API.

### 5. Start the API server

```bash
uvicorn main:app --reload
```

The API is now live at `http://localhost:8000`. Interactive docs are available at `http://localhost:8000/docs`.

---

## API Reference

### Health check

```bash
curl http://localhost:8000/health
```

```json
{"status": "ok", "service": "churn-signal"}
```

---

### Ingest a single event

```bash
curl -X POST http://localhost:8000/events \
  -H "Content-Type: application/json" \
  -d '{
    "customer_id": "acme-corp",
    "event_type": "login",
    "timestamp": "2026-04-06T09:00:00Z",
    "metadata": {"user": "alice@acme.com", "ip": "1.2.3.4"}
  }'
```

```json
{
  "event_id": 501,
  "customer_id": "acme-corp",
  "alerts_fired": 0,
  "alert_results": []
}
```

Supported `event_type` values (any string is accepted, but these drive scoring): `login`, `dashboard_view`, `report_export`, `api_call`, `user_invite`, `integration_setup`, `billing_view`, `settings_update`, `data_import`, `webhook_config`, `support_ticket`, `feature_flag_toggle`

---

### Bulk ingest events

```bash
curl -X POST http://localhost:8000/events/batch \
  -H "Content-Type: application/json" \
  -d '[
    {"customer_id": "acme-corp", "event_type": "login", "timestamp": "2026-04-06T08:00:00Z", "metadata": {}},
    {"customer_id": "acme-corp", "event_type": "report_export", "timestamp": "2026-04-06T08:15:00Z", "metadata": {"report": "Q1"}},
    {"customer_id": "beta-ltd", "event_type": "api_call", "timestamp": "2026-04-06T07:30:00Z", "metadata": {"endpoint": "/data"}}
  ]'
```

```json
{
  "inserted": 3,
  "failed": 0,
  "errors": [],
  "customers_updated": ["acme-corp", "beta-ltd"],
  "alert_results": {}
}
```

---

### Get a customer's churn risk score

```bash
curl http://localhost:8000/customers/acme-corp/score
```

```json
{
  "customer_id": "acme-corp",
  "score": 34.5,
  "risk_level": "low",
  "breakdown": {
    "days_since_last_login": {
      "value": 2.1,
      "sub_score": 3.5,
      "weight": 0.4,
      "description": "2.1 day(s) since last login (cap=60d => risk sub-score 3.5)"
    },
    "login_frequency_trend": {
      "value": 1.2,
      "sub_score": 20.0,
      "weight": 0.3,
      "description": "Login trend ratio last-30d/prior-30d = 1.2 (>=1.5 is healthy => risk sub-score 20.0)"
    },
    "feature_breadth": {
      "value": 6,
      "sub_score": 40.0,
      "weight": 0.2,
      "description": "6 distinct feature type(s) used (max=10 => risk sub-score 40.0)"
    },
    "support_tickets": {
      "value": 1,
      "sub_score": 20.0,
      "weight": 0.1,
      "description": "1 support ticket(s) (cap=5 => risk sub-score 20.0)"
    }
  },
  "computed_at": "2026-04-06T09:00:00+00:00"
}
```

---

### Get all at-risk customers

```bash
# Default threshold: 70
curl http://localhost:8000/customers/at-risk

# Custom threshold
curl "http://localhost:8000/customers/at-risk?threshold=50"
```

```json
{
  "threshold": 70.0,
  "count": 7,
  "customers": [
    {"customer_id": "...", "score": 94.2, "risk_level": "critical", "breakdown": {...}},
    {"customer_id": "...", "score": 87.1, "risk_level": "critical", "breakdown": {...}}
  ]
}
```

---

### Get a customer's event timeline

```bash
curl "http://localhost:8000/customers/acme-corp/timeline?limit=20"
```

```json
{
  "customer_id": "acme-corp",
  "count": 20,
  "events": [
    {
      "id": 501,
      "customer_id": "acme-corp",
      "event_type": "login",
      "timestamp": "2026-04-06T09:00:00+00:00",
      "metadata": {"user": "alice@acme.com"}
    }
  ]
}
```

---

### Configure a webhook alert

```bash
curl -X POST http://localhost:8000/alerts/configure \
  -H "Content-Type: application/json" \
  -d '{
    "webhook_url": "https://hooks.slack.com/services/YOUR/SLACK/WEBHOOK",
    "threshold": 70,
    "secret": "my_signing_secret"
  }'
```

```json
{
  "id": 1,
  "webhook_url": "https://hooks.slack.com/services/YOUR/SLACK/WEBHOOK",
  "threshold": 70.0,
  "active": true,
  "message": "Alert configuration saved successfully."
}
```

**Webhook payload** (sent as a signed HTTP POST to your URL):

```json
{
  "event": "churn_risk_alert",
  "customer_id": "acme-corp",
  "score": 82.5,
  "risk_level": "critical",
  "breakdown": { "...": "..." },
  "computed_at": "2026-04-06T09:00:00+00:00",
  "threshold": 70.0
}
```

The request includes an `X-Churn-Signal-Signature` header containing the HMAC-SHA256 hex digest of the JSON body, signed with your configured secret. Verify it server-side to reject spoofed requests.

---

### List configured alert webhooks

```bash
curl http://localhost:8000/alerts/configs
```

---

## Interactive API Docs

FastAPI generates interactive Swagger UI and ReDoc documentation automatically:

- **Swagger UI**: http://localhost:8000/docs
- **ReDoc**: http://localhost:8000/redoc

---

## Monetization

| Plan | Price | Customers | Overage |
|---|---|---|---|
| **Starter** | $99 / month | Up to 1,000 | $0.10 per additional customer |
| **Growth** | $299 / month | Up to 10,000 | $0.05 per additional customer |
| **Enterprise** | Custom | Unlimited | SSO, SLA, dedicated support |

All plans include: real-time scoring, webhook alerts, event timeline, bulk ingestion, and HMAC-signed payloads.

---

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```

The suite runs entirely against throwaway SQLite files and stubs all outbound
HTTP, so it needs no network access and never touches your real
`churn_signal.db`. Scoring tests pin a fixed reference time, so results do not
drift as real time passes.

CI runs the same suite on Python 3.11 and 3.12 on every push and pull request.

---

## Security Notes

- **Webhook targets are validated against SSRF.** URLs that resolve to
  loopback, private, link-local, or reserved addresses — including the cloud
  metadata endpoint at `169.254.169.254` — are rejected at registration *and*
  re-checked at send time, so DNS rebinding cannot turn a registered public URL
  into an internal request. Set `ALLOW_PRIVATE_WEBHOOKS=1` only when the
  receiver genuinely lives on the same private network.
- **Set `WEBHOOK_SECRET` before deploying.** Without it, payloads are signed
  with a publicly known default value; the service logs a warning at startup.
- **Webhook delivery happens after the response is sent**, so an unresponsive
  customer endpoint cannot hold ingest requests open.

---

## Project Structure

```
churn-signal/
├── main.py              # FastAPI application and route definitions
├── config.py            # Environment configuration, read once at import
├── scorer.py            # Churn scoring engine (rule-based, 4 signals)
├── ingestion.py         # Event validation, persistence, and stats aggregation
├── alerts.py            # Webhook dispatch with HMAC-SHA256 signing + SSRF guard
├── seed_data.py         # Demo data generator (20 customers, ~500 events)
├── tests/               # pytest suite (scoring, ingestion, alerts, HTTP API)
├── requirements.txt     # Runtime dependencies
├── requirements-dev.txt # Runtime + test dependencies
├── .env.example         # Environment variable template
└── README.md            # This file
```

---

## License

MIT
