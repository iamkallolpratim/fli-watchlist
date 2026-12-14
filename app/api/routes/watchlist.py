"""
watchlist.py – CRUD endpoints for watchlist entries.

GET    /api/watchlist          – list all entries
POST   /api/watchlist          – create a new entry
GET    /api/watchlist/{id}     – get one entry
PATCH  /api/watchlist/{id}     – update fields
DELETE /api/watchlist/{id}     – hard delete (with its price history and alerts)

All routes need a signed-in user and only ever see that user's entries:
someone else's entry is a 404, never a 403.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from app.api.deps import get_current_user
from app.db.mongo import (
    ALERTS_SENT,
    PRICE_HISTORY,
    WATCHLIST,
    create_watchlist as insert_watchlist,
    get_db,
    get_owned_watchlist,
    owned_filter,
    to_obj,
)
from app.db.schemas import WatchlistCreate, WatchlistRead, WatchlistUpdate, check_date_range

router = APIRouter(prefix="/api/watchlist", tags=["watchlist"])


@router.get("", response_model=list[WatchlistRead])
def list_watchlist(user=Depends(get_current_user), db: Database = Depends(get_db)):
    return [to_obj(d) for d in db[WATCHLIST].find({"user_id": user.id}).sort("created_at", DESCENDING)]


@router.post("", response_model=WatchlistRead, status_code=status.HTTP_201_CREATED)
def create_watchlist(payload: WatchlistCreate, user=Depends(get_current_user), db: Database = Depends(get_db)):
    # Alerts always go to the account email, never a client-supplied address.
    return insert_watchlist(db, {**payload.model_dump(), "user_id": user.id, "notify_email": user.email})


@router.get("/{entry_id}", response_model=WatchlistRead)
def get_watchlist(entry_id: int, user=Depends(get_current_user), db: Database = Depends(get_db)):
    entry = get_owned_watchlist(db, entry_id, user.id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    return entry


@router.patch("/{entry_id}", response_model=WatchlistRead)
def update_watchlist(
    entry_id: int,
    payload: WatchlistUpdate,
    user=Depends(get_current_user),
    db: Database = Depends(get_db),
):
    changes = payload.model_dump(exclude_none=True)

    if "date_range_start" in changes or "date_range_end" in changes:
        current = get_owned_watchlist(db, entry_id, user.id)
        if not current:
            raise HTTPException(status_code=404, detail="Watchlist entry not found")
        try:
            check_date_range(
                changes.get("date_range_start", current.date_range_start),
                changes.get("date_range_end", current.date_range_end),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    changes["updated_at"] = datetime.utcnow()
    doc = db[WATCHLIST].find_one_and_update(
        owned_filter(entry_id, user.id),
        {"$set": changes},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    return to_obj(doc)


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_watchlist(entry_id: int, user=Depends(get_current_user), db: Database = Depends(get_db)):
    result = db[WATCHLIST].delete_one(owned_filter(entry_id, user.id))
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    db[PRICE_HISTORY].delete_many({"watchlist_id": entry_id})
    db[ALERTS_SENT].delete_many({"watchlist_id": entry_id})
