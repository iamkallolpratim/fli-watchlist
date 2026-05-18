"""
fare_model.py – Lightweight fare predictor (ZeroLook-style).

Architecture mirrors ZeroLook's three pillars:
  01 · ML MODEL      – gradient-boosted trees trained on price_history rows
  02 · STABLE RULES  – feature engineering captures advance-purchase, DoW,
                       seasonality, and route effects that don't change daily
  03 · LIVE SAMPLING – cron writes new fli prices → model auto-retrains

Feature vector (14 features — v2 adds route price scale):
  0   route_hash          – stable integer id for origin+destination pair
  1   advance_days        – raw days until departure
  2   advance_bucket      – discretised advance-purchase band (0-7)
  3   day_of_week         – 0=Mon … 6=Sun
  4   month               – 1-12
  5   season              – 0=off-peak, 1=shoulder, 2=peak
  6   is_weekend_dep      – 1 if departure on Fri/Sat/Sun
  7   cabin_rank          – 0=ECONOMY … 3=FIRST
  8   stop_rank           – 0=non-stop, 1=one-stop, 2=any
  9   passengers          – count
  10  is_domestic         – 1 if same 2-char country prefix (heuristic)
  11  quarter             – 1-4
  12  route_median_price  – historical median fare for this route
                           KEY FIX: anchors predictions to the right price tier
                           so JFK->LHR (~₹35k) isn't conflated with BOM->DEL (~₹5k)
  13  route_log_median    – log(route_median+1) — helps GBT learn multiplicative
                           relationships (% change in price vs absolute change)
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

logger = logging.getLogger(__name__)

# ── Paths ─────────────────────────────────────────────────────────────────────

MODEL_DIR = Path(os.getenv("MODEL_DIR", "./models"))
MODEL_PATH          = MODEL_DIR / "fare_model.joblib"
SCALER_PATH         = MODEL_DIR / "fare_scaler.joblib"
META_PATH           = MODEL_DIR / "fare_model_meta.json"
ROUTE_REGISTRY_PATH = MODEL_DIR / "route_price_registry.json"

MODEL_DIR.mkdir(parents=True, exist_ok=True)

MIN_ROWS_FOR_MODEL = 50

# In-process cache — populated at train time, reloaded at startup
_route_registry: dict[str, float] = {}


# ── Route price registry ──────────────────────────────────────────────────────

def _registry_key(origin: str, destination: str) -> str:
    return f"{origin.upper()}_{destination.upper()}"


def _load_route_registry() -> dict[str, float]:
    """Read route→median_price from disk into the in-process cache."""
    global _route_registry
    try:
        if ROUTE_REGISTRY_PATH.exists():
            _route_registry = json.loads(ROUTE_REGISTRY_PATH.read_text())
            logger.info("Route price registry loaded: %d routes", len(_route_registry))
        else:
            _route_registry = {}
    except Exception as exc:
        logger.warning("Could not load route registry: %s", exc)
        _route_registry = {}
    return _route_registry


def _save_route_registry(registry: dict[str, float]) -> None:
    global _route_registry
    _route_registry = registry
    ROUTE_REGISTRY_PATH.write_text(json.dumps(registry, indent=2))
    logger.info("Route price registry saved: %d routes", len(registry))


def _get_route_median(origin: str, destination: str) -> float:
    """
    Return historical median price for a route.
    Falls back to global median for unseen routes so predictions are
    at least in the right order of magnitude.
    """
    global _route_registry
    if not _route_registry:
        _load_route_registry()

    key = _registry_key(origin, destination)
    if key in _route_registry:
        return float(_route_registry[key])

    # Unseen route: use global median as a prior
    if _route_registry:
        return float(statistics.median(_route_registry.values()))

    return 0.0


def _build_route_registry(rows: list) -> dict[str, float]:
    """
    Compute median price per route from all (PriceHistory, Watchlist) rows.
    Called once at the start of train_model().
    """
    from collections import defaultdict
    route_prices: dict[str, list[float]] = defaultdict(list)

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
                if price > 0:
                    route_prices[_registry_key(wl.origin, wl.destination)].append(price)
            except Exception:
                continue

    registry = {
        key: round(statistics.median(prices), 2)
        for key, prices in route_prices.items()
        if prices
    }
    if registry:
        logger.info(
            "Route registry built: %d routes | price range ₹%.0f – ₹%.0f | median ₹%.0f",
            len(registry),
            min(registry.values()),
            max(registry.values()),
            statistics.median(registry.values()),
        )
    return registry


# ── Feature engineering ───────────────────────────────────────────────────────

def _route_hash(origin: str, destination: str) -> int:
    return hash(f"{origin.upper()}_{destination.upper()}") % (10 ** 6)


def _advance_days(departure_date: str, reference: date | None = None) -> int:
    ref = reference or date.today()
    dep = date.fromisoformat(departure_date)
    return max((dep - ref).days, 0)


def _advance_bucket(days: int) -> int:
    thresholds = [3, 7, 14, 21, 30, 45, 60]
    for i, t in enumerate(thresholds):
        if days < t:
            return i
    return len(thresholds)


def _season(month: int) -> int:
    if month in (6, 7, 8, 12):
        return 2
    if month in (3, 4, 10, 11):
        return 1
    return 0


CABIN_RANKS = {"ECONOMY": 0, "PREMIUM_ECONOMY": 1, "BUSINESS": 2, "FIRST": 3}
STOP_RANKS  = {"NON_STOP": 0, "ONE_STOP": 1, "ANY": 2, "TWO_PLUS_STOPS": 2}


def build_features(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    reference_date: date | None = None,
    route_median: float | None = None,
) -> list[float]:
    """
    Build a 14-element numeric feature vector.

    route_median — pass explicitly during training (fast, no disk read).
    Leave as None during prediction; will be looked up from in-process cache.
    """
    dep = date.fromisoformat(departure_date)
    adv = _advance_days(departure_date, reference_date)
    is_domestic = int(origin[:2].upper() == destination[:2].upper())

    if route_median is None:
        route_median = _get_route_median(origin, destination)
    log_median = math.log1p(route_median)

    return [
        float(_route_hash(origin, destination)),         # 0  route identity
        float(adv),                                       # 1  advance days
        float(_advance_bucket(adv)),                      # 2  advance bucket
        float(dep.weekday()),                             # 3  day of week
        float(dep.month),                                 # 4  month
        float(_season(dep.month)),                        # 5  season
        float(1 if dep.weekday() in (4, 5, 6) else 0),   # 6  weekend flag
        float(CABIN_RANKS.get(cabin_class.upper(), 0)),   # 7  cabin
        float(STOP_RANKS.get(max_stops.upper(), 2)),      # 8  stops
        float(passengers),                                # 9  pax count
        float(is_domestic),                               # 10 domestic flag
        float((dep.month - 1) // 3 + 1),                 # 11 quarter
        float(route_median),                              # 12 route price scale ← KEY
        float(log_median),                                # 13 log price scale  ← KEY
    ]


# ── Data loading ──────────────────────────────────────────────────────────────

def _load_training_data(db_session) -> tuple[list[list[float]], list[float]]:
    from app.db.models import PriceHistory, Watchlist

    rows = db_session.query(PriceHistory, Watchlist).join(
        Watchlist, PriceHistory.watchlist_id == Watchlist.id
    ).all()

    # Build registry first so features 12-13 are correct for every row
    registry = _build_route_registry(rows)
    _save_route_registry(registry)

    global_median = statistics.median(registry.values()) if registry else 0.0

    X: list[list[float]] = []
    y: list[float] = []

    for ph, wl in rows:
        if not ph.raw_results:
            continue
        try:
            date_prices = json.loads(ph.raw_results)
        except (json.JSONDecodeError, TypeError):
            continue

        route_median = registry.get(_registry_key(wl.origin, wl.destination), global_median)

        for dp in date_prices:
            try:
                price    = float(dp["price"])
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
                    route_median=route_median,
                )
                X.append(feat)
                y.append(price)
            except Exception:
                continue

    logger.info("Loaded %d training samples from %d rows", len(X), len(rows))
    return X, y


# ── Model training ────────────────────────────────────────────────────────────

def train_model(db_session) -> dict:
    X, y = _load_training_data(db_session)

    meta = {
        "trained_at": datetime.utcnow().isoformat(),
        "n_samples": len(X),
        "model_type": "none",
        "rmse": None,
        "mae": None,
        "n_features": 14,
    }

    if len(X) < MIN_ROWS_FOR_MODEL:
        logger.warning("Only %d samples — need %d. Using heuristic.", len(X), MIN_ROWS_FOR_MODEL)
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
        X_val_s   = scaler.transform(X_val)

        model = GradientBoostingRegressor(
            n_estimators=300,
            max_depth=5,
            learning_rate=0.08,
            subsample=0.8,
            min_samples_leaf=5,
            random_state=42,
        )
        model.fit(X_train_s, y_train)

        preds = model.predict(X_val_s)
        rmse  = float(np.sqrt(np.mean((preds - y_val) ** 2)))
        mae   = float(np.mean(np.abs(preds - y_val)))

        # Log feature importances — verify route_median_price is near the top
        feature_names = [
            "route_hash", "advance_days", "advance_bucket", "day_of_week",
            "month", "season", "is_weekend", "cabin_rank", "stop_rank",
            "passengers", "is_domestic", "quarter",
            "route_median_price", "route_log_median",
        ]
        importances = model.feature_importances_
        logger.info("Top feature importances:")
        for name, imp in sorted(zip(feature_names, importances), key=lambda x: -x[1])[:6]:
            logger.info("  %-22s %.4f", name, imp)

        joblib.dump(model, MODEL_PATH)
        joblib.dump(scaler, SCALER_PATH)

        meta.update({
            "model_type": "GradientBoostingRegressor",
            "rmse": round(rmse, 2),
            "mae":  round(mae, 2),
            "n_features": int(X_arr.shape[1]),
            "feature_importances": {
                n: round(float(i), 4) for n, i in zip(feature_names, importances)
            },
        })
        META_PATH.write_text(json.dumps(meta))
        logger.info("Model trained: %d samples, RMSE=%.1f, MAE=%.1f", len(X), rmse, mae)
        return meta

    except ImportError:
        logger.warning("scikit-learn not installed — using heuristic")
        meta["model_type"] = "heuristic"
        META_PATH.write_text(json.dumps(meta))
        return meta

    except Exception as exc:
        logger.error("Training failed: %s", exc, exc_info=True)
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
    confidence: str
    model_type: str
    advance_days: int
    cheapest_date_in_window: str | None
    date_price_estimates: list[dict]
    booking_url: str


def _load_model_and_scaler():
    try:
        import joblib
        if MODEL_PATH.exists() and SCALER_PATH.exists():
            return joblib.load(MODEL_PATH), joblib.load(SCALER_PATH)
    except Exception as exc:
        logger.warning("Could not load model: %s", exc)
    return None, None


def _meta() -> dict:
    try:
        return json.loads(META_PATH.read_text()) if META_PATH.exists() else {}
    except Exception:
        return {}


def _heuristic_price(
    origin: str, destination: str, departure_date: str,
    cabin_class: str, db_session,
) -> float | None:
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

    adv  = _advance_days(departure_date)
    base = statistics.median(prices)
    mult = 1.20 if adv < 7 else 1.10 if adv < 14 else 1.00 if adv < 30 else 0.95 if adv < 60 else 0.90
    return round(base * mult, 2)


def predict_fare(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
    date_range_end: str | None = None,
    db_session=None,
) -> FarePrediction:
    from app.services.fli_service import build_google_flights_url

    adv = _advance_days(departure_date)
    model, scaler = _load_model_and_scaler()

    predicted_price: float | None = None
    model_type = "no_data"
    confidence = "low"

    if model is not None and scaler is not None:
        try:
            import numpy as np
            route_med = _get_route_median(origin, destination)
            feat = build_features(
                origin, destination, departure_date,
                cabin_class, max_stops, passengers,
                route_median=route_med,
            )
            X = scaler.transform(np.array([feat]))
            predicted_price = max(round(float(model.predict(X)[0]), 2), 0)
            model_type = "ml"
            confidence = "high" if adv >= 14 else ("medium" if adv >= 7 else "low")
            logger.info(
                "ML prediction %s->%s on %s: %.0f (route_median=%.0f)",
                origin, destination, departure_date, predicted_price, route_med,
            )
        except Exception as exc:
            logger.warning("ML prediction failed: %s", exc)

    if predicted_price is None and db_session is not None:
        predicted_price = _heuristic_price(origin, destination, departure_date, cabin_class, db_session)
        if predicted_price is not None:
            model_type = "heuristic"
            confidence = "medium" if adv >= 14 else "low"

    if predicted_price is None:
        predicted_price = 0.0
        model_type = "no_data"
        confidence = "low"

    # ── Date-range sweep ──────────────────────────────────────────────────────
    date_price_estimates: list[dict] = []
    cheapest_date: str | None = None

    if date_range_end and model is not None and scaler is not None:
        try:
            import numpy as np
            start, end = date.fromisoformat(departure_date), date.fromisoformat(date_range_end)
            current = start
            feats, dates = [], []
            route_med = _get_route_median(origin, destination)
            while current <= end:
                ds = current.strftime("%Y-%m-%d")
                feats.append(build_features(
                    origin, destination, ds,
                    cabin_class, max_stops, passengers,
                    route_median=route_med,
                ))
                dates.append(ds)
                current += timedelta(days=1)

            if feats:
                preds = model.predict(scaler.transform(np.array(feats)))
                date_price_estimates = [
                    {"date": d, "estimated_price": round(max(p, 0), 2)}
                    for d, p in zip(dates, preds)
                ]
                best = min(date_price_estimates, key=lambda x: x["estimated_price"])
                cheapest_date   = best["date"]
                predicted_price = best["estimated_price"]
        except Exception as exc:
            logger.warning("Date-range estimation failed: %s", exc)

    booking_url = build_google_flights_url(
        origin=origin, destination=destination,
        departure_date=cheapest_date or departure_date,
        cabin_class=cabin_class, passengers=passengers, currency=currency,
    )

    return FarePrediction(
        origin=origin.upper(), destination=destination.upper(),
        departure_date=cheapest_date or departure_date,
        cabin_class=cabin_class.upper(), passengers=passengers,
        predicted_price=predicted_price, currency=currency.upper(),
        confidence=confidence, model_type=model_type, advance_days=adv,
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
    origin: str, destination: str, departure_date: str,
    actual_price: float, cabin_class: str = "ECONOMY",
    max_stops: str = "ANY", passengers: int = 1,
    currency: str = "INR", db_session=None,
) -> CalibrationResult:
    pred = predict_fare(
        origin=origin, destination=destination,
        departure_date=departure_date,
        cabin_class=cabin_class, max_stops=max_stops,
        passengers=passengers, currency=currency,
        db_session=db_session,
    )
    abs_err = abs(pred.predicted_price - actual_price)
    rel_err = (abs_err / actual_price * 100) if actual_price > 0 else 0.0
    logger.info(
        "Calibration %s->%s on %s: predicted=%.0f actual=%.0f "
        "abs_err=%.0f rel_err=%.1f%% model=%s",
        origin, destination, departure_date,
        pred.predicted_price, actual_price, abs_err, rel_err, pred.model_type,
    )
    return CalibrationResult(
        origin=origin, destination=destination,
        departure_date=departure_date,
        predicted_price=pred.predicted_price,
        actual_price=actual_price,
        absolute_error=round(abs_err, 2),
        relative_error_pct=round(rel_err, 2),
        model_type=pred.model_type,
    )