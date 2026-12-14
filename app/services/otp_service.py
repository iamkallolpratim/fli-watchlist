"""
otp_service.py – 6-digit email sign-in codes.

One `otp_codes` document per normalised email:

    _id              email
    code_hash        HMAC-SHA256(JWT_SECRET, "email:code") hex, or None once the
                     code is used up (verified, locked out, send failed)
    attempts         wrong guesses against the current code
    code_expires_at  when the current code stops working
    last_sent_at     last successful request (cooldown)
    sent_log         request times within the last hour (hourly cap)
    expires_at       TTL: the document lives until the later of the code expiry
                     and one hour after the last send

Clearing the code instead of deleting the document keeps the cooldown and the
hourly cap in force after a lockout or a successful sign-in; deleting it would
let anyone reset the limits by burning five guesses.

HTTP-free: the route maps the exceptions below to responses.
"""

import hashlib
import hmac
import logging
import math
import secrets
from datetime import datetime, timedelta

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.db.mongo import OTP_CODES, as_utc, utcnow
from app.services.email import EmailSendError, send_email

logger = logging.getLogger(__name__)

HOUR = timedelta(hours=1)


class OtpError(Exception):
    pass


class OtpCooldown(OtpError):
    def __init__(self, retry_after: int):
        super().__init__(f"retry after {retry_after}s")
        self.retry_after = retry_after


class OtpInvalid(OtpError):
    def __init__(self, attempts_left: int):
        super().__init__(f"{attempts_left} attempts left")
        self.attempts_left = attempts_left


class OtpExpired(OtpError):
    pass


class OtpLocked(OtpError):
    pass


class OtpSendFailed(OtpError):
    pass


def normalise_email(email: str) -> str:
    return email.strip().lower()


def hash_code(email: str, code: str) -> str:
    return hmac.new(settings.jwt_secret.encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _secs(delta: timedelta) -> int:
    return max(1, math.ceil(delta.total_seconds()))


# ── Email ─────────────────────────────────────────────────────────────────────


def _otp_email(code: str) -> tuple[str, str, str]:
    minutes = settings.otp_ttl_seconds // 60
    spaced = " ".join(code)
    subject = f"{code} is your Fli sign-in code"
    html = f"""
<html><body style="font-family:sans-serif;max-width:600px;margin:auto;padding:24px">
  <h2 style="color:#1a1a2e">✈️ Your Fli sign-in code</h2>
  <p>Enter this code in the app to sign in:</p>
  <p style="font-size:36px;font-weight:bold;letter-spacing:8px;color:#1a1a2e;
            background:#f3f4f6;border:1px solid #ddd;border-radius:6px;
            padding:16px 24px;display:inline-block;margin:8px 0">{spaced}</p>
  <p>This code expires in {minutes} minutes.</p>
  <p style="color:#666;font-size:12px;margin-top:24px">
    If you didn't request this, ignore this email.
  </p>
</body></html>
"""
    text = (
        f"Your Fli sign-in code is {code}\n\n"
        f"It expires in {minutes} minutes.\n\n"
        "If you didn't request this, ignore this email.\n"
    )
    return subject, html, text


# ── Request ───────────────────────────────────────────────────────────────────


def request_code(db: Database, email: str) -> dict:
    """Issue and send a fresh code. Returns {"expires_in", "resend_in"}.

    Raises OtpCooldown (cooldown or hourly cap) or OtpSendFailed.
    """
    email = normalise_email(email)
    now = utcnow()
    doc = db[OTP_CODES].find_one({"_id": email})

    prev_last_sent = doc.get("last_sent_at") if doc else None
    recent = [t for t in (as_utc(t) for t in (doc or {}).get("sent_log", [])) if t > now - HOUR]

    if prev_last_sent is not None:
        wait = as_utc(prev_last_sent) + timedelta(seconds=settings.otp_resend_seconds) - now
        if wait.total_seconds() > 0:
            raise OtpCooldown(_secs(wait))
    if len(recent) >= settings.otp_max_sends_per_hour:
        raise OtpCooldown(_secs(min(recent) + HOUR - now))

    code = f"{secrets.randbelow(10**6):06d}"
    code_expires_at = now + timedelta(seconds=settings.otp_ttl_seconds)
    fields = {
        "code_hash": hash_code(email, code),
        "attempts": 0,
        "code_expires_at": code_expires_at,
        "last_sent_at": now,
        "sent_log": recent + [now],
        "expires_at": max(code_expires_at, now + HOUR),
    }

    # Conditional write so two concurrent requests can't both pass the cooldown.
    if doc is None:
        try:
            db[OTP_CODES].insert_one({"_id": email, **fields})
        except DuplicateKeyError:
            raise OtpCooldown(settings.otp_resend_seconds) from None
    else:
        res = db[OTP_CODES].update_one({"_id": email, "last_sent_at": prev_last_sent}, {"$set": fields})
        if res.matched_count == 0:
            raise OtpCooldown(settings.otp_resend_seconds)

    subject, html, text = _otp_email(code)
    try:
        sent = send_email(email, subject, html, text)
    except EmailSendError:
        # Kill the code and give the send back so the user can retry at once.
        db[OTP_CODES].update_one(
            {"_id": email},
            {"$set": {"code_hash": None, "last_sent_at": prev_last_sent}, "$pull": {"sent_log": now}},
        )
        raise OtpSendFailed() from None
    if not sent:
        logger.warning("OTP for %s: %s", email, code)

    return {"expires_in": settings.otp_ttl_seconds, "resend_in": settings.otp_resend_seconds}


# ── Verify ────────────────────────────────────────────────────────────────────


def _clear_code(db: Database, email: str, code_hash: str) -> bool:
    res = db[OTP_CODES].update_one(
        {"_id": email, "code_hash": code_hash},
        {"$set": {"code_hash": None, "attempts": 0}},
    )
    return res.modified_count == 1


def verify_code(db: Database, email: str, code: str) -> None:
    """Consume the code if it matches. Raises OtpExpired / OtpInvalid / OtpLocked."""
    email = normalise_email(email)
    doc = db[OTP_CODES].find_one({"_id": email})
    if (
        doc is None
        or not doc.get("code_hash")
        or as_utc(doc["code_expires_at"]) <= utcnow()
    ):
        raise OtpExpired()

    current = doc["code_hash"]
    if hmac.compare_digest(hash_code(email, code), current):
        # Single use: only one concurrent verify can clear it.
        if not _clear_code(db, email, current):
            raise OtpExpired()
        return

    updated = db[OTP_CODES].find_one_and_update(
        {"_id": email, "code_hash": current},
        {"$inc": {"attempts": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:  # replaced or cleared meanwhile
        raise OtpExpired()
    if updated["attempts"] >= settings.otp_max_attempts:
        _clear_code(db, email, current)
        raise OtpLocked()
    raise OtpInvalid(settings.otp_max_attempts - updated["attempts"])


def code_is_live(doc: dict | None, now: datetime | None = None) -> bool:
    """True if an otp_codes document holds a usable code (used by tests)."""
    now = now or utcnow()
    return bool(doc and doc.get("code_hash") and as_utc(doc["code_expires_at"]) > now)
