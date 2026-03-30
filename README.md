# Flight Watchlist Backend

A FastAPI service that wraps the [`fli`](https://github.com/punitarani/fli) library to monitor
flight routes, store price history, and send email alerts when prices drop below your threshold.

---

## Architecture

```
watchlist-backend/
├── app/
│   ├── main.py                  ← FastAPI app + lifespan (startup/shutdown)
│   ├── core/
│   │   └── config.py            ← Settings from .env
│   ├── db/
│   │   ├── models.py            ← SQLAlchemy models (Watchlist, PriceHistory, AlertSent)
│   │   └── schemas.py           ← Pydantic request/response schemas
│   ├── services/
│   │   ├── fli_service.py       ← fli library integration (date sweep + flight search)
│   │   └── alert_service.py     ← Email alerts via Resend (console fallback in dev)
│   ├── scheduler/
│   │   ├── jobs.py              ← APScheduler wiring
│   │   └── scanner.py           ← Core scan logic (cron + manual trigger)
│   └── api/routes/
│       ├── watchlist.py         ← CRUD endpoints
│       └── results.py           ← History, scan trigger, ad-hoc search
├── requirements.txt
├── .env.example
└── test_api.sh                  ← curl smoke-test suite
```

---

## Prerequisites

| Tool | Version | Install |
|------|---------|---------|
| Python | ≥ 3.10 | [python.org](https://python.org) |
| pip / venv | any | ships with Python |
| curl | any | ships with macOS/Linux |

---

## Setup (5 minutes)

### 1 · Clone and enter the directory

```bash
# If you have the fli repo locally, create the backend alongside it:
cd /path/to/your/projects
# The backend lives in its own folder:
cd watchlist-backend
```

### 2 · Create a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
```

### 3 · Install dependencies

```bash
pip install -r requirements.txt
```

This installs:
- `flights` – the `fli` library (published on PyPI as `flights`)
- `fastapi` + `uvicorn` – web framework
- `sqlalchemy` – ORM (SQLite out of the box, Postgres-ready)
- `apscheduler` – background cron
- `resend` – email provider (optional for local testing)
- `pydantic-settings` – `.env` config

### 4 · Configure environment

```bash
cp .env.example .env
```

For local testing **you don't need to change anything** – SQLite is the default database
and the email service falls back to console logging when no Resend key is set.

Optional: to receive real emails, sign up at [resend.com](https://resend.com) (free tier),
get an API key, and set:

```
RESEND_API_KEY=re_your_actual_key
ALERT_FROM_EMAIL=alerts@yourdomain.com
```

### 5 · Start the server

```bash
uvicorn app.main:app --reload --port 8000
```

You should see:

```
INFO     Starting Watchlist backend (env=development)
INFO     Database tables ready
INFO     Scheduler started – cron: '0 8 * * *'
INFO     Application startup complete.
```

The API is now live at **http://localhost:8000**

- Interactive docs: http://localhost:8000/docs
- OpenAPI JSON:     http://localhost:8000/openapi.json

---

## Testing with curl

### Quick reference – all endpoints

```bash
BASE=http://localhost:8000

# Health
curl $BASE/health

# ── Watchlist CRUD ────────────────────────────────────────────────────────────

# Create a watchlist entry
curl -s -X POST $BASE/api/watchlist \
  -H "Content-Type: application/json" \
  -d '{
    "origin": "JFK",
    "destination": "LHR",
    "date_range_start": "2026-06-01",
    "date_range_end": "2026-06-30",
    "cabin_class": "ECONOMY",
    "max_stops": "ANY",
    "passengers": 1,
    "max_price": 500,
    "notify_email": "you@example.com"
  }' | python3 -m json.tool

# List all entries
curl -s $BASE/api/watchlist | python3 -m json.tool

# Get one entry (replace 1 with your ID)
curl -s $BASE/api/watchlist/1 | python3 -m json.tool

# Update the price threshold
curl -s -X PATCH $BASE/api/watchlist/1 \
  -H "Content-Type: application/json" \
  -d '{"max_price": 450}' | python3 -m json.tool

# Pause monitoring without deleting
curl -s -X PATCH $BASE/api/watchlist/1 \
  -H "Content-Type: application/json" \
  -d '{"is_active": false}' | python3 -m json.tool

# Delete an entry
curl -s -X DELETE $BASE/api/watchlist/1

# ── Ad-hoc flight search (calls fli → Google Flights live) ───────────────────

curl -s -X POST $BASE/api/search \
  -H "Content-Type: application/json" \
  -d '{
    "origin": "JFK",
    "destination": "LAX",
    "departure_date": "2026-06-15",
    "cabin_class": "ECONOMY",
    "max_stops": "ANY",
    "passengers": 1,
    "top_n": 5
  }' | python3 -m json.tool

