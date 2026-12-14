"""
deps.py – authentication dependency.

`get_current_user` accepts `Authorization: Bearer <access_token>` and loads the
user from Mongo on every request, so a deleted account stops working at once.
Every failure is the same 401 with `WWW-Authenticate: Bearer`.
"""

from types import SimpleNamespace

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.database import Database

from app.db.mongo import get_db
from app.services.auth_tokens import InvalidToken, decode_access_token
from app.services.users import get_user

# auto_error=False: the default returns 403 with its own body; we want 401.
bearer_scheme = HTTPBearer(auto_error=False, description="Access token from /api/auth/otp/verify")


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Database = Depends(get_db),
) -> SimpleNamespace:
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise _unauthorized()
    try:
        user_id = decode_access_token(creds.credentials)
    except InvalidToken:
        raise _unauthorized() from None
    user = get_user(db, user_id)
    if user is None:
        raise _unauthorized()
    return user
