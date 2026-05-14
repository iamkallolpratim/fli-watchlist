"""
predictions.py – ZeroLook-style fare prediction endpoints.

GET  /api/predict                – instant fare estimate (no fli call, <5ms)
GET  /api/predict/range          – estimate + date sweep over a range
POST /api/predict/retrain        – manually trigger model retraining
GET  /api/predict/model/status   – model health, training stats, MAE
GET  /api/predict/calibrate/{id} – compare prediction vs latest real price for a watchlist entry
"""

import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db.models import get_db
from app.services.fare_model import (
    FarePrediction,
    CalibrationResult,
    calibrate,
    predict_fare,
    train_model,
    _meta,
)

router = APIRouter(prefix="/api/predict", tags=["predictions"])
logger = logging.getLogger(__name__)


# ── Response schemas ──────────────────────────────────────────────────────────


class FarePredictionResponse(BaseModel):
    origin: str
    destination: str
    departure_date: str
    cabin_class: str
    passengers: int
    predicted_price: float
    currency: str
    confidence: str
    model_type: str
    advance_days: int
    cheapest_date_in_window: str | None
    date_price_estimates: list[dict]
    booking_url: str
    note: str


class ModelStatusResponse(BaseModel):
    trained_at: str | None
    n_samples: int
    model_type: str
    rmse: float | None
    mae: float | None
    model_file_exists: bool
    min_samples_needed: int


class RetrainResponse(BaseModel):
    status: str
    trained_at: str | None
    n_samples: int
    model_type: str
    rmse: float | None
    mae: float | None


class CalibrationResponse(BaseModel):
    origin: str
    destination: str
    departure_date: str
    predicted_price: float
    actual_price: float
    absolute_error: float
    relative_error_pct: float
    model_type: str
    verdict: str


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("", response_model=FarePredictionResponse)
def get_fare_prediction(
    origin: str = Query(..., min_length=3, max_length=3, description="IATA origin airport"),
    destination: str = Query(..., min_length=3, max_length=3, description="IATA destination airport"),
    departure_date: str = Query(..., description="YYYY-MM-DD"),
    cabin_class: str = Query(default="ECONOMY"),
    max_stops: str = Query(default="ANY"),
    passengers: int = Query(default=1, ge=1, le=9),
    currency: str = Query(default="INR"),
    db: Session = Depends(get_db),
):
    """
    Returns an instant fare estimate without calling fli or Google Flights.

    The model was trained on historical price_history rows from your watchlist
    scanner. Confidence is highest for routes you actively monitor.

    model_type:
      • "ml"        – GradientBoostingRegressor prediction
      • "heuristic" – median + advance-purchase curve (fewer than 50 training rows)
      • "no_data"   – route has no history; use /api/search for a live fetch
    """
    pred = predict_fare(
        origin=origin.upper(),
        destination=destination.upper(),
        departure_date=departure_date,
        cabin_class=cabin_class.upper(),
        max_stops=max_stops.upper(),
        passengers=passengers,
        currency=currency.upper(),
        db_session=db,
    )

    note = _confidence_note(pred)

    return FarePredictionResponse(
        **pred.__dict__,
        note=note,
    )


@router.get("/range", response_model=FarePredictionResponse)
def get_fare_prediction_range(
    origin: str = Query(..., min_length=3, max_length=3),
    destination: str = Query(..., min_length=3, max_length=3),
    date_range_start: str = Query(..., description="YYYY-MM-DD"),
    date_range_end: str = Query(..., description="YYYY-MM-DD"),
    cabin_class: str = Query(default="ECONOMY"),
    max_stops: str = Query(default="ANY"),
    passengers: int = Query(default=1, ge=1, le=9),
    currency: str = Query(default="INR"),
    db: Session = Depends(get_db),
):
    """
    Sweep a date range and return:
      • estimated price for every date in the window
      • the predicted cheapest departure date
      • a booking URL pre-filled for that date

    This is the ZeroLook "estimate without computing every combination"
    feature — all dates are priced in one shot using the ML model.
    """
    try:
        start = date.fromisoformat(date_range_start)
        end = date.fromisoformat(date_range_end)
    except ValueError:
        raise HTTPException(status_code=422, detail="Dates must be YYYY-MM-DD")

    if end < start:
        raise HTTPException(status_code=422, detail="date_range_end must be >= date_range_start")

    if (end - start).days > 90:
        raise HTTPException(status_code=422, detail="Date range cannot exceed 90 days")

    pred = predict_fare(
        origin=origin.upper(),
        destination=destination.upper(),
        departure_date=date_range_start,
        cabin_class=cabin_class.upper(),
        max_stops=max_stops.upper(),
        passengers=passengers,
        currency=currency.upper(),
        date_range_end=date_range_end,
        db_session=db,
    )

    note = _confidence_note(pred)

    return FarePredictionResponse(
        **pred.__dict__,
        note=note,
    )


