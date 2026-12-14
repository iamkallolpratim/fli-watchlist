import uuid
from datetime import timedelta

import jwt
import pytest

from app.core.config import settings
from app.db.mongo import OTP_CODES, REFRESH_TOKENS, USERS, utcnow
from app.services.otp_service import code_is_live, hash_code

EMAIL = "Me@Example.com "
NORM = "me@example.com"


def request(anon, email=EMAIL):
    return anon.post("/api/auth/otp/request", json={"email": email})


def verify(anon, code, email=EMAIL):
    return anon.post("/api/auth/otp/verify", json={"email": email, "code": code})


def age_otp(db, email=NORM, seconds=3601):
    """Pretend every send for this email happened `seconds` earlier."""
    doc = db[OTP_CODES].find_one({"_id": email})
    shift = timedelta(seconds=seconds)
    db[OTP_CODES].update_one(
        {"_id": email},
        {"$set": {
            "last_sent_at": doc["last_sent_at"] - shift,
            "sent_log": [t - shift for t in doc["sent_log"]],
        }},
    )


def sign_in(anon, mailbox, email=EMAIL):
    assert request(anon, email).status_code == 202
    r = verify(anon, mailbox.code_for(email.strip().lower()), email)
    assert r.status_code == 200, r.text
    return r.json()


def wrong(code):
    return f"{(int(code) + 1) % 10**6:06d}"


# ── Request / verify ──────────────────────────────────────────────────────────


