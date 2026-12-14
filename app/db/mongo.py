"""
Database layer: MongoDB via pymongo.

Collections:
  watchlist      – routes the user wants monitored
  price_history  – every price snapshot the cron writes
  alerts_sent    – deduplication log so we don't re-alert the same deal
  search_cache   – instant-search results, TTL-expired via `expires_at`
  counters       – auto-increment sequences, so documents keep integer ids
                   (the API exposes /api/watchlist/{id} etc. with int ids)
  users          – accounts; `_id` is a uuid4 string (the user id everywhere)
  otp_codes      – one live sign-in code per email (`_id` = email), TTL-expired
  refresh_tokens – rotating refresh tokens (`_id` = SHA-256 of the token), TTL-expired

Watchlist / price history / alerts use integer `_id`s; the auth collections use
string ids. Every watchlist entry carries `user_id` and is only ever read
through a `{"user_id": me}` filter. `to_obj()` turns a raw document into
an attribute-access object with `id` in place of `_id`, which is what the
services and the Pydantic response models expect.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.database import Database

from app.core.config import settings

client: MongoClient = MongoClient(settings.mongodb_url)
database: Database = client[settings.mongodb_db]

WATCHLIST = "watchlist"
PRICE_HISTORY = "price_history"
ALERTS_SENT = "alerts_sent"
COUNTERS = "counters"
SEARCH_CACHE = "search_cache"
USERS = "users"
OTP_CODES = "otp_codes"
REFRESH_TOKENS = "refresh_tokens"

WATCHLIST_DEFAULTS = {
    "cabin_class": "ECONOMY",
    "max_stops": "ANY",
    "passengers": 1,
    "trip_type": "ONE_WAY",
    "currency": "INR",
    "departure_window": None,
    "max_layover": None,
    "is_active": True,
}


# ── Helpers ───────────────────────────────────────────────────────────────────


def get_db():
    """FastAPI dependency: yields the MongoDB database handle."""
    yield database


def next_id(db: Database, name: str) -> int:
    """Atomically increment and return the next integer id for a collection."""
    doc = db[COUNTERS].find_one_and_update(
        {"_id": name},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return doc["seq"]


def utcnow() -> datetime:
    """Timezone-aware UTC now (pymongo stores it as UTC)."""
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    """The client is not tz_aware, so Mongo hands back naive UTC datetimes.
    Normalise either kind to aware UTC before comparing or serialising."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_obj(doc: dict | None) -> SimpleNamespace | None:
    """Raw Mongo document → attribute object with `id` instead of `_id`."""
    if doc is None:
        return None
    data = dict(doc)
    data["id"] = data.pop("_id")
    return SimpleNamespace(**data)


def insert_with_id(db: Database, collection: str, fields: dict) -> SimpleNamespace:
    """Insert a document with the next integer id and return it as an object."""
    doc = {"_id": next_id(db, collection), **fields}
    db[collection].insert_one(doc)
    return to_obj(doc)


def create_watchlist(db: Database, fields: dict) -> SimpleNamespace:
    now = datetime.utcnow()
    return insert_with_id(
        db, WATCHLIST, {**WATCHLIST_DEFAULTS, **fields, "created_at": now, "updated_at": now}
    )


def get_watchlist(db: Database, entry_id: int) -> SimpleNamespace | None:
    """Unscoped lookup. Internal use only: API routes use get_owned_watchlist."""
    return to_obj(db[WATCHLIST].find_one({"_id": entry_id}))


def owned_filter(entry_id: int, user_id: str) -> dict:
    """Query filter matching an entry only if it belongs to the user."""
    return {"_id": entry_id, "user_id": user_id}


def get_owned_watchlist(db: Database, entry_id: int, user_id: str) -> SimpleNamespace | None:
    """The entry if it exists AND belongs to the user, else None (→ 404)."""
    return to_obj(db[WATCHLIST].find_one(owned_filter(entry_id, user_id)))


def add_price_snapshot(
    db: Database,
    watchlist_id: int,
    cheapest_price: float,
    best_date: str | None,
    raw_results: list | None,
    checked_at: datetime | None = None,
) -> SimpleNamespace:
    return insert_with_id(db, PRICE_HISTORY, {
        "watchlist_id": watchlist_id,
        "checked_at": checked_at or datetime.utcnow(),
        "cheapest_price": cheapest_price,
        "best_date": best_date,
        "raw_results": raw_results,
    })


def latest_snapshot(db: Database, watchlist_id: int) -> SimpleNamespace | None:
    return to_obj(
        db[PRICE_HISTORY].find_one({"watchlist_id": watchlist_id}, sort=[("checked_at", DESCENDING)])
    )


def create_indexes(db: Database = database) -> None:
    """Create indexes (idempotent, called once at startup)."""
    db[WATCHLIST].create_index([("is_active", ASCENDING)])
    db[WATCHLIST].create_index([("origin", ASCENDING), ("destination", ASCENDING), ("cabin_class", ASCENDING)])
    db[WATCHLIST].create_index([("notify_email", ASCENDING)])
    db[PRICE_HISTORY].create_index([("watchlist_id", ASCENDING), ("checked_at", DESCENDING)])
    db[ALERTS_SENT].create_index([("watchlist_id", ASCENDING), ("sent_at", DESCENDING)])
    db[SEARCH_CACHE].create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    db[WATCHLIST].create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])
    db[USERS].create_index([("email", ASCENDING)], unique=True)
    db[OTP_CODES].create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    db[REFRESH_TOKENS].create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    db[REFRESH_TOKENS].create_index([("user_id", ASCENDING)])
    db[REFRESH_TOKENS].create_index([("family_id", ASCENDING)])
