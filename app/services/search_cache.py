"""
search_cache.py – stale-while-revalidate cache in front of live fli searches.

Every search result lives in the `search_cache` collection under a key built
from the normalised search params. A lookup is one of:

  fresh  age < SEARCH_FRESH_SECONDS       → serve it, nothing else
  stale  older, not yet TTL-deleted       → serve it, refresh in background
  miss   nothing cached                   → caller waits for a live scrape

Live scrapes run on a small thread pool (caps parallel Google hits) and are
de-duplicated: identical searches in flight share one Future. Failures are
never cached, so a failed refresh keeps the previous entry.

Two kinds of entry share the collection:
  flights   every priced flight on the date, cheapest first
  calendar  cheapest fare per day for date ± CALENDAR_DAYS
"""

import hashlib
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pymongo.database import Database

from app.core.config import settings
from app.db.mongo import SEARCH_CACHE
from app.services import fli_service

logger = logging.getLogger(__name__)

FLI_TOP_N = 10        # fli only uses this for round trips; one-way returns every flight
CALENDAR_DAYS = 3     # calendar covers departure_date ± this many days

Kind = Literal["flights", "calendar"]
State = Literal["fresh", "stale", "miss"]


@dataclass(frozen=True)
class SearchParams:
    origin: str
    destination: str
    departure_date: str
    cabin_class: str = "ECONOMY"
    max_stops: str = "ANY"
    passengers: int = 1
    currency: str = "INR"

    def key(self, kind: Kind) -> str:
        raw = "|".join(
            str(v) for v in (
                kind, self.origin, self.destination, self.departure_date,
                self.cabin_class, self.max_stops, self.passengers, self.currency,
            )
        )
        return f"{kind}:{hashlib.sha1(raw.encode()).hexdigest()}"


# ── Time helpers (naive UTC, which is what pymongo hands back) ─────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def age_seconds(doc: dict) -> int:
    return max(0, int((_now() - doc["fetched_at"]).total_seconds()))


# ── Storage ───────────────────────────────────────────────────────────────────


def get_cached(db: Database, key: str) -> dict | None:
    return db[SEARCH_CACHE].find_one({"_id": key})


def store(db: Database, params: SearchParams, kind: Kind, data: list[dict]) -> dict:
    now = _now()
    doc = {
        "_id": params.key(kind),
        "kind": kind,
        "params": asdict(params),
        "data": data,
        "fetched_at": now,
        "expires_at": now + timedelta(seconds=settings.search_max_age_seconds),
    }
    db[SEARCH_CACHE].replace_one({"_id": doc["_id"]}, doc, upsert=True)
    return doc


def store_flights(db: Database, params: SearchParams, flights: list) -> dict:
    """Cache a list of fli_service.FlightSummary (used to warm from /api/search)."""
    return store(db, params, "flights", [asdict(f) for f in flights])


# ── Live fetch: pooled + de-duplicated ────────────────────────────────────────

_executor = ThreadPoolExecutor(max_workers=settings.search_workers, thread_name_prefix="search")
_inflight: dict[str, Future] = {}
_lock = threading.Lock()


def _scrape_flights(params: SearchParams) -> list[dict]:
    flights = fli_service.search_flights_on_date(
        origin=params.origin,
        destination=params.destination,
        departure_date=params.departure_date,
        cabin_class=params.cabin_class,
        max_stops=params.max_stops,
        passengers=params.passengers,
        currency=params.currency,
        top_n=FLI_TOP_N,
    )
    return [asdict(f) for f in flights]


def calendar_window(departure_date: str) -> tuple[str, str] | None:
    """departure_date ± CALENDAR_DAYS, clamped to today. None if wholly past."""
    d = date.fromisoformat(departure_date)
    start = max(d - timedelta(days=CALENDAR_DAYS), date.today())
    end = d + timedelta(days=CALENDAR_DAYS)
    return None if start > end else (start.isoformat(), end.isoformat())


def _scrape_calendar(params: SearchParams) -> list[dict]:
    window = calendar_window(params.departure_date)
    if window is None:
        return []
    return fli_service.search_date_prices(
        origin=params.origin,
        destination=params.destination,
        start_date=window[0],
        end_date=window[1],
        cabin_class=params.cabin_class,
        max_stops=params.max_stops,
        passengers=params.passengers,
        currency=params.currency,
    )


_SCRAPERS = {"flights": _scrape_flights, "calendar": _scrape_calendar}


def fetch(db: Database, params: SearchParams, kind: Kind = "flights") -> Future:
    """Start (or join) a live scrape. The Future resolves to the stored cache doc.

    Raises fli_service.FlightSearchError through the Future on failure; nothing
    is written to the cache in that case.
    """
    key = params.key(kind)

    def run() -> dict:
        return store(db, params, kind, _SCRAPERS[kind](params))

    def forget(fut: Future) -> None:
        with _lock:
            if _inflight.get(key) is fut:
                del _inflight[key]

    with _lock:
        fut = _inflight.get(key)
        if fut is not None:
            return fut
        fut = _executor.submit(run)
        _inflight[key] = fut
    fut.add_done_callback(forget)
    return fut


def lookup(db: Database, params: SearchParams, kind: Kind = "flights") -> tuple[State, dict | None]:
    """Classify the cache entry; kicks off a background refresh when stale."""
    doc = get_cached(db, params.key(kind))
    if doc is None:
        return "miss", None
    if age_seconds(doc) < settings.search_fresh_seconds:
        return "fresh", doc
    logger.info("Stale %s cache for %s->%s %s, refreshing", kind, params.origin, params.destination, params.departure_date)
    fetch(db, params, kind)
    return "stale", doc


# ── Response shaping ──────────────────────────────────────────────────────────


def to_response(doc: dict, *, source: Literal["cache", "live"], stale: bool, top_n: int | None = None) -> dict:
    p = doc["params"]
    data = doc["data"] if top_n is None else doc["data"][:top_n]
    body = {
        "origin": p["origin"],
        "destination": p["destination"],
        "departure_date": p["departure_date"],
        "currency": p["currency"],
        "source": source,
        "stale": stale,
        "age_seconds": age_seconds(doc),
        "fetched_at": doc["fetched_at"].isoformat(timespec="seconds") + "Z",
        "count": len(data),
    }
    body["flights" if doc["kind"] == "flights" else "days"] = data
    return body
