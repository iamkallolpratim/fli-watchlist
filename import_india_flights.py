"""
import_india_flights.py – seed price_history from the jillanisofttech
Indian flight price dataset (Kaggle).

Dataset : https://www.kaggle.com/datasets/jillanisofttech/flight-price-prediction-dataset
File    : Data_Train.xlsx  (~10,683 rows, Indian domestic flights, 2019)
Currency: INR  ← perfect match for your watchlist

Column mapping
──────────────
  Excel column     →  Our schema / notes
  Date_of_Journey  →  PriceHistory.best_date    (DD/MM/YYYY → YYYY-MM-DD)
  Source           →  Watchlist.origin           (city name → IATA via lookup)
  Destination      →  Watchlist.destination      (city name → IATA via lookup)
  Total_Stops      →  Watchlist.max_stops        ("non-stop" → NON_STOP, etc.)
  Price            →  PriceHistory.cheapest_price (already INR)

  searchDate is not in this dataset — we use today's date as checked_at
  (the model uses checked_at only for advance-day calculation, not as a
  strong signal, so this is fine for a seed import).

City → IATA mapping
────────────────────
  The dataset uses Indian city names, not IATA codes.
  We map the 9 cities that appear in the dataset.

Usage
─────
  pip install pandas openpyxl

  # Basic import
  python import_india_flights.py --xlsx Data_Train.xlsx

  # Preview first 20 rows without writing to DB
  python import_india_flights.py --xlsx Data_Train.xlsx --dry-run

  # After import, retrain
  curl -X POST http://localhost:7575/api/predict/retrain
"""

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
)
logger = logging.getLogger(__name__)

# ── City → IATA mapping ───────────────────────────────────────────────────────
# Covers all source/destination cities in this dataset.

CITY_TO_IATA: dict[str, str] = {
    # As they appear in the dataset (mixed capitalisation handled by .title())
    "Delhi":     "DEL",
    "New Delhi": "DEL",
    "Mumbai":    "BOM",
    "Banglore":  "BLR",   # dataset spells it without 'e'
    "Bangalore": "BLR",
    "Kolkata":   "CCU",
    "Chennai":   "MAA",
    "Hyderabad": "HYD",
    "Cochin":    "COK",
    "Kochi":     "COK",
}


def _city_to_iata(name: str) -> str | None:
    """Case-insensitive city→IATA lookup. Returns None if unknown."""
    name = name.strip()
    # Try exact match first, then title-cased
    for key in (name, name.title()):
        if key in CITY_TO_IATA:
            return CITY_TO_IATA[key]
    return None


# ── Stops parser ──────────────────────────────────────────────────────────────

def _parse_stops(stops_str: str) -> str:
    """
    "non-stop"  → NON_STOP
    "1 stop"    → ONE_STOP
    "2 stops"   → TWO_PLUS_STOPS
    "3 stops"   → TWO_PLUS_STOPS
    anything else → ANY
    """
    s = str(stops_str).strip().lower()
    if s in ("non-stop", "nonstop", "0"):
        return "NON_STOP"
    if s in ("1 stop", "1stop", "1"):
        return "ONE_STOP"
    if any(x in s for x in ("2", "3", "4")):
        return "TWO_PLUS_STOPS"
    return "ANY"


# ── Date parser ───────────────────────────────────────────────────────────────

def _parse_date(raw: str) -> str | None:
    """DD/MM/YYYY → YYYY-MM-DD. Returns None on failure."""
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(raw).strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


# ── DB bootstrap ──────────────────────────────────────────────────────────────

def _bootstrap_db():
    # __file__ is scripts/import_india_flights.py → .parent = scripts/ → .parent = project root
    # Also handles running directly from project root (both cases work)
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent if script_dir.name == "scripts" else script_dir
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    from app.db.models import create_tables, SessionLocal, Watchlist, PriceHistory
    create_tables()
    return SessionLocal, Watchlist, PriceHistory


# ── Route cache (same pattern as the dilwong importer) ───────────────────────

SEED_EMAIL = "kaggle-india-import@seed"
SEED_MAX_PRICE = 99_999.0


class RouteCache:
    def __init__(self, db, Watchlist):
        self.db = db
        self.Watchlist = Watchlist
        self._cache: dict[tuple[str, str], int] = {}
        self._load_existing()

    def _load_existing(self):
        rows = (
            self.db.query(self.Watchlist.id, self.Watchlist.origin, self.Watchlist.destination)
            .filter(self.Watchlist.notify_email == SEED_EMAIL)
            .all()
        )
        for wl_id, origin, dest in rows:
            self._cache[(origin, dest)] = wl_id
        logger.info("Route cache: %d existing seed routes loaded", len(self._cache))

    def get_or_create(self, origin: str, destination: str, max_stops: str) -> int:
        key = (origin, destination)
        if key in self._cache:
            return self._cache[key]

        wl = self.Watchlist(
            origin=origin,
            destination=destination,
            date_range_start="2019-01-01",
            date_range_end="2019-12-31",
            cabin_class="ECONOMY",
            max_stops=max_stops,
            passengers=1,
            trip_type="ONE_WAY",
            currency="INR",
            max_price=SEED_MAX_PRICE,
            notify_email=SEED_EMAIL,
            is_active=False,
        )
        self.db.add(wl)
        self.db.flush()
        self._cache[key] = wl.id
        return wl.id


# ── Main import ───────────────────────────────────────────────────────────────

