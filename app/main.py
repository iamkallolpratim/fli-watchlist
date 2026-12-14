"""
main.py – FastAPI application entry point.

Startup order:
  0. Refuse to start without a JWT_SECRET of 32+ characters
  1. Connect to MongoDB and create indexes (idempotent)
  2. Start APScheduler (background cron), unless ENABLE_SCHEDULER=false
     (App Engine: cron.yaml calls /internal/cron/scan instead)

Shutdown order:
  1. Stop scheduler
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import auth, instant, internal, me, results, watchlist
from app.core.config import settings
from app.db.mongo import client, create_indexes
from app.scheduler.jobs import start_scheduler, stop_scheduler
from app.services.email import resend_configured, sender_is_placeholder

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s – %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── startup ──
    settings.check_auth_config()
    logger.info("Starting Watchlist backend (env=%s)", settings.app_env)
    if not resend_configured():
        logger.warning(
            "Resend not configured%s – emails are logged, not sent (OTP codes appear in this log)",
            " (ALERT_FROM_EMAIL is a placeholder sender)" if sender_is_placeholder() else "",
        )
    client.admin.command("ping")
    create_indexes()
    logger.info("MongoDB connected (db=%s), indexes ready", settings.mongodb_db)
    if settings.enable_scheduler:
        start_scheduler()
    else:
        logger.info("In-process scheduler off (ENABLE_SCHEDULER=false); scans run via /internal/cron/scan")

    yield

    # ── shutdown ──
    stop_scheduler()
    logger.info("Watchlist backend shut down")


app = FastAPI(
    title="Flight Watchlist API",
    description="Monitor routes and get price alerts.",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # tighten this for production
    allow_credentials=False,      # bearer tokens, no cookies; "*" + credentials is invalid CORS
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(me.router)
app.include_router(watchlist.router)
app.include_router(results.router)
app.include_router(instant.router)
app.include_router(internal.router)


@app.get("/health")
def health():
    return {"status": "ok", "env": settings.app_env}