def test_request_then_verify_creates_user(anon, db, mailbox):
    r = request(anon)
    assert r.status_code == 202
    assert r.json() == {"message": "Code sent", "expires_in": 600, "resend_in": 60}
    assert db[USERS].count_documents({}) == 0  # users are created on verify, not request

    msg = mailbox.sent[-1]
    code = mailbox.code_for(NORM)
    assert msg["to"] == NORM
    assert msg["subject"] == f"{code} is your Fli sign-in code"
    assert "expires in 10 minutes" in msg["text"]
    assert "If you didn't request this, ignore this email." in msg["html"]
    stored = db[OTP_CODES].find_one({"_id": NORM})
    assert code not in str(stored)  # only the HMAC is stored
    assert stored["code_hash"] == hash_code(NORM, code)

    r = verify(anon, code)
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 1800
    assert body["is_new_user"] is True
    user = body["user"]
    assert uuid.UUID(user["id"]).version == 4
    assert user["email"] == NORM and user["name"] is None
    assert user["created_at"].endswith("Z")
    assert set(user) == {"id", "email", "name", "created_at"}

    me = anon.get("/api/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["id"] == user["id"]


def test_second_login_reuses_user(anon, db, mailbox):
    first = sign_in(anon, mailbox)
    age_otp(db)
    second = sign_in(anon, mailbox, "me@example.com")
    assert second["is_new_user"] is False
    assert second["user"]["id"] == first["user"]["id"]
    assert db[USERS].count_documents({}) == 1


def test_wrong_code_counts_down_then_locks(anon, db, mailbox):
    request(anon)
    bad = wrong(mailbox.code_for(NORM))
    for left in (4, 3, 2, 1):
        r = verify(anon, bad)
        assert r.status_code == 400
        assert r.json() == {"detail": "Incorrect code.", "attempts_left": left}
    r = verify(anon, bad)
    assert r.status_code == 429
    assert r.json() == {"detail": "Too many attempts. Request a new code.", "retry_after": 0}
    assert not code_is_live(db[OTP_CODES].find_one({"_id": NORM}))
    # the right code no longer works either
    r = verify(anon, mailbox.code_for(NORM))
    assert r.status_code == 400 and r.json()["attempts_left"] == 0


def test_lockout_does_not_reset_rate_limits(anon, mailbox):
    request(anon)
    bad = wrong(mailbox.code_for(NORM))
    for _ in range(5):
        verify(anon, bad)
    assert request(anon).status_code == 429  # cooldown survives the lockout


def test_expired_code(anon, db, mailbox):
    request(anon)
    db[OTP_CODES].update_one({"_id": NORM}, {"$set": {"code_expires_at": utcnow() - timedelta(seconds=1)}})
    r = verify(anon, mailbox.code_for(NORM))
    assert r.status_code == 400
    assert r.json() == {"detail": "Code expired. Request a new one.", "attempts_left": 0}


def test_never_requested(anon):
    r = verify(anon, "123456", "nobody@example.com")
    assert r.status_code == 400 and r.json()["attempts_left"] == 0


def test_code_is_single_use(anon, mailbox):
    request(anon)
    code = mailbox.code_for(NORM)
    assert verify(anon, code).status_code == 200
    r = verify(anon, code)
    assert r.status_code == 400 and r.json()["detail"] == "Code expired. Request a new one."


def test_new_request_replaces_old_code(anon, db, mailbox):
    request(anon)
    old = mailbox.code_for(NORM)
    verify(anon, wrong(old))
    age_otp(db, seconds=61)
    request(anon)
    new = mailbox.code_for(NORM)
    assert db[OTP_CODES].find_one({"_id": NORM})["attempts"] == 0
    if new != old:
        assert verify(anon, old).status_code == 400
    assert verify(anon, new).status_code == 200


@pytest.mark.parametrize("code", ["12345", "1234567", "12a456", ""])
def test_code_format_422(anon, code):
    assert verify(anon, code).status_code == 422


def test_code_with_spaces_ok(anon, mailbox):
    request(anon)
    code = mailbox.code_for(NORM)
    assert verify(anon, f"{code[:3]} {code[3:]}").status_code == 200


def test_bad_email_422(anon):
    assert request(anon, "not-an-email").status_code == 422


def test_cooldown(anon, mailbox):
    assert request(anon).status_code == 202
    r = request(anon)
    assert r.status_code == 429
    body = r.json()
    assert body["detail"] == "Please wait before requesting another code."
    assert 0 < body["retry_after"] <= 60
    assert r.headers["Retry-After"] == str(body["retry_after"])
    assert len(mailbox.sent) == 1


def test_hourly_cap(anon, db, mailbox):
    for _ in range(5):
        assert request(anon).status_code == 202
        age_otp(db, seconds=61)  # past the cooldown, still inside the hour
    r = request(anon)
    assert r.status_code == 429
    # oldest send is ~5*61s old, so it ages out in ~3600-305s
    assert 3000 < r.json()["retry_after"] <= 3600 - 5 * 61 + 1
    assert r.headers["Retry-After"] == str(r.json()["retry_after"])
    age_otp(db, seconds=3600)
    assert request(anon).status_code == 202


def test_same_response_for_new_and_existing_email(anon, db, mailbox, make_user):
    make_user("old@example.com")
    a = request(anon, "old@example.com")
    b = request(anon, "new@example.com")
    assert (a.status_code, a.json()) == (b.status_code, b.json())
    assert db[USERS].count_documents({}) == 1


def test_send_failure_is_502_and_code_dropped(anon, db, mailbox):
    mailbox.fail = True
    r = request(anon)
    assert r.status_code == 502
    assert r.json() == {"detail": "Could not send the code. Try again."}
    assert not code_is_live(db[OTP_CODES].find_one({"_id": NORM}))
    mailbox.fail = False
    assert request(anon).status_code == 202  # a failed send doesn't start the cooldown


def test_dev_mode_logs_code(anon, monkeypatch, caplog):
    from app.services import email, otp_service

    monkeypatch.setattr(otp_service, "send_email", email.send_email)
    monkeypatch.setattr(settings, "resend_api_key", "")
    with caplog.at_level("WARNING", logger="app.services.otp_service"):
        assert request(anon).status_code == 202
    rec = [r for r in caplog.records if r.getMessage().startswith(f"OTP for {NORM}: ")]
    assert len(rec) == 1 and rec[0].levelname == "WARNING"


# ── Access tokens ─────────────────────────────────────────────────────────────

PROTECTED = [
    ("GET", "/api/me"),
    ("PATCH", "/api/me"),
    ("DELETE", "/api/me"),
    ("GET", "/api/watchlist"),
    ("POST", "/api/watchlist"),
    ("GET", "/api/watchlist/1"),
    ("PATCH", "/api/watchlist/1"),
    ("DELETE", "/api/watchlist/1"),
    ("GET", "/api/results/1"),
    ("GET", "/api/results/1/latest"),
    ("POST", "/api/scan"),
    ("POST", "/api/scan/1"),
    ("POST", "/api/search"),
    ("POST", "/api/search/instant"),
    ("GET", "/api/search/stream"),
]


def _call(c, method, path, headers=None):
    kw = {"headers": headers or {}}
    if method in ("POST", "PATCH"):
        kw["json"] = {}
    return c.request(method, path, **kw)


def _assert_401(r):
    assert r.status_code == 401, (r.status_code, r.text)
    assert r.json() == {"detail": "Not authenticated"}
    assert r.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("method,path", PROTECTED)
def test_protected_routes_401_without_token(anon, method, path):
    _assert_401(_call(anon, method, path))


@pytest.mark.parametrize("method,path", PROTECTED)
def test_protected_routes_401_with_basic_auth(anon, method, path):
    _assert_401(_call(anon, method, path, {"Authorization": "Basic Zm9vOmJhcg=="}))


def test_public_routes_need_no_token(anon):
    assert anon.get("/health").status_code == 200
    assert anon.get("/openapi.json").status_code == 200
    assert anon.get("/docs").status_code == 200


def _jwt(**claims):
    now = int(utcnow().timestamp())
    base = {"sub": "x", "iat": now, "exp": now + 600, "type": "access"}
    return jwt.encode({**base, **claims}, settings.jwt_secret, algorithm="HS256")


def test_bad_tokens_401(anon, mailbox, make_user):
    user, headers = make_user("t@example.com")
    good = headers["Authorization"].split()[1]
    assert anon.get("/api/me", headers=headers).status_code == 200

    tampered = good[:-2] + ("AA" if good[-2:] != "AA" else "BB")
    expired = _jwt(sub=user.id, iat=1, exp=2)
    wrong_type = _jwt(sub=user.id, type="refresh")
    no_type = jwt.encode({"sub": user.id, "iat": 1, "exp": 2**40}, settings.jwt_secret, algorithm="HS256")
    other_key = jwt.encode({"sub": user.id, "iat": 1, "exp": 2**40, "type": "access"}, "x" * 40, algorithm="HS256")
    unknown_user = _jwt(sub=str(uuid.uuid4()))
    tokens = sign_in(anon, mailbox, "t@example.com")

    for tok in (tampered, expired, wrong_type, no_type, other_key, unknown_user, "garbage", tokens["refresh_token"]):
        _assert_401(anon.get("/api/me", headers={"Authorization": f"Bearer {tok}"}))


# ── Refresh / logout ──────────────────────────────────────────────────────────


def test_refresh_rotates_and_detects_reuse(anon, db, mailbox):
    t0 = sign_in(anon, mailbox)
    r = anon.post("/api/auth/refresh", json={"refresh_token": t0["refresh_token"]})
    assert r.status_code == 200
    t1 = r.json()
    assert "is_new_user" not in t1
    assert t1["refresh_token"] != t0["refresh_token"]
    assert t1["user"]["id"] == t0["user"]["id"]
    assert anon.get("/api/me", headers={"Authorization": f"Bearer {t1['access_token']}"}).status_code == 200

    # old token is dead…
    r = anon.post("/api/auth/refresh", json={"refresh_token": t0["refresh_token"]})
    assert r.status_code == 401
    assert r.json() == {"detail": "Session expired. Sign in again."}
    # …and replaying it revoked the new one too
    r = anon.post("/api/auth/refresh", json={"refresh_token": t1["refresh_token"]})
    assert r.status_code == 401
    assert db[REFRESH_TOKENS].count_documents({"revoked_at": None}) == 0


def test_refresh_unknown_and_expired(anon, db, mailbox):
    assert anon.post("/api/auth/refresh", json={"refresh_token": "nope"}).status_code == 401
    t = sign_in(anon, mailbox)
    db[REFRESH_TOKENS].update_many({}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}})
    assert anon.post("/api/auth/refresh", json={"refresh_token": t["refresh_token"]}).status_code == 401