@router.post("/retrain", response_model=RetrainResponse)
def retrain_model(db: Session = Depends(get_db)):
    """
    Manually trigger model retraining on all accumulated price_history data.
    The cron scanner calls this automatically after each sweep.
    Returns training stats (RMSE, MAE, sample count).
    """
    logger.info("Manual model retraining requested via API")
    meta = train_model(db)
    return RetrainResponse(
        status="ok" if meta.get("model_type") not in ("error", "none") else "error",
        trained_at=meta.get("trained_at"),
        n_samples=meta.get("n_samples", 0),
        model_type=meta.get("model_type", "none"),
        rmse=meta.get("rmse"),
        mae=meta.get("mae"),
    )


@router.get("/model/status", response_model=ModelStatusResponse)
def get_model_status():
    """
    Returns current model health: when it was trained, how many samples,
    validation RMSE/MAE, and whether the model file exists on disk.
    """
    from app.services.fare_model import MODEL_PATH, MIN_ROWS_FOR_MODEL
    meta = _meta()
    return ModelStatusResponse(
        trained_at=meta.get("trained_at"),
        n_samples=meta.get("n_samples", 0),
        model_type=meta.get("model_type", "none"),
        rmse=meta.get("rmse"),
        mae=meta.get("mae"),
        model_file_exists=MODEL_PATH.exists(),
        min_samples_needed=MIN_ROWS_FOR_MODEL,
    )


@router.get("/calibrate/{watchlist_id}", response_model=CalibrationResponse)
def calibrate_against_watchlist(
    watchlist_id: int,
    db: Session = Depends(get_db),
):
    """
    Compare the model's prediction against the most recent real fli price
    for a watchlist entry. Use this to monitor model accuracy over time.

    Returns absolute_error and relative_error_pct.
    Logs the result so you can track MAE across all routes.
    """
    from app.db.models import PriceHistory, Watchlist

    entry = db.get(Watchlist, watchlist_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")

    latest = (
        db.query(PriceHistory)
        .filter(PriceHistory.watchlist_id == watchlist_id)
        .order_by(PriceHistory.checked_at.desc())
        .first()
    )
    if not latest or not latest.cheapest_price:
        raise HTTPException(
            status_code=404,
            detail="No price history found — run POST /api/scan/{id} first",
        )

    result = calibrate(
        origin=entry.origin,
        destination=entry.destination,
        departure_date=latest.best_date or entry.date_range_start,
        actual_price=latest.cheapest_price,
        cabin_class=entry.cabin_class,
        max_stops=entry.max_stops,
        passengers=entry.passengers,
        currency=getattr(entry, "currency", "INR"),
        db_session=db,
    )

    verdict = _calibration_verdict(result.relative_error_pct)

    return CalibrationResponse(
        **result.__dict__,
        verdict=verdict,
    )


# ── Helpers ───────────────────────────────────────────────────────────────────


def _confidence_note(pred: FarePrediction) -> str:
    if pred.model_type == "no_data":
        return (
            "No historical data for this route. Add it to your watchlist and "
            "run a scan to start building the model. Use POST /api/search for a live price."
        )
    if pred.model_type == "heuristic":
        return (
            f"Estimated from route median (not enough data for ML yet — "
            f"need 50+ samples, currently training). "
            f"Add this route to your watchlist and scan regularly to improve accuracy."
        )
    if pred.confidence == "low":
        return (
            "Low confidence: departure is less than 7 days away. "
            "Last-minute fares are volatile — verify with a live search."
        )
    if pred.confidence == "medium":
        return "Moderate confidence. Consider verifying with a live search for final booking."
    return "High confidence estimate based on trained fare patterns for this route."


def _calibration_verdict(rel_err: float) -> str:
    if rel_err < 5:
        return "Excellent — prediction within 5% of actual fare"
    if rel_err < 15:
        return "Good — prediction within 15% of actual fare"
    if rel_err < 30:
        return "Fair — consider retraining with POST /api/predict/retrain"
    return "Poor — route may have unusual pricing; collect more samples"