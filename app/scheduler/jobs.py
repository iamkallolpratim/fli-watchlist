"""
jobs.py – APScheduler wiring.

The scheduler is started once when the FastAPI app starts up (lifespan)
and stopped cleanly on shutdown.
"""

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()


def start_scheduler():
    from app.scheduler.scanner import scan_all_active  # avoid circular at module level

    # Parse the CRON_SCHEDULE env var (default: 0 8 * * * → 8am daily)
    parts = settings.cron_schedule.split()
    if len(parts) != 5:
        logger.error("Invalid CRON_SCHEDULE '%s' – falling back to daily 8am", settings.cron_schedule)
        parts = ["0", "8", "*", "*", "*"]

    minute, hour, day, month, day_of_week = parts
    trigger = CronTrigger(
        minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week
    )

    scheduler.add_job(
        scan_all_active,
        trigger=trigger,
        id="watchlist_scan",
        replace_existing=True,
        misfire_grace_time=3600,  # 1-hour grace window if the process was down
    )

    scheduler.start()
    logger.info("Scheduler started – cron: '%s'", settings.cron_schedule)


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")