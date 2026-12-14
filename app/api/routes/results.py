"""
results.py – price history + manual scan trigger endpoints.

GET  /api/results/{watchlist_id}        – price history for one entry
GET  /api/results/{watchlist_id}/latest – latest price snapshot
POST /api/scan                          – trigger a full scan right now
POST /api/scan/{watchlist_id}           – trigger scan for one entry
POST /api/search                        – ad-hoc fli flight search (no DB)

All routes need a signed-in user. History and scans are scoped to the user's
own entries (someone else's entry is a 404); search results are shared.
"""

from fastapi import APIRouter, Depends, HTTPException
from pymongo import DESCENDING
from pymongo.database import Database

from app.api.deps import get_current_user
from app.db.mongo import PRICE_HISTORY, get_db, get_owned_watchlist, latest_snapshot, to_obj
from app.db.schemas import (
    PriceHistoryRead,
    ScanResult,
    skip_none,
    validate_airport,
    validate_cabin,
    validate_date,
    validate_stops,
)
from app.scheduler.scanner import scan_all_active, scan_single_entry
from app.services import search_cache
from app.services.fli_service import FlightSearchError, search_flights_on_date
from pydantic import BaseModel, Field, field_validator

router = APIRouter(tags=["results"])


# ── Price history ─────────────────────────────────────────────────────────────


@router.get("/api/results/{watchlist_id}", response_model=list[PriceHistoryRead])
def get_price_history(
    watchlist_id: int,
    limit: int = 30,
    user=Depends(get_current_user),
    db: Database = Depends(get_db),
):
    if not get_owned_watchlist(db, watchlist_id, user.id):
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    cursor = (
        db[PRICE_HISTORY]
        .find({"watchlist_id": watchlist_id})
        .sort("checked_at", DESCENDING)
        .limit(limit)
    )
    return [to_obj(d) for d in cursor]


@router.get("/api/results/{watchlist_id}/latest", response_model=PriceHistoryRead)
def get_latest_price(watchlist_id: int, user=Depends(get_current_user), db: Database = Depends(get_db)):
    if not get_owned_watchlist(db, watchlist_id, user.id):
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    snapshot = latest_snapshot(db, watchlist_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="No price history found for this entry")
    return snapshot


# ── Manual scan trigger ───────────────────────────────────────────────────────


@router.post("/api/scan", response_model=list[ScanResult])
def trigger_full_scan(user=Depends(get_current_user), db: Database = Depends(get_db)):
    """Runs the caller's active watchlist entries through fli immediately."""
    results = scan_all_active(db=db, user_id=user.id)
    return results


@router.post("/api/scan/{watchlist_id}", response_model=ScanResult)
def trigger_single_scan(watchlist_id: int, user=Depends(get_current_user), db: Database = Depends(get_db)):
    """Runs a single watchlist entry through fli immediately."""
    entry = get_owned_watchlist(db, watchlist_id, user.id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    return scan_single_entry(db, entry)


# ── Ad-hoc flight search ──────────────────────────────────────────────────────


class FlightSearchRequest(BaseModel):
    origin: str
    destination: str
    departure_date: str          # YYYY-MM-DD
    cabin_class: str = "ECONOMY"
    max_stops: str = "ANY"
    passengers: int = Field(default=1, ge=1, le=9)
    top_n: int = Field(default=5, ge=1, le=10)

    _airports = field_validator("origin", "destination")(skip_none(validate_airport))
    _date = field_validator("departure_date")(skip_none(validate_date))
    _cabin = field_validator("cabin_class")(skip_none(validate_cabin))
    _stops = field_validator("max_stops")(skip_none(validate_stops))


@router.post("/api/search", dependencies=[Depends(get_current_user)])
def ad_hoc_search(payload: FlightSearchRequest, db: Database = Depends(get_db)):
    """
    One-off flight search via fli. Not persisted, not linked to a watchlist.
    Great for testing the fli integration directly.
    """
    try:
        flights = search_flights_on_date(
            origin=payload.origin.upper(),
            destination=payload.destination.upper(),
            departure_date=payload.departure_date,
            cabin_class=payload.cabin_class.upper(),
            max_stops=payload.max_stops.upper(),
            passengers=payload.passengers,
            top_n=payload.top_n,
        )
    except FlightSearchError as exc:
        raise HTTPException(status_code=502, detail=f"Flight search failed: {exc}") from None
    # Warm the instant-search cache (same fli call, INR default currency).
    search_cache.store_flights(db, search_cache.SearchParams(
        origin=payload.origin.upper(),
        destination=payload.destination.upper(),
        departure_date=payload.departure_date,
        cabin_class=payload.cabin_class.upper(),
        max_stops=payload.max_stops.upper(),
        passengers=payload.passengers,
    ), flights)
    return {
        "origin": payload.origin.upper(),
        "destination": payload.destination.upper(),
        "departure_date": payload.departure_date,
        "count": len(flights),
        "flights": [
            {
                "price": f.price,
                "departure": f.departure,
                "arrival": f.arrival,
                "airline": f.airline,
                "flight_number": f.flight_number,
                "stops": f.stops,
                "duration_minutes": f.duration_minutes,
            }
            for f in flights
        ],
    }