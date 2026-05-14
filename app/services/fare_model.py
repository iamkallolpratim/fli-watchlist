"""
fare_model.py – Lightweight fare predictor (ZeroLook-style).

Architecture mirrors ZeroLook's three pillars:
  01 · ML MODEL      – gradient-boosted trees trained on price_history rows
  02 · STABLE RULES  – feature engineering captures advance-purchase, DoW,
                       seasonality, and route effects that don't change daily
  03 · LIVE SAMPLING – cron writes new fli prices → model auto-retrains

Flow:
  predict_fare()  → instant estimate, no fli call, <5 ms
  train_model()   → called after each cron scan; reads all price_history rows
  calibrate()     → compares latest prediction vs live price; logs MAE

The model is persisted as a joblib file so it survives restarts.
Falls back to a simple median heuristic when not enough data exists yet.
"""

from __future__ import annotations

import json
import logging
import math
import os
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── Paths ─────────────────────────────────────────────────────────────────────

MODEL_DIR = Path(os.getenv("MODEL_DIR", "./models"))
MODEL_PATH = MODEL_DIR / "fare_model.joblib"
SCALER_PATH = MODEL_DIR / "fare_scaler.joblib"
META_PATH = MODEL_DIR / "fare_model_meta.json"

MODEL_DIR.mkdir(parents=True, exist_ok=True)

# Minimum training rows before we trust the model over the heuristic
MIN_ROWS_FOR_MODEL = 50


# ── Feature engineering ───────────────────────────────────────────────────────

def _route_hash(origin: str, destination: str) -> int:
    """Stable integer ID for a route — avoids one-hot explosion."""
    return hash(f"{origin.upper()}_{destination.upper()}") % (10 ** 6)


def _advance_days(departure_date: str, reference: date | None = None) -> int:
    """Days between today (or reference) and the departure date."""
    ref = reference or date.today()
    dep = date.fromisoformat(departure_date)
    return max((dep - ref).days, 0)


def _advance_bucket(days: int) -> int:
    """
    Discretise advance-purchase into stable pricing bands.
    Mirrors common fare-rule advance-purchase thresholds:
      0-2d  → last-minute (often expensive or cheap unsold seats)
      3-6d  → 1 week out
      7-13d → 2 weeks out
      14-20d → 3 weeks out
      21-29d → ~1 month
      30-44d → 6 weeks
      45-59d → 2 months
      60+   → early bird
    """
    thresholds = [3, 7, 14, 21, 30, 45, 60]
    for i, t in enumerate(thresholds):
        if days < t:
            return i
    return len(thresholds)


def _season(month: int) -> int:
    """0=off-peak, 1=shoulder, 2=peak."""
    if month in (6, 7, 8, 12):
        return 2   # summer + Christmas
    if month in (3, 4, 10, 11):
        return 1   # spring / autumn
    return 0


CABIN_RANKS = {"ECONOMY": 0, "PREMIUM_ECONOMY": 1, "BUSINESS": 2, "FIRST": 3}
STOP_RANKS = {"NON_STOP": 0, "ONE_STOP": 1, "ANY": 2, "TWO_PLUS_STOPS": 2}


