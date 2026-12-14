"""
auth.py – passwordless email + OTP sign-in. All public.

POST /api/auth/otp/request – email a 6-digit code
POST /api/auth/otp/verify  – exchange the code for tokens (creates the user on first login)
POST /api/auth/refresh     – rotate a refresh token
POST /api/auth/logout      – revoke the refresh token's whole sign-in family
"""

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from pymongo.database import Database

from app.db.mongo import get_db
from app.db.schemas import OtpRequestIn, OtpRequestOut, OtpVerifyIn, RefreshIn, TokenOut, UserRead, VerifyOut
from app.services import auth_tokens, otp_service
from app.services.users import get_user, login_user

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_EXPIRED = "Session expired. Sign in again."


def _error(status_code: int, detail: str, headers: dict | None = None, **extra) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail, **extra}, headers=headers)


def _tokens(db: Database, user, family_id: str | None = None, refresh_token: str | None = None) -> dict:
    access, expires_in = auth_tokens.create_access_token(user.id)
    return {
        "access_token": access,
        "refresh_token": refresh_token or auth_tokens.issue_refresh_token(db, user.id, family_id),
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": UserRead.model_validate(user),
    }


@router.post(
    "/otp/request",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=OtpRequestOut,
    responses={429: {"description": "Cooldown or hourly cap; body has `retry_after`"}, 502: {"description": "Email send failed"}},
)
def request_otp(payload: OtpRequestIn, db: Database = Depends(get_db)):
    """Email a sign-in code. Same response whether or not the account exists."""
    try:
        info = otp_service.request_code(db, payload.email)
    except otp_service.OtpCooldown as exc:
        return _error(
            429,
            "Please wait before requesting another code.",
            headers={"Retry-After": str(exc.retry_after)},
            retry_after=exc.retry_after,
        )
    except otp_service.OtpSendFailed:
        return _error(502, "Could not send the code. Try again.")
    return {"message": "Code sent", **info}


@router.post(
    "/otp/verify",
    response_model=VerifyOut,
    responses={400: {"description": "Wrong or expired code; body has `attempts_left`"}, 429: {"description": "Too many attempts"}},
)
def verify_otp(payload: OtpVerifyIn, db: Database = Depends(get_db)):
    try:
        otp_service.verify_code(db, payload.email, payload.code)
    except otp_service.OtpExpired:
        return _error(400, "Code expired. Request a new one.", attempts_left=0)
    except otp_service.OtpInvalid as exc:
        return _error(400, "Incorrect code.", attempts_left=exc.attempts_left)
    except otp_service.OtpLocked:
        return _error(429, "Too many attempts. Request a new code.", retry_after=0)

    user, is_new = login_user(db, payload.email)
    return {**_tokens(db, user), "is_new_user": is_new}


@router.post("/refresh", response_model=TokenOut, responses={401: {"description": SESSION_EXPIRED}})
def refresh(payload: RefreshIn, db: Database = Depends(get_db)):
    try:
        user_id, new_refresh = auth_tokens.rotate_refresh_token(db, payload.refresh_token)
    except auth_tokens.InvalidToken:
        return _error(401, SESSION_EXPIRED)
    user = get_user(db, user_id)
    if user is None:
        auth_tokens.revoke_family(db, new_refresh)
        return _error(401, SESSION_EXPIRED)
    return _tokens(db, user, refresh_token=new_refresh)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(payload: RefreshIn, db: Database = Depends(get_db)):
    """Revoke this sign-in on the server. Always 204."""
    auth_tokens.revoke_family(db, payload.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
