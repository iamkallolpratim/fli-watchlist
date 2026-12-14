"""
scanner.py – core cron job logic.
Called by APScheduler on schedule AND by POST /api/scan for immediate testing.
"""

import logging
from dataclasses import asdict
from types import SimpleNamespace

from pymongo.database import Database

from app.db.mongo import WATCHLIST, add_price_snapshot, database, to_obj
from app.services.alert_service import maybe_send_alert
from app.services.fli_service import FlightSearchError, search_cheapest_dates

logger = logging.getLogger(__name__)


def _empty_result(entry: SimpleNamespace, message: str) -> dict:
    """Scan result for an entry that produced no price."""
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
        "message": message,
    }


def scan_single_entry(db: Database, entry: SimpleNamespace) -> dict:
    logger.info(
        "Scanning watchlist #%d: %s->%s [%s - %s] threshold=%.0f %s%s%s",
        entry.id, entry.origin, entry.destination,
        entry.date_range_start, entry.date_range_end, entry.max_price, entry.currency,
        f" window={entry.departure_window}" if entry.departure_window else "",
        f" max_layover={entry.max_layover}min" if entry.max_layover else "",
    )

    try:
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
            departure_window=getattr(entry, "departure_window", None),
            max_layover=getattr(entry, "max_layover", None),
        )
    except FlightSearchError as exc:
        logger.warning("Watchlist #%d search failed: %s", entry.id, exc)
        return _empty_result(entry, f"Search failed: {exc}")

    if result is None:
        return _empty_result(
            entry, "No flights found for this route in the date range"
        )

    # Persist snapshot
    add_price_snapshot(
        db,
        watchlist_id=entry.id,
        cheapest_price=result.price,
        best_date=result.date,
        raw_results=result.raw,
    )

    alert_sent = maybe_send_alert(db, entry, result.price, result.date)

    status = (
        "🔔 Alert sent" if alert_sent
        else ("✅ Below threshold" if result.price < entry.max_price else "📊 Above threshold")
    )

    logger.info(
        "Watchlist #%d: best=%.2f %s on %s | threshold=%.2f | alert=%s",
        entry.id, result.price, entry.currency, result.date, entry.max_price, alert_sent,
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


def scan_all_active(db: Database | None = None, user_id: str | None = None) -> list[dict]:
    """Scan active entries. The cron passes no user_id (everyone's entries);
    POST /api/scan passes the caller's id so a user only scans their own."""
    if db is None:
        db = database

    query = {"is_active": True}
    if user_id is not None:
        query["user_id"] = user_id
    entries = [to_obj(d) for d in db[WATCHLIST].find(query)]
    logger.info("Starting full scan: %d active watchlist entries", len(entries))

    results = []
    for entry in entries:
        try:
            results.append(scan_single_entry(db, entry))
        except Exception as exc:
            logger.error("Error scanning watchlist #%d: %s", entry.id, exc, exc_info=True)
            results.append(_empty_result(entry, f"Error: {exc}"))

    logger.info("Full scan complete: %d entries processed", len(results))

    return results