def test_other_sessions_survive_reuse(anon, db, mailbox):
    a = sign_in(anon, mailbox)
    age_otp(db)
    b = sign_in(anon, mailbox)  # second device, separate family
    anon.post("/api/auth/refresh", json={"refresh_token": a["refresh_token"]})
    anon.post("/api/auth/refresh", json={"refresh_token": a["refresh_token"]})  # replay
    assert anon.post("/api/auth/refresh", json={"refresh_token": b["refresh_token"]}).status_code == 200


def test_logout_revokes(anon, mailbox):
    t0 = sign_in(anon, mailbox)
    t1 = anon.post("/api/auth/refresh", json={"refresh_token": t0["refresh_token"]}).json()
    r = anon.post("/api/auth/logout", json={"refresh_token": t1["refresh_token"]})
    assert r.status_code == 204 and r.content == b""
    assert anon.post("/api/auth/refresh", json={"refresh_token": t1["refresh_token"]}).status_code == 401


def test_logout_unknown_token_204(anon):
    assert anon.post("/api/auth/logout", json={"refresh_token": "whatever"}).status_code == 204


def test_logout_works_with_expired_access_token(anon, mailbox):
    t = sign_in(anon, mailbox)
    r = anon.post(
        "/api/auth/logout",
        json={"refresh_token": t["refresh_token"]},
        headers={"Authorization": f"Bearer {_jwt(iat=1, exp=2)}"},
    )
    assert r.status_code == 204


# ── Profile ───────────────────────────────────────────────────────────────────


def test_patch_me_name(client):
    r = client.patch("/api/me", json={"name": "  Kallol  ", "email": "evil@example.com"})
    assert r.status_code == 200
    assert r.json()["name"] == "Kallol"
    assert r.json()["email"] == "a@example.com"
    assert r.json()["created_at"].endswith("Z")

    assert client.patch("/api/me", json={}).json()["name"] == "Kallol"  # absent = unchanged
    assert client.patch("/api/me", json={"name": ""}).json()["name"] is None
    client.patch("/api/me", json={"name": "K"})
    assert client.patch("/api/me", json={"name": None}).json()["name"] is None
    assert client.patch("/api/me", json={"name": "x" * 60}).status_code == 200
    assert client.patch("/api/me", json={"name": "x" * 61}).status_code == 422
    assert client.get("/api/me").json()["name"] == "x" * 60
