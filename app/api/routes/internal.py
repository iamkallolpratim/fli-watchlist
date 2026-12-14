"""
internal.py – endpoints called by the platform, not by users.

GET /internal/cron/scan – App Engine cron (cron.yaml) runs the full scan here.

App Engine strips any X-Appengine-Cron header sent from outside, so on App
Engine its presence proves the request came from the cron service. Anywhere
else (local, Cloud Run, a VM) anyone can send that header, so the endpoint
only accepts it when the GAE_APPLICATION variable App Engine sets is present.
"""

import logging
import os

from fastapi import APIRouter, Depends, Header, HTTPException
from pymongo.database import Database

from app.db.mongo import get_db
from app.scheduler.scanner import scan_all_active

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", include_in_schema=False)


def _on_app_engine() -> bool:
    return bool(os.environ.get("GAE_APPLICATION"))


@router.get("/cron/scan")
def cron_scan(
    x_appengine_cron: str | None = Header(default=None),
    db: Database = Depends(get_db),
):
    if not _on_app_engine() or x_appengine_cron != "true":
        raise HTTPException(status_code=403, detail="Forbidden")

    logger.info("Cron scan triggered by App Engine cron")
    results = scan_all_active(db)
    return {
        "scanned": len(results),
        "alerts_sent": sum(1 for r in results if r.get("alert_triggered")),
    }
