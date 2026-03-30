"""
watchlist.py – CRUD endpoints for watchlist entries.

GET    /api/watchlist          – list all entries
POST   /api/watchlist          – create a new entry
GET    /api/watchlist/{id}     – get one entry
PATCH  /api/watchlist/{id}     – update fields
DELETE /api/watchlist/{id}     – hard delete
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db.models import Watchlist, get_db
from app.db.schemas import WatchlistCreate, WatchlistRead, WatchlistUpdate

router = APIRouter(prefix="/api/watchlist", tags=["watchlist"])


@router.get("", response_model=list[WatchlistRead])
def list_watchlist(db: Session = Depends(get_db)):
    return db.query(Watchlist).order_by(Watchlist.created_at.desc()).all()


@router.post("", response_model=WatchlistRead, status_code=status.HTTP_201_CREATED)
def create_watchlist(payload: WatchlistCreate, db: Session = Depends(get_db)):
    entry = Watchlist(**payload.model_dump())
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


@router.get("/{entry_id}", response_model=WatchlistRead)
def get_watchlist(entry_id: int, db: Session = Depends(get_db)):
    entry = db.get(Watchlist, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    return entry


@router.patch("/{entry_id}", response_model=WatchlistRead)
def update_watchlist(entry_id: int, payload: WatchlistUpdate, db: Session = Depends(get_db)):
    entry = db.get(Watchlist, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    for field, value in payload.model_dump(exclude_none=True).items():
        setattr(entry, field, value)
    db.commit()
    db.refresh(entry)
    return entry


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_watchlist(entry_id: int, db: Session = Depends(get_db)):
    entry = db.get(Watchlist, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Watchlist entry not found")
    db.delete(entry)
    db.commit()