"""
main.py – FastAPI application entry point.

Startup order:
  1. Create DB tables (idempotent)
  2. Start APScheduler (background cron)

Shutdown order:
  1. Stop scheduler
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import results, watchlist, group_trip
from app.api.routes.flights import router as flights_router
from app.core.config import settings
from app.db.models import create_tables
from app.scheduler.jobs import start_scheduler, stop_scheduler

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s – %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── startup ──
    logger.info("Starting Watchlist backend (env=%s)", settings.app_env)
    create_tables()
    logger.info("Database tables ready")
    start_scheduler()

    yield

    # ── shutdown ──
    stop_scheduler()
    logger.info("Watchlist backend shut down")


app = FastAPI(
    title="Flight Watchlist & Group Trip API",
    description="Monitor routes, get price alerts, and plan group trips.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # tighten this for production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(watchlist.router)
app.include_router(results.router)
app.include_router(group_trip.router)
app.include_router(flights_router)


@app.get("/health")
def health():
    return {"status": "ok", "env": settings.app_env}