"""
scanner.py – core cron job logic.
Called by APScheduler on schedule AND by POST /api/scan for immediate testing.

ZeroLook pillar 03 · LIVE SAMPLING:
  After every real fli price fetch, we:
    1. Log a calibration comparison (prediction vs actual)
    2. Retrain the fare model on the newly-accumulated data

This keeps the model self-correcting as fares move.
"""

import json
import logging
from dataclasses import asdict

from sqlalchemy.orm import Session

from app.db.models import PriceHistory, Watchlist, SessionLocal
from app.services.alert_service import maybe_send_alert
from app.services.fli_service import search_cheapest_dates

logger = logging.getLogger(__name__)


def scan_single_entry(db: Session, entry: Watchlist) -> dict:
    logger.info(
        "Scanning watchlist #%d: %s->%s [%s - %s] threshold=$%.0f",
        entry.id, entry.origin, entry.destination,
        entry.date_range_start, entry.date_range_end, entry.max_price,
    )

    result = search_cheapest_dates(
        origin=entry.origin,
        destination=entry.destination,
        date_range_start=entry.date_range_start,
        date_range_end=entry.date_range_end,
        cabin_class=entry.cabin_class,
        max_stops=entry.max_stops,
        passengers=entry.passengers,
        currency=getattr(entry, "currency", "INR"),
        trip_type=getattr(entry, "trip_type", "ONE_WAY"),
    )

    if result is None:
        return {
            "watchlist_id": entry.id,
            "origin": entry.origin,
            "destination": entry.destination,
            "cheapest_price": None,
            "currency": getattr(entry, "currency", "INR"),
            "best_date": None,
            "booking_url": None,
            "best_flight": None,
            "alert_triggered": False,
            "message": "No results from fli – route may have no available flights in the date range",
        }

    # Persist snapshot
    snapshot = PriceHistory(
        watchlist_id=entry.id,
        cheapest_price=result.price,
        best_date=result.date,
        raw_results=json.dumps(result.raw),
    )
    db.add(snapshot)
    db.commit()

    # ── ZeroLook pillar 03: calibrate prediction vs actual ────────────────────
    # Run silently — errors here must never interrupt the main scan flow
    try:
        from app.services.fare_model import calibrate
        calibrate(
            origin=entry.origin,
            destination=entry.destination,
            departure_date=result.date,
            actual_price=result.price,
            cabin_class=entry.cabin_class,
            max_stops=entry.max_stops,
            passengers=entry.passengers,
            currency=getattr(entry, "currency", "INR"),
            db_session=db,
        )
    except Exception as exc:
        logger.debug("Calibration skipped for watchlist #%d: %s", entry.id, exc)
    # ─────────────────────────────────────────────────────────────────────────

    alert_sent = maybe_send_alert(db, entry, result.price, result.date)

    status = (
        "🔔 Alert sent" if alert_sent
        else ("✅ Below threshold" if result.price < entry.max_price else "📊 Above threshold")
    )

    logger.info(
        "Watchlist #%d: best=$%.2f on %s | threshold=$%.2f | alert=%s",
        entry.id, result.price, result.date, entry.max_price, alert_sent,
    )

    return {
        "watchlist_id": entry.id,
        "origin": entry.origin,
        "destination": entry.destination,
        "cheapest_price": result.price,
        "currency": result.currency,
        "best_date": result.date,
        "booking_url": result.booking_url,
        "best_flight": asdict(result.best_flight) if result.best_flight else None,
        "alert_triggered": alert_sent,
        "message": status,
    }


def scan_all_active(db: Session | None = None) -> list[dict]:
    owns_session = db is None
    if owns_session:
        db = SessionLocal()

    try:
        entries = db.query(Watchlist).filter(Watchlist.is_active == True).all()
        logger.info("Starting full scan: %d active watchlist entries", len(entries))

        results = []
        for entry in entries:
            try:
                results.append(scan_single_entry(db, entry))
            except Exception as exc:
                logger.error("Error scanning watchlist #%d: %s", entry.id, exc, exc_info=True)
                results.append({
                    "watchlist_id": entry.id,
                    "origin": entry.origin,
                    "destination": entry.destination,
                    "cheapest_price": None,
                    "currency": getattr(entry, "currency", "INR"),
                    "best_date": None,
                    "booking_url": None,
                    "best_flight": None,
                    "alert_triggered": False,
                    "message": f"Error: {exc}",
                })

        logger.info("Full scan complete: %d entries processed", len(results))

        # ── ZeroLook pillar 03: retrain after every full scan ─────────────────
        # New real prices just landed → update the model immediately.
        # Done after all scans complete so we train on the freshest batch.
        if results:
            try:
                from app.services.fare_model import train_model
                meta = train_model(db)
                logger.info(
                    "Model retrained after scan: %d samples, type=%s, MAE=%s",
                    meta.get("n_samples", 0),
                    meta.get("model_type", "?"),
                    meta.get("mae", "n/a"),
                )
            except Exception as exc:
                logger.warning("Post-scan model retraining failed (non-fatal): %s", exc)
        # ─────────────────────────────────────────────────────────────────────

        return results

    finally:
        if owns_session:
            db.close()