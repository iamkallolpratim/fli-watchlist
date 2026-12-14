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
│   │   ├── mongo.py             ← MongoDB client, collections, id counters, indexes
│   │   └── schemas.py           ← Pydantic request/response schemas
│   ├── services/
│   │   ├── fli_service.py       ← fli library integration (date sweep + flight search)
│   │   ├── email.py             ← Resend client + dev-mode detection (shared)
│   │   ├── alert_service.py     ← Price-drop alerts to the owner's email
│   │   ├── otp_service.py       ← 6-digit sign-in codes, rate limits
│   │   ├── auth_tokens.py       ← JWT access tokens, rotating refresh tokens
│   │   └── users.py             ← Accounts and account deletion
│   ├── scheduler/
│   │   ├── jobs.py              ← APScheduler wiring
│   │   └── scanner.py           ← Core scan logic (cron + manual trigger)
│   └── api/
│       ├── deps.py              ← get_current_user (Bearer auth)
│       └── routes/
│           ├── auth.py          ← /api/auth/* (OTP request/verify, refresh, logout)
│           ├── me.py            ← /api/me profile + account deletion
│           ├── watchlist.py     ← CRUD endpoints
│           ├── results.py       ← History, scan trigger, ad-hoc search
│           └── instant.py       ← Cached instant search (JSON + SSE)
├── scripts/
│   └── migrate_watchlist_owners.py ← one-off: give pre-auth entries an owner
├── tests/                       ← pytest suite (separate fli_watchlist_test DB)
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
| MongoDB | ≥ 6.0 | `brew tap mongodb/brew && brew install mongodb-community && brew services start mongodb-community` |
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
- `pymongo` – MongoDB driver
- `apscheduler` – background cron
- `resend` – email provider (optional for local testing)
- `pydantic-settings` – `.env` config

### 4 · Configure environment

```bash
cp .env.example .env
```

**Required:** set `JWT_SECRET` (at least 32 characters; the server refuses to start without it):

```bash
echo "JWT_SECRET=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))')" >> .env
```

Everything else works out of the box – the app connects to MongoDB at `mongodb://localhost:27017` (database `fli_watchlist`)
and emails (sign-in codes and alerts) are logged to the console instead of sent while Resend is not configured.

Optional: to send real emails, sign up at [resend.com](https://resend.com) (free tier),
get an API key, and set:

```
RESEND_API_KEY=re_your_actual_key
ALERT_FROM_EMAIL=Fli <login@yourverifieddomain.com>
```

**Resend sender requirement:** Resend rejects senders on unverified domains. Either verify a
domain in the Resend dashboard and use an address on it, or use `ALERT_FROM_EMAIL=onboarding@resend.dev`,
which only delivers to the email address that owns the Resend account. While `ALERT_FROM_EMAIL`
is still a placeholder (`@yourdomain.com` / `@example.com`) the app stays in dev mode even with a key set.

| Variable | Default | Meaning |
|---|---|---|
| `JWT_SECRET` | – (required) | HMAC key for access tokens and OTP hashes, ≥ 32 chars |
| `ACCESS_TOKEN_MINUTES` | 30 | access token lifetime |
| `REFRESH_TOKEN_DAYS` | 60 | refresh token lifetime (each rotation gets a fresh one) |
| `OTP_TTL_SECONDS` | 600 | how long a sign-in code works |
| `OTP_RESEND_SECONDS` | 60 | cooldown between code requests per email |
| `OTP_MAX_ATTEMPTS` | 5 | wrong guesses before the code is burned |
| `OTP_MAX_SENDS_PER_HOUR` | 5 | code requests per email per hour |

### 5 · Start the server

```bash
uvicorn app.main:app --reload --port 8000
```

You should see:

```
INFO     Starting Watchlist backend (env=development)
INFO     MongoDB connected (db=fli_watchlist), indexes ready
INFO     Scheduler started – cron: '0 8 * * *'
INFO     Application startup complete.
```

The API is now live at **http://localhost:8000**

- Interactive docs: http://localhost:8000/docs
- OpenAPI JSON:     http://localhost:8000/openapi.json

---

## Authentication

Passwordless: email → 6-digit code → tokens. Every route except `/health`, `/docs`,
`/redoc`, `/openapi.json` and `/api/auth/*` needs `Authorization: Bearer <access_token>`;
without a valid one the answer is `401 {"detail": "Not authenticated"}` with
`WWW-Authenticate: Bearer`. In `/docs`, click **Authorize** and paste the access token.

| Endpoint | Body | Success | Errors |
|---|---|---|---|
| `POST /api/auth/otp/request` | `{"email"}` | `202 {"message":"Code sent","expires_in":600,"resend_in":60}` (same for new and existing emails) | `429 {"detail","retry_after"}` + `Retry-After` (60 s cooldown, 5/hour cap); `502` send failed |
| `POST /api/auth/otp/verify` | `{"email","code"}` | `200 {access_token, refresh_token, token_type:"bearer", expires_in, user:{id,email,name,created_at}, is_new_user}` | `400 {"detail","attempts_left"}` wrong/expired; `429` after 5 wrong guesses |
| `POST /api/auth/refresh` | `{"refresh_token"}` | `200`, same as verify minus `is_new_user`; the old refresh token is now dead | `401 {"detail":"Session expired. Sign in again."}` |
| `POST /api/auth/logout` | `{"refresh_token"}` | `204` always (revokes that sign-in on every rotation) | – |
| `GET /api/me` | – | `200 {id,email,name,created_at}` | `401` |
| `PATCH /api/me` | `{"name"}` (1–60 chars; `null`/`""` clears) | `200` user | `422` |
| `DELETE /api/me` | – | `204`; deletes the account, its entries, their history and alerts, its sessions | `401` |

- Users are created on the first successful verify; the user id is a UUID.
- Codes are single use, stored only as an HMAC, and expire after 10 minutes.
- Access tokens are 30-minute HS256 JWTs. Refresh tokens are opaque, stored as SHA-256 and
  **rotate** on every use. Presenting an already-rotated refresh token revokes that whole
  sign-in (it was replayed, so it is treated as stolen) – clients must not refresh twice in parallel.
- Each user sees only their own watchlist, price history and scans. Someone else's entry is a
  `404`, never a `403`. Price-drop alerts go to the account email; `notify_email` is no longer
  accepted on create/update (old clients that still send it are not rejected – it is ignored).
- **Dev mode:** while Resend is not configured (no key, or a placeholder `ALERT_FROM_EMAIL`), the
  code is logged at WARNING level instead of emailed: `OTP for you@example.com: 123456`.

### Migrating pre-auth data

Entries created before auth have no owner and are invisible to everyone. Give them owners
(one user per distinct `notify_email`) with:

```bash
.venv/bin/python scripts/migrate_watchlist_owners.py --dry-run
.venv/bin/python scripts/migrate_watchlist_owners.py
```

It is idempotent.

---

## Testing with curl

### Quick reference – all endpoints

```bash
BASE=http://localhost:8000

# Health (public)
curl $BASE/health

# ── Sign in (see "Authentication" below) ──────────────────────────────────────
curl -s -X POST $BASE/api/auth/otp/request -H "Content-Type: application/json" \
  -d '{"email": "you@example.com"}'
# dev mode: the code is in the server log as "OTP for you@example.com: 123456"
TOKEN=$(curl -s -X POST $BASE/api/auth/otp/verify -H "Content-Type: application/json" \
  -d '{"email": "you@example.com", "code": "123456"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
AUTH="Authorization: Bearer $TOKEN"

# ── Watchlist CRUD ────────────────────────────────────────────────────────────

# Create a watchlist entry
curl -s -X POST -H "$AUTH" $BASE/api/watchlist \
  -H "Content-Type: application/json" \
  -d '{
    "origin": "JFK",
    "destination": "LHR",
    "date_range_start": "2027-06-01",
    "date_range_end": "2027-06-30",
    "cabin_class": "ECONOMY",
    "max_stops": "ANY",
    "passengers": 1,
    "max_price": 500
  }' | python3 -m json.tool
# notify_email is always your account email (a client-sent value is ignored)

# List your entries (only ever yours)
curl -s -H "$AUTH" $BASE/api/watchlist | python3 -m json.tool

# Get one entry (replace 1 with your ID)
curl -s -H "$AUTH" $BASE/api/watchlist/1 | python3 -m json.tool

# Update the price threshold
curl -s -X PATCH -H "$AUTH" $BASE/api/watchlist/1 \
  -H "Content-Type: application/json" \
  -d '{"max_price": 450}' | python3 -m json.tool

# Pause monitoring without deleting
curl -s -X PATCH -H "$AUTH" $BASE/api/watchlist/1 \
  -H "Content-Type: application/json" \
  -d '{"is_active": false}' | python3 -m json.tool

# Delete an entry
curl -s -X DELETE -H "$AUTH" $BASE/api/watchlist/1

# ── Ad-hoc flight search (calls fli → Google Flights live) ───────────────────

curl -s -X POST -H "$AUTH" $BASE/api/search \
  -H "Content-Type: application/json" \
  -d '{
    "origin": "JFK",
    "destination": "LAX",
    "departure_date": "2027-06-15",
    "cabin_class": "ECONOMY",
    "max_stops": "ANY",
    "passengers": 1,
    "top_n": 5
  }' | python3 -m json.tool

# ── Manual scan trigger ───────────────────────────────────────────────────────

# Scan a single entry right now (bypasses the cron schedule)
curl -s -X POST -H "$AUTH" $BASE/api/scan/1 | python3 -m json.tool

# Scan all YOUR active entries right now (the cron scans everyone's)
curl -s -X POST -H "$AUTH" $BASE/api/scan | python3 -m json.tool

# ── Price history ─────────────────────────────────────────────────────────────

# All price snapshots for entry #1 (last 30 by default)
curl -s -H "$AUTH" $BASE/api/results/1 | python3 -m json.tool

# Most recent snapshot only
curl -s -H "$AUTH" $BASE/api/results/1/latest | python3 -m json.tool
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

## Instant search

`/api/search` always waits for a live Google Flights scrape (1–60 s). The
instant endpoints put a MongoDB cache in front of the same fli call, using
stale-while-revalidate:

| Cache state | When | What you get |
|---|---|---|
| fresh | younger than `SEARCH_FRESH_SECONDS` (10 min) | cached result, ~10 ms |
| stale | older, until `SEARCH_MAX_AGE_SECONDS` (6 h) | cached result now (`"stale": true`), refresh runs in the background |
| miss | nothing cached | waits for the live scrape, then caches it |

- Identical searches in flight share one scrape. At most `SEARCH_WORKERS` (4) scrapes run at once.
- Failed scrapes are never cached. A failed refresh keeps the old entry.
- The cache key is origin, destination, date, cabin, stops, passengers and currency. `top_n` only slices the cached list.
- `/api/search` results also warm the cache, so an instant search right after one is a hit.

### `POST /api/search/instant`

Same body as `/api/search`, plus `currency` (default `INR`). `top_n` is
optional (1–100); omit it to get every flight.

```bash
curl -s -X POST -H "$AUTH" $BASE/api/search/instant \
  -H "Content-Type: application/json" \
  -d '{"origin":"DEL","destination":"BLR","departure_date":"2027-01-10","top_n":3}'
```

```json
{
  "origin": "DEL", "destination": "BLR", "departure_date": "2027-01-10",
  "currency": "INR", "source": "cache", "stale": false,
  "age_seconds": 42, "fetched_at": "2026-12-14T03:23:11Z", "count": 3,
  "flights": [{"price": 10387.0, "airline": "_6E", "flight_number": "2341",
               "departure": "...", "arrival": "...", "stops": 0,
               "duration_minutes": 165, "currency": "INR", "booking_url": "..."}]
}
```

`source` is `cache` or `live`. Errors work the same way as `/api/search`: a bad field returns 422, and a failed Google search returns 502 `{"detail": "Flight search failed: ..."}`.

### `GET /api/search/stream` (Server-Sent Events)

The same fields go in the query string. Events arrive in this order:

| Event | Data |
|---|---|
| `cached` | the cached flights, sent right away if there are any (with `stale`) |
| `status` | `{"state":"searching"}`, sent when a live scrape started |
| `calendar` | cheapest fare per day for the date ± 3 days, as `days: [{date, price, currency}]` |
| `flights` | the live flights |
| `error` | `{"status":502,"stage":"flights"\|"calendar","detail":...}` |
| `done` | always the last event |

A `: keepalive` comment is sent every 15 s.

```bash
curl -N -H "$AUTH" "$BASE/api/search/stream?origin=BOM&destination=GOI&departure_date=2027-01-10&top_n=2"
```

### Settings (`.env`)

```
SEARCH_FRESH_SECONDS=600
SEARCH_MAX_AGE_SECONDS=21600
SEARCH_WORKERS=4
```

### Unit tests

The tests use a fake fli, a captured mailbox instead of Resend, and a separate MongoDB
database `fli_watchlist_test` that is dropped around every test (so a local MongoDB must be running;
no network is needed):

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
```

---

## How the cron works

1. APScheduler fires `scan_all_active()` on the schedule in `CRON_SCHEDULE` (default: `0 8 * * *` = 8am daily)
2. For each active watchlist row, `fli.SearchDates` sweeps the date range and finds the cheapest price
3. The result is written to `price_history`
4. If `cheapest_price < max_price` AND no alert was sent in the last 24 hours → email is sent and recorded in `alerts_sent`

You don't have to wait for the cron. Hit `POST /api/scan` to run everything immediately.

On App Engine, APScheduler is off (`ENABLE_SCHEDULER=false`) and `cron.yaml` calls `GET /internal/cron/scan` instead. See "Deploy to Google App Engine".

---

## Deploy to Google App Engine

Files: `app.yaml.example` (copy to `app.yaml`, which is gitignored because it holds secrets), `cron.yaml`, `.gcloudignore`.

**One-time setup**

```bash
gcloud auth login
gcloud config set project YOUR_PROJECT_ID      # billing must be enabled
gcloud app create --region=asia-south1         # region can't be changed later
cp app.yaml.example app.yaml                   # then fill in MONGODB_URL, JWT_SECRET, RESEND_API_KEY, ALERT_FROM_EMAIL
```

MongoDB Atlas: App Engine has no fixed outgoing IP. Either allow `0.0.0.0/0` in Atlas Network Access (protected by credentials only), or use a Serverless VPC connector + Cloud NAT with a static IP and allowlist that.

**Deploy**

```bash
gcloud app deploy app.yaml cron.yaml
gcloud app browse                              # opens https://<project>.<region>.r.appspot.com/health
gcloud app logs tail -s default
```

**How the cron runs there**

- App Engine instances scale to zero and can run several at once, so an in-process scheduler would miss runs or send duplicate alerts. `app.yaml` sets `ENABLE_SCHEDULER=false`.
- `cron.yaml` makes App Engine call `GET /internal/cron/scan` daily at 08:00 IST. It runs `scan_all_active()` once for every user's entries and returns `{"scanned": n, "alerts_sent": m}`.
- The endpoint answers only requests carrying `X-Appengine-Cron: true` on App Engine (App Engine strips that header from outside traffic). Off App Engine it always returns 403.
- Test it: Console → App Engine → Cron jobs → **Run now**.
- Requests are cut off after 10 minutes under automatic scaling. If the full scan outgrows that, switch `app.yaml` to `basic_scaling` (24 h limit).
- Changing the schedule means editing `cron.yaml` and running `gcloud app deploy cron.yaml`. `CRON_SCHEDULE` only affects the local APScheduler.

---

## Email alerts

Alerts go to the entry owner's account email.

In **development** (Resend not configured – see "Configure environment"), alerts are logged to the console:

```
INFO  📧 [DEV] Would send alert to you@example.com
      Subject: ✈️ Deal Alert: JFK→LHR now $389
      Price: $389.00 | Date: 2027-06-12
```

In **production**, set `RESEND_API_KEY` and `ALERT_FROM_EMAIL` and alerts are sent as HTML emails
with a "🔥 Steal This Deal" button that deep-links into Google Flights.

---

## Database

MongoDB. Collections (`watchlist`, `price_history`, `alerts_sent`, `search_cache`, `users`,
`otp_codes`, `refresh_tokens`) and their indexes are created automatically on first start.
Watchlist, history and alert documents use integer ids (kept in a `counters` collection), so
API paths like `/api/watchlist/1` work as before; every watchlist entry carries its owner's
`user_id`. Users use UUID string ids. `search_cache`, `otp_codes` and `refresh_tokens` are
cleaned up automatically by TTL indexes on `expires_at`.

Defaults to a local server. To point at another server or Atlas, update `.env`:

```
MONGODB_URL=mongodb+srv://user:password@cluster.example.mongodb.net
MONGODB_DB=fli_watchlist
```

Deleting a watchlist entry also deletes its price history and alert records.

---

## Common issues

| Symptom | Fix |
|---------|-----|
| `ModuleNotFoundError: fli` | Run `pip install flights` (PyPI package name is `flights`) |
| `No results from fli` | The route/date combo may have no Google Flights data. Try a different date range or a busier route like JFK→LAX |
| `Search failed: GET request failed` | Google Flights rate-limited the request. Wait 30s and retry |
| `422 Unprocessable Entity` on POST | IATA codes must be exactly 3 letters. Check origin/destination |
| `ServerSelectionTimeoutError` on startup | MongoDB isn't running. `brew services start mongodb-community` |
| Port 8000 in use | `uvicorn app.main:app --reload --port 8001` |

---

## Next steps

- `frontend/` – Next.js dashboard (watchlist manager + price-drop graph)
- `docker-compose.yml` – one-command local stack with MongoDB
- Auth middleware (API key or JWT) before exposing publicly