def run_import(xlsx_path: str, dry_run: bool):
    try:
        import pandas as pd
    except ImportError:
        logger.error("pandas is required:  pip install pandas openpyxl")
        sys.exit(1)

    logger.info("Reading %s …", xlsx_path)
    try:
        df = pd.read_excel(xlsx_path, engine="openpyxl")
    except FileNotFoundError:
        logger.error("File not found: %s", xlsx_path)
        sys.exit(1)
    except Exception as exc:
        logger.error("Could not read Excel file: %s", exc)
        sys.exit(1)

    logger.info("Loaded %d rows × %d columns", len(df), len(df.columns))
    logger.info("Columns: %s", list(df.columns))

    # ── Normalise column names ────────────────────────────────────────────────
    df.columns = [c.strip() for c in df.columns]

    required = {"Date_of_Journey", "Source", "Destination", "Total_Stops", "Price"}
    missing_cols = required - set(df.columns)
    if missing_cols:
        logger.error("Missing expected columns: %s", missing_cols)
        logger.error("Actual columns: %s", list(df.columns))
        sys.exit(1)

    # ── Drop rows with missing essentials ─────────────────────────────────────
    before = len(df)
    df = df.dropna(subset=["Date_of_Journey", "Source", "Destination", "Price"])
    logger.info("Dropped %d rows with missing values (%d remain)", before - len(df), len(df))

    # ── Price sanity — remove ₹0 and obvious outliers ─────────────────────────
    df["Price"] = pd.to_numeric(df["Price"], errors="coerce")
    df = df[df["Price"] > 500]    # ₹500 minimum — data errors below this
    df = df[df["Price"] < 200000] # ₹2L maximum — outlier cap
    logger.info("%d rows remain after price filter", len(df))

    if dry_run:
        logger.info("── DRY RUN — first 20 rows that would be imported ──")
        for _, row in df.head(20).iterrows():
            origin_iata = _city_to_iata(str(row["Source"]))
            dest_iata = _city_to_iata(str(row["Destination"]))
            date_str = _parse_date(str(row["Date_of_Journey"]))
            stops = _parse_stops(str(row["Total_Stops"]))
            price = float(row["Price"])
            status = "✔" if (origin_iata and dest_iata and date_str) else "✗ SKIP"
            logger.info(
                "  %s  %-12s %-3s → %-3s  %s  ₹%.0f  stops=%s",
                status,
                str(row.get("Airline", ""))[:12],
                origin_iata or f"?({row['Source']})",
                dest_iata or f"?({row['Destination']})",
                date_str or "?",
                price,
                stops,
            )
        return

    # ── Live import ───────────────────────────────────────────────────────────
    SessionLocal, Watchlist, PriceHistory = _bootstrap_db()
    db = SessionLocal()
    route_cache = RouteCache(db, Watchlist)

    inserted = 0
    skipped_city = 0
    skipped_date = 0
    skipped_dup = 0

    # In-session duplicate guard: (wl_id, best_date, price) — keeps every
    # distinct airline/price combination per route per date
    seen: set[tuple[int, str, float]] = set()

    # Pre-load existing seed rows into seen set
    existing = (
        db.query(PriceHistory.watchlist_id, PriceHistory.best_date, PriceHistory.cheapest_price)
        .join(Watchlist, PriceHistory.watchlist_id == Watchlist.id)
        .filter(Watchlist.notify_email == SEED_EMAIL)
        .all()
    )
    for wl_id, best_date, ep in existing:
        seen.add((wl_id, best_date or "", float(ep or 0)))
    logger.info("Pre-loaded %d existing seed rows into duplicate guard", len(seen))

    checked_at = datetime.now()   # all rows share import timestamp

    for _, row in df.iterrows():
        origin_city = str(row["Source"]).strip()
        dest_city = str(row["Destination"]).strip()
        origin_iata = _city_to_iata(origin_city)
        dest_iata = _city_to_iata(dest_city)

        if not origin_iata or not dest_iata:
            logger.debug("Unknown city: %s or %s — skipping", origin_city, dest_city)
            skipped_city += 1
            continue

        if origin_iata == dest_iata:
            skipped_city += 1
            continue

        date_str = _parse_date(str(row["Date_of_Journey"]))
        if not date_str:
            skipped_date += 1
            continue

        price = float(row["Price"])
        stops_str = str(row.get("Total_Stops", "ANY"))
        max_stops = _parse_stops(stops_str)

        wl_id = route_cache.get_or_create(origin_iata, dest_iata, max_stops)

        dup_key = (wl_id, date_str, price)
        if dup_key in seen:
            skipped_dup += 1
            continue
        seen.add(dup_key)

        raw_results = json.dumps([{
            "date": date_str,
            "price": price,
            "currency": "INR",
        }])

        db.add(PriceHistory(
            watchlist_id=wl_id,
            checked_at=checked_at,
            cheapest_price=price,
            best_date=date_str,
            raw_results=raw_results,
        ))
        inserted += 1

    db.commit()
    db.close()

    logger.info("═" * 55)
    logger.info("Import complete")
    logger.info("  Inserted         : %d", inserted)
    logger.info("  Skipped (city)   : %d", skipped_city)
    logger.info("  Skipped (date)   : %d", skipped_date)
    logger.info("  Skipped (dup)    : %d", skipped_dup)
    logger.info("  Unique routes    : %d", len(route_cache._cache))
    logger.info("═" * 55)
    logger.info("")
    logger.info("Next — retrain the model:")
    logger.info("  curl -X POST http://localhost:7575/api/predict/retrain")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Import jillanisofttech Indian flight price Excel into price_history",
    )
    parser.add_argument("--xlsx", required=True, help="Path to Data_Train.xlsx")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the first 20 rows that would be imported without touching the DB",
    )
    args = parser.parse_args()
    run_import(args.xlsx, args.dry_run)


if __name__ == "__main__":
    main()