# ── Manual scan trigger ───────────────────────────────────────────────────────

# Scan a single entry right now (bypasses the cron schedule)
curl -s -X POST $BASE/api/scan/1 | python3 -m json.tool

# Scan ALL active entries right now
curl -s -X POST $BASE/api/scan | python3 -m json.tool

# ── Price history ─────────────────────────────────────────────────────────────

# All price snapshots for entry #1 (last 30 by default)
curl -s $BASE/api/results/1 | python3 -m json.tool

# Most recent snapshot only
curl -s $BASE/api/results/1/latest | python3 -m json.tool
```

### Run the full automated test suite

```bash
chmod +x test_api.sh
./test_api.sh
```

The suite will:
1. Check `/health`
2. Create two watchlist entries
3. List, get, and update them
4. Run a live ad-hoc flight search (JFK→LAX)
5. Trigger a manual scan on one entry (calls fli → Google Flights)
6. Check price history was stored
7. Run a full scan on all entries
8. Delete the test entries
9. Print a PASS/FAIL summary

Expected output for a healthy setup:

```
══════════════════════════════════════════
  1 · Health check
══════════════════════════════════════════
  ✔ PASS  GET /health (HTTP 200)
  →  Response: {"status":"ok","env":"development"}
...
══════════════════════════════════════════
  Summary
══════════════════════════════════════════
  PASS: 14   FAIL: 0
```

---

## How the cron works

1. APScheduler fires `scan_all_active()` on the schedule in `CRON_SCHEDULE` (default: `0 8 * * *` = 8am daily)
2. For each active watchlist row, `fli.SearchDates` sweeps the date range and finds the cheapest price
3. The result is written to `price_history`
4. If `cheapest_price < max_price` AND no alert was sent in the last 24 hours → email is sent and recorded in `alerts_sent`

You don't have to wait for the cron. Hit `POST /api/scan` to run everything immediately.

---

## Email alerts

In **development** (no `RESEND_API_KEY` set), alerts are logged to the console:

```
INFO  📧 [DEV] Would send alert to you@example.com
      Subject: ✈️ Deal Alert: JFK→LHR now $389
      Price: $389.00 | Date: 2026-06-12
```

In **production**, set `RESEND_API_KEY` and `ALERT_FROM_EMAIL` and alerts are sent as HTML emails
with a "🔥 Steal This Deal" button that deep-links into Google Flights.

---

## Database

SQLite by default — the file `watchlist.db` is created automatically on first start.

To switch to Postgres, update `.env`:

```
DATABASE_URL=postgresql://user:password@localhost:5432/watchlist
```

No code changes required.

---

## Common issues

| Symptom | Fix |
|---------|-----|
| `ModuleNotFoundError: fli` | Run `pip install flights` (PyPI package name is `flights`) |
| `No results from fli` | The route/date combo may have no Google Flights data. Try a different date range or a busier route like JFK→LAX |
| `Search failed: GET request failed` | Google Flights rate-limited the request. Wait 30s and retry |
| `422 Unprocessable Entity` on POST | IATA codes must be exactly 3 letters. Check origin/destination |
| Port 8000 in use | `uvicorn app.main:app --reload --port 8001` |

---

## Next steps

- `frontend/` – Next.js dashboard (watchlist manager + price-drop graph)
- `docker-compose.yml` – one-command local stack with Postgres
- Auth middleware (API key or JWT) before exposing publicly