"""
auth_tokens.py – access tokens (JWT) and rotating refresh tokens.

Access token: HS256 JWT, claims sub / iat / exp / type="access".
Refresh token: opaque `secrets.token_urlsafe(48)`; only its SHA-256 is stored.
Every token rotated from one sign-in shares a `family_id`. Presenting a token
that was already rotated (revoked) revokes the whole family: the token was
replayed, so assume it was stolen.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta

import jwt
from pymongo import ReturnDocument
from pymongo.database import Database

from app.core.config import settings
from app.db.mongo import REFRESH_TOKENS, as_utc, utcnow

ALGORITHM = "HS256"


class InvalidToken(Exception):
    """Any failure to accept a token: malformed, expired, revoked, wrong type…"""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── Access tokens ─────────────────────────────────────────────────────────────


def create_access_token(user_id: str) -> tuple[str, int]:
    expires_in = settings.access_token_minutes * 60
    now = utcnow()
    claims = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=expires_in)).timestamp()),
        "type": "access",
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=ALGORITHM), expires_in


def decode_access_token(token: str) -> str:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["sub", "iat", "exp", "type"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidToken(str(exc)) from None
    if claims.get("type") != "access" or not isinstance(claims.get("sub"), str):
        raise InvalidToken("not an access token")
    return claims["sub"]


# ── Refresh tokens ────────────────────────────────────────────────────────────


def _new_refresh_doc(user_id: str, family_id: str) -> tuple[str, dict]:
    token = secrets.token_urlsafe(48)
    now = utcnow()
    return token, {
        "_id": hash_token(token),
        "user_id": user_id,
        "family_id": family_id,
        "created_at": now,
        "expires_at": now + timedelta(days=settings.refresh_token_days),
        "revoked_at": None,
        "replaced_by": None,
    }


def issue_refresh_token(db: Database, user_id: str, family_id: str | None = None) -> str:
    token, doc = _new_refresh_doc(user_id, family_id or str(uuid.uuid4()))
    db[REFRESH_TOKENS].insert_one(doc)
    return token


def _revoke_family_id(db: Database, family_id: str) -> None:
    db[REFRESH_TOKENS].update_many(
        {"family_id": family_id, "revoked_at": None},
        {"$set": {"revoked_at": utcnow()}},
    )


def rotate_refresh_token(db: Database, token: str) -> tuple[str, str]:
    """Swap a live refresh token for a new one in the same family.

    Returns (user_id, new_token). Raises InvalidToken for unknown, expired or
    already-rotated tokens; the last case also revokes the whole family.
    """
    h = hash_token(token)
    doc = db[REFRESH_TOKENS].find_one({"_id": h})
    now = utcnow()
    if doc is None or as_utc(doc["expires_at"]) <= now:
        raise InvalidToken("unknown or expired refresh token")
    if doc.get("revoked_at") is not None:
        _revoke_family_id(db, doc["family_id"])
        raise InvalidToken("refresh token reuse")

    new_token, new_doc = _new_refresh_doc(doc["user_id"], doc["family_id"])
    # Compare-and-set: of two concurrent rotations only one matches
    # `revoked_at: None`; the loser is treated as reuse.
    won = db[REFRESH_TOKENS].find_one_and_update(
        {"_id": h, "revoked_at": None},
        {"$set": {"revoked_at": now, "replaced_by": new_doc["_id"]}},
        return_document=ReturnDocument.AFTER,
    )
    if won is None:
        _revoke_family_id(db, doc["family_id"])
        raise InvalidToken("refresh token reuse")
    db[REFRESH_TOKENS].insert_one(new_doc)
    return doc["user_id"], new_token


def revoke_family(db: Database, token: str) -> None:
    """Revoke every token from the sign-in this token belongs to (logout)."""
    doc = db[REFRESH_TOKENS].find_one({"_id": hash_token(token)}, {"family_id": 1})
    if doc is not None:
        _revoke_family_id(db, doc["family_id"])


def revoke_all_for_user(db: Database, user_id: str) -> None:
    db[REFRESH_TOKENS].update_many(
        {"user_id": user_id, "revoked_at": None},
        {"$set": {"revoked_at": utcnow()}},
    )
