"""
users.py – account records and account deletion.

User ids are uuid4 strings; `users.email` is unique and always normalised.
"""

import uuid
from types import SimpleNamespace

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from app.db.mongo import (
    ALERTS_SENT,
    OTP_CODES,
    PRICE_HISTORY,
    REFRESH_TOKENS,
    USERS,
    WATCHLIST,
    to_obj,
    utcnow,
)


def get_user(db: Database, user_id: str) -> SimpleNamespace | None:
    return to_obj(db[USERS].find_one({"_id": user_id}))


def login_user(db: Database, email: str) -> tuple[SimpleNamespace, bool]:
    """Find or create the user for a verified email. Returns (user, is_new_user)."""
    now = utcnow()
    for _ in range(2):  # a concurrent first login can lose the unique-email race once
        new_id = str(uuid.uuid4())
        try:
            doc = db[USERS].find_one_and_update(
                {"email": email},
                {
                    "$set": {"last_login_at": now},
                    "$setOnInsert": {"_id": new_id, "name": None, "created_at": now, "updated_at": now},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            continue
        return to_obj(doc), doc["_id"] == new_id
    raise RuntimeError("could not upsert user")


def find_or_create_by_email(db: Database, email: str) -> tuple[str, bool]:
    """For the migration: (user_id, created) without touching last_login_at."""
    now = utcnow()
    new_id = str(uuid.uuid4())
    doc = db[USERS].find_one_and_update(
        {"email": email},
        {"$setOnInsert": {"_id": new_id, "name": None, "created_at": now, "updated_at": now, "last_login_at": None}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return doc["_id"], doc["_id"] == new_id


def update_name(db: Database, user_id: str, name: str | None) -> SimpleNamespace | None:
    doc = db[USERS].find_one_and_update(
        {"_id": user_id},
        {"$set": {"name": name, "updated_at": utcnow()}},
        return_document=ReturnDocument.AFTER,
    )
    return to_obj(doc)


def delete_user_and_data(db: Database, user: SimpleNamespace) -> None:
    """Remove the account and everything it owns. The user goes first so any
    in-flight request with its access token starts failing immediately."""
    db[USERS].delete_one({"_id": user.id})
    entry_ids = db[WATCHLIST].distinct("_id", {"user_id": user.id})
    if entry_ids:
        db[PRICE_HISTORY].delete_many({"watchlist_id": {"$in": entry_ids}})
        db[ALERTS_SENT].delete_many({"watchlist_id": {"$in": entry_ids}})
    db[WATCHLIST].delete_many({"user_id": user.id})
    db[REFRESH_TOKENS].delete_many({"user_id": user.id})
    db[OTP_CODES].delete_one({"_id": user.email})
