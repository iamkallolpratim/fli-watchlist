"""
results.py – price history + manual scan trigger endpoints.

GET  /api/results/{watchlist_id}        – price history for one entry
GET  /api/results/{watchlist_id}/latest – latest price snapshot
POST /api/scan                          – trigger a full scan right now
POST /api/scan/{watchlist_id}           – trigger scan for one entry
POST /api/search                        – ad-hoc fli flight search (no DB)
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.models import PriceHistory, Watchlist, get_db
from app.db.schemas import PriceHistoryRead, ScanResult
from app.scheduler.scanner import scan_all_active, scan_single_entry
from app.services.fli_service import search_flights_on_date
from pydantic import BaseModel

router = APIRouter(tags=["results"])


# ── Price history ─────────────────────────────────────────────────────────────


@router.get("/api/results/{watchlist_id}", response_model=list[PriceHistoryRead])
def get_price_history(
    watchlist_id: int,
    limit: int = 30,
    db: Session = Depends(get_db),
):
    entry = db.get(Watchlist, watchlist_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    return (
        db.query(PriceHistory)
        .filter(PriceHistory.watchlist_id == watchlist_id)
        .order_by(PriceHistory.checked_at.desc())
        .limit(limit)
        .all()
    )


@router.get("/api/results/{watchlist_id}/latest", response_model=PriceHistoryRead)
def get_latest_price(watchlist_id: int, db: Session = Depends(get_db)):
    snapshot = (
        db.query(PriceHistory)
        .filter(PriceHistory.watchlist_id == watchlist_id)
        .order_by(PriceHistory.checked_at.desc())
        .first()
    )
    if not snapshot:
        raise HTTPException(status_code=404, detail="No price history found for this entry")
    return snapshot


# ── Manual scan trigger ───────────────────────────────────────────────────────


@router.post("/api/scan", response_model=list[ScanResult])
def trigger_full_scan(db: Session = Depends(get_db)):
    """Runs all active watchlist entries through fli immediately."""
    results = scan_all_active(db=db)
    return results


@router.post("/api/scan/{watchlist_id}", response_model=ScanResult)
def trigger_single_scan(watchlist_id: int, db: Session = Depends(get_db)):
    """Runs a single watchlist entry through fli immediately."""
    entry = db.get(Watchlist, watchlist_id)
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
    passengers: int = 1
    top_n: int = 5


@router.post("/api/search")
def ad_hoc_search(payload: FlightSearchRequest):
    """
    One-off flight search via fli. Not persisted, not linked to a watchlist.
    Great for testing the fli integration directly.
    """
    flights = search_flights_on_date(
        origin=payload.origin.upper(),
        destination=payload.destination.upper(),
        departure_date=payload.departure_date,
        cabin_class=payload.cabin_class.upper(),
        max_stops=payload.max_stops.upper(),
        passengers=payload.passengers,
        top_n=payload.top_n,
    )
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