def build_features(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    reference_date: date | None = None,
) -> list[float]:
    """
    Build a fixed-length numeric feature vector for one (route, date, cabin) query.

    Features (12 total):
      0  route_hash          – stable integer id for origin+destination pair
      1  advance_days        – raw days until departure
      2  advance_bucket      – discretised advance-purchase band (0-7)
      3  day_of_week         – 0=Mon … 6=Sun
      4  month               – 1-12
      5  season              – 0=off-peak, 1=shoulder, 2=peak
      6  is_weekend_dep      – 1 if departure on Fri/Sat/Sun
      7  cabin_rank          – 0=ECONOMY … 3=FIRST
      8  stop_rank           – 0=non-stop, 1=one-stop, 2=any
      9  passengers          – count (affects price linearly)
     10  is_domestic         – 1 if same 2-char country prefix (heuristic)
     11  quarter             – 1-4
    """
    dep = date.fromisoformat(departure_date)
    adv = _advance_days(departure_date, reference_date)

    # Domestic heuristic: airports in the same country share a 2-letter prefix
    # in the IATA code family (very rough — good enough as a signal)
    is_domestic = int(origin[:2].upper() == destination[:2].upper())

    return [
        float(_route_hash(origin, destination)),
        float(adv),
        float(_advance_bucket(adv)),
        float(dep.weekday()),
        float(dep.month),
        float(_season(dep.month)),
        float(1 if dep.weekday() in (4, 5, 6) else 0),
        float(CABIN_RANKS.get(cabin_class.upper(), 0)),
        float(STOP_RANKS.get(max_stops.upper(), 2)),
        float(passengers),
        float(is_domestic),
        float((dep.month - 1) // 3 + 1),
    ]


# ── Data loading ──────────────────────────────────────────────────────────────

def _load_training_data(db_session) -> tuple[list[list[float]], list[float]]:
    """
    Read all price_history rows, unpack raw_results JSON arrays, and build
    (features, target_price) pairs.

    Each raw_results entry looks like:
      [{"date": "2026-06-12", "price": 4500.0, "currency": "INR"}, ...]
    """
    from app.db.models import PriceHistory, Watchlist

    rows = db_session.query(PriceHistory, Watchlist).join(
        Watchlist, PriceHistory.watchlist_id == Watchlist.id
    ).all()

    X: list[list[float]] = []
    y: list[float] = []
    reference_recorded_at: list[date] = []

    for ph, wl in rows:
        if not ph.raw_results:
            continue
        try:
            date_prices = json.loads(ph.raw_results)
        except (json.JSONDecodeError, TypeError):
            continue

        for dp in date_prices:
            try:
                price = float(dp["price"])
                dep_date = dp["date"]
                if price <= 0:
                    continue
                feat = build_features(
                    origin=wl.origin,
                    destination=wl.destination,
                    departure_date=dep_date,
                    cabin_class=wl.cabin_class,
                    max_stops=wl.max_stops,
                    passengers=wl.passengers,
                    reference_date=ph.checked_at.date() if ph.checked_at else None,
                )
                X.append(feat)
                y.append(price)
            except Exception:
                continue

    logger.info("Loaded %d training samples from %d price_history rows", len(X), len(rows))
    return X, y


# ── Model training ────────────────────────────────────────────────────────────

def train_model(db_session) -> dict:
    """
    Train (or retrain) the fare predictor on all available price_history data.
    Returns a metadata dict with training stats.

    Uses GradientBoostingRegressor (scikit-learn) — fast, accurate, no GPU needed.
    Falls back gracefully if sklearn is not installed.
    """
    X, y = _load_training_data(db_session)

    meta = {
        "trained_at": datetime.utcnow().isoformat(),
        "n_samples": len(X),
        "model_type": "none",
        "rmse": None,
        "mae": None,
    }

    if len(X) < MIN_ROWS_FOR_MODEL:
        logger.warning(
            "Only %d training samples — need %d before fitting model. "
            "Using median heuristic for now.",
            len(X), MIN_ROWS_FOR_MODEL,
        )
        meta["model_type"] = "heuristic"
        META_PATH.write_text(json.dumps(meta))
        return meta

    try:
        from sklearn.ensemble import GradientBoostingRegressor
        from sklearn.model_selection import train_test_split
        from sklearn.preprocessing import StandardScaler
        import joblib
        import numpy as np

        X_arr = np.array(X, dtype=float)
        y_arr = np.array(y, dtype=float)

        X_train, X_val, y_train, y_val = train_test_split(
            X_arr, y_arr, test_size=0.15, random_state=42
        )

        scaler = StandardScaler()
        X_train_s = scaler.fit_transform(X_train)
        X_val_s = scaler.transform(X_val)

        model = GradientBoostingRegressor(
            n_estimators=200,
            max_depth=5,
            learning_rate=0.08,
            subsample=0.8,
            min_samples_leaf=5,
            random_state=42,
        )
        model.fit(X_train_s, y_train)

        preds = model.predict(X_val_s)
        rmse = float(np.sqrt(np.mean((preds - y_val) ** 2)))
        mae = float(np.mean(np.abs(preds - y_val)))

        joblib.dump(model, MODEL_PATH)
        joblib.dump(scaler, SCALER_PATH)

        meta.update({
            "model_type": "GradientBoostingRegressor",
            "rmse": round(rmse, 2),
            "mae": round(mae, 2),
            "n_features": X_arr.shape[1],
        })
        META_PATH.write_text(json.dumps(meta))

        logger.info(
            "Model trained: %d samples, RMSE=%.1f, MAE=%.1f",
            len(X), rmse, mae,
        )
        return meta

    except ImportError:
        logger.warning("scikit-learn not installed — falling back to statistical heuristic")
        meta["model_type"] = "heuristic"
        META_PATH.write_text(json.dumps(meta))
        return meta

    except Exception as exc:
        logger.error("Model training failed: %s", exc, exc_info=True)
        meta["model_type"] = "error"
        meta["error"] = str(exc)
        META_PATH.write_text(json.dumps(meta))
        return meta


# ── Inference ─────────────────────────────────────────────────────────────────

@dataclass
class FarePrediction:
    origin: str
    destination: str
    departure_date: str
    cabin_class: str
    passengers: int
    predicted_price: float
    currency: str
    confidence: str          # "high" | "medium" | "low"
    model_type: str          # "ml" | "heuristic" | "no_data"
    advance_days: int
    cheapest_date_in_window: str | None
    date_price_estimates: list[dict]   # [{date, estimated_price}] for date range
    booking_url: str


def _load_model_and_scaler():
    """Load cached model + scaler from disk. Returns (model, scaler) or (None, None)."""
    try:
        import joblib
        if MODEL_PATH.exists() and SCALER_PATH.exists():
            model = joblib.load(MODEL_PATH)
            scaler = joblib.load(SCALER_PATH)
            return model, scaler
    except Exception as exc:
        logger.warning("Could not load model from disk: %s", exc)
    return None, None


def _meta() -> dict:
    try:
        return json.loads(META_PATH.read_text()) if META_PATH.exists() else {}
    except Exception:
        return {}


def _heuristic_price(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str,
    db_session,
) -> float | None:
    """
    Statistical fallback: median of all historical prices for this route.
    No ML required.
    """
    from app.db.models import PriceHistory, Watchlist

    rows = (
        db_session.query(PriceHistory)
        .join(Watchlist, PriceHistory.watchlist_id == Watchlist.id)
        .filter(
            Watchlist.origin == origin.upper(),
            Watchlist.destination == destination.upper(),
            Watchlist.cabin_class == cabin_class.upper(),
        )
        .all()
    )

    prices = [r.cheapest_price for r in rows if r.cheapest_price and r.cheapest_price > 0]
    if not prices:
        return None

    # Apply a simple advance-purchase multiplier to the median
    adv = _advance_days(departure_date)
    base = statistics.median(prices)
    # Rough advance-purchase curve: last-minute ~+20%, early-bird ~-10%
    if adv < 7:
        multiplier = 1.20
    elif adv < 14:
        multiplier = 1.10
    elif adv < 30:
        multiplier = 1.00
    elif adv < 60:
        multiplier = 0.95
    else:
        multiplier = 0.90

    return round(base * multiplier, 2)


def predict_fare(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
    date_range_end: str | None = None,   # if set, estimate a range of dates too
    db_session=None,
) -> FarePrediction:
    """
    Return an instant fare estimate without calling fli.

    Tries in order:
      1. Trained ML model (GradientBoostingRegressor)
      2. Statistical heuristic (route median + advance-purchase curve)
      3. Returns confidence="no_data" if neither is possible
    """
    from app.services.fli_service import build_google_flights_url

    adv = _advance_days(departure_date)
    meta = _meta()
    model, scaler = _load_model_and_scaler()

    predicted_price: float | None = None
    model_type = "no_data"
    confidence = "low"

    # ── Try ML model ──────────────────────────────────────────────────────────
    if model is not None and scaler is not None:
        try:
            import numpy as np
            feat = build_features(origin, destination, departure_date, cabin_class, max_stops, passengers)
            X = scaler.transform(np.array([feat]))
            raw_pred = float(model.predict(X)[0])
            predicted_price = max(round(raw_pred, 2), 0)
            model_type = "ml"
            # Confidence based on advance days (model is less sure for last-minute)
            if adv >= 14:
                confidence = "high"
            elif adv >= 7:
                confidence = "medium"
            else:
                confidence = "low"
            logger.info("ML prediction for %s->%s on %s: %.0f", origin, destination, departure_date, predicted_price)
        except Exception as exc:
            logger.warning("ML prediction failed, falling back to heuristic: %s", exc)

    # ── Heuristic fallback ────────────────────────────────────────────────────
    if predicted_price is None and db_session is not None:
        predicted_price = _heuristic_price(origin, destination, departure_date, cabin_class, db_session)
        if predicted_price is not None:
            model_type = "heuristic"
            confidence = "medium" if adv >= 14 else "low"

    if predicted_price is None:
        predicted_price = 0.0
        model_type = "no_data"
        confidence = "low"

    # ── Date-range estimates ──────────────────────────────────────────────────
    # If date_range_end provided, estimate prices across the window and find
    # the predicted cheapest date — the ZeroLook "find best date" feature.
    date_price_estimates: list[dict] = []
    cheapest_date: str | None = None

    if date_range_end and model is not None and scaler is not None:
        try:
            import numpy as np
            start = date.fromisoformat(departure_date)
            end = date.fromisoformat(date_range_end)
            current = start
            feats = []
            dates = []
            while current <= end:
                ds = current.strftime("%Y-%m-%d")
                feats.append(build_features(origin, destination, ds, cabin_class, max_stops, passengers))
                dates.append(ds)
                current += timedelta(days=1)

            if feats:
                X_range = scaler.transform(np.array(feats))
                preds = model.predict(X_range)
                date_price_estimates = [
                    {"date": d, "estimated_price": round(max(p, 0), 2)}
                    for d, p in zip(dates, preds)
                ]
                best = min(date_price_estimates, key=lambda x: x["estimated_price"])
                cheapest_date = best["date"]
                # Override the single-date prediction with the range's cheapest
                predicted_price = best["estimated_price"]
        except Exception as exc:
            logger.warning("Date-range estimation failed: %s", exc)

    booking_url = build_google_flights_url(
        origin=origin,
        destination=destination,
        departure_date=cheapest_date or departure_date,
        cabin_class=cabin_class,
        passengers=passengers,
        currency=currency,
    )

    return FarePrediction(
        origin=origin.upper(),
        destination=destination.upper(),
        departure_date=cheapest_date or departure_date,
        cabin_class=cabin_class.upper(),
        passengers=passengers,
        predicted_price=predicted_price,
        currency=currency.upper(),
        confidence=confidence,
        model_type=model_type,
        advance_days=adv,
        cheapest_date_in_window=cheapest_date,
        date_price_estimates=date_price_estimates,
        booking_url=booking_url,
    )


# ── Calibration ───────────────────────────────────────────────────────────────

@dataclass
class CalibrationResult:
    origin: str
    destination: str
    departure_date: str
    predicted_price: float
    actual_price: float
    absolute_error: float
    relative_error_pct: float
    model_type: str


def calibrate(
    origin: str,
    destination: str,
    departure_date: str,
    actual_price: float,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
    db_session=None,
) -> CalibrationResult:
    """
    Compare the model's prediction against a freshly-fetched live price.
    Called automatically by the scanner cron after each real fli fetch.
    Logs MAE so you can track model quality over time.
    """
    pred = predict_fare(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        cabin_class=cabin_class,
        max_stops=max_stops,
        passengers=passengers,
        currency=currency,
        db_session=db_session,
    )

    abs_err = abs(pred.predicted_price - actual_price)
    rel_err = (abs_err / actual_price * 100) if actual_price > 0 else 0.0

    logger.info(
        "Calibration %s->%s on %s: predicted=%.0f actual=%.0f "
        "abs_err=%.0f rel_err=%.1f%% model=%s",
        origin, destination, departure_date,
        pred.predicted_price, actual_price,
        abs_err, rel_err, pred.model_type,
    )

    return CalibrationResult(
        origin=origin,
        destination=destination,
        departure_date=departure_date,
        predicted_price=pred.predicted_price,
        actual_price=actual_price,
        absolute_error=round(abs_err, 2),
        relative_error_pct=round(rel_err, 2),
        model_type=pred.model_type,
    )