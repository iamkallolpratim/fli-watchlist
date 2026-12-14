"""
me.py – the signed-in user's profile.

GET    /api/me – profile
PATCH  /api/me – change name
DELETE /api/me – delete the account and all its data
"""

from fastapi import APIRouter, Depends, Response, status
from pymongo.database import Database

from app.api.deps import get_current_user
from app.db.mongo import get_db
from app.db.schemas import MeUpdate, UserRead
from app.services.users import delete_user_and_data, update_name

router = APIRouter(prefix="/api/me", tags=["profile"])


@router.get("", response_model=UserRead)
def read_me(user=Depends(get_current_user)):
    return user


@router.patch("", response_model=UserRead)
def update_me(payload: MeUpdate, user=Depends(get_current_user), db: Database = Depends(get_db)):
    if "name" not in payload.model_fields_set:
        return user
    updated = update_name(db, user.id, payload.name)
    return updated or user


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def delete_me(user=Depends(get_current_user), db: Database = Depends(get_db)):
    delete_user_and_data(db, user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
