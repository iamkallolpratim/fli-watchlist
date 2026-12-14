from datetime import date, timedelta

import pytest

from app.db.mongo import ALERTS_SENT, OTP_CODES, PRICE_HISTORY, REFRESH_TOKENS, USERS, WATCHLIST
from app.scheduler.scanner import scan_all_active

START = (date.today() + timedelta(days=10)).isoformat()
END = (date.today() + timedelta(days=20)).isoformat()
ENTRY = {"origin": "DEL", "destination": "BOM", "date_range_start": START, "date_range_end": END, "max_price": 5000}


@pytest.fixture
def two_users(anon, make_user):
    a, ha = make_user("a@example.com")
    b, hb = make_user("b@example.com")
    return a, ha, b, hb


def create(anon, headers, **extra):
    r = anon.post("/api/watchlist", json={**ENTRY, **extra}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_create_uses_account_email_and_hides_user_id(anon, db, two_users):
    a, ha, *_ = two_users
    entry = create(anon, ha, notify_email="someone-else@example.com")
    assert entry["notify_email"] == "a@example.com"
    assert "user_id" not in entry
    assert db[WATCHLIST].find_one({"_id": entry["id"]})["user_id"] == a.id


def test_patch_ignores_notify_email(anon, two_users):
    _, ha, *_ = two_users
    entry = create(anon, ha)
    r = anon.patch(f"/api/watchlist/{entry['id']}", json={"notify_email": "x@evil.test", "max_price": 4000}, headers=ha)
    assert r.status_code == 200
    assert r.json()["notify_email"] == "a@example.com"
    assert r.json()["max_price"] == 4000


def test_b_cannot_see_or_touch_a(anon, db, scans, two_users):
    a, ha, b, hb = two_users
    entry = create(anon, ha)
    eid = entry["id"]
    anon.post(f"/api/scan/{eid}", headers=ha)  # gives A a price snapshot
    assert db[PRICE_HISTORY].count_documents({"watchlist_id": eid}) == 1

    assert anon.get("/api/watchlist", headers=hb).json() == []
    for method, path, body in [
        ("GET", f"/api/watchlist/{eid}", None),
        ("PATCH", f"/api/watchlist/{eid}", {"max_price": 1}),
        ("PATCH", f"/api/watchlist/{eid}", {"date_range_end": END}),
        ("DELETE", f"/api/watchlist/{eid}", None),
        ("GET", f"/api/results/{eid}", None),
        ("GET", f"/api/results/{eid}/latest", None),
        ("POST", f"/api/scan/{eid}", None),
    ]:
        r = anon.request(method, path, json=body, headers=hb)
        assert r.status_code == 404, (method, path, r.status_code)
        assert r.json() == {"detail": "Watchlist entry not found"}

    # nothing changed for A
    assert anon.get(f"/api/watchlist/{eid}", headers=ha).json()["max_price"] == 5000
    assert len(anon.get(f"/api/results/{eid}", headers=ha).json()) == 1
    assert anon.get(f"/api/results/{eid}/latest", headers=ha).status_code == 200
    assert len(scans.calls) == 1


def test_scan_all_only_scans_mine(anon, db, scans, two_users):
    a, ha, b, hb = two_users
    ea = create(anon, ha)
    eb = create(anon, hb, origin="BLR")
    r = anon.post("/api/scan", headers=hb)
    assert r.status_code == 200
    assert [x["watchlist_id"] for x in r.json()] == [eb["id"]]
    assert [c["origin"] for c in scans.calls] == ["BLR"]
    assert db[PRICE_HISTORY].count_documents({"watchlist_id": ea["id"]}) == 0

    # the cron (no user filter) still scans everyone
    assert {x["watchlist_id"] for x in scan_all_active(db=db)} == {ea["id"], eb["id"]}


def test_list_only_mine_newest_first(anon, two_users):
    _, ha, _, hb = two_users
    e1 = create(anon, ha)
    e2 = create(anon, ha, origin="BLR")
    create(anon, hb)
    assert [e["id"] for e in anon.get("/api/watchlist", headers=ha).json()] == [e2["id"], e1["id"]]


def test_ownerless_entries_invisible(anon, db, two_users):
    _, ha, *_ = two_users
    db[WATCHLIST].insert_one({"_id": 999, **ENTRY, "notify_email": "a@example.com"})
    assert anon.get("/api/watchlist", headers=ha).json() == []
    assert anon.get("/api/watchlist/999", headers=ha).status_code == 404


def test_alert_goes_to_owner(anon, db, scans, mailbox, two_users):
    _, ha, *_ = two_users
    entry = create(anon, ha)  # threshold 5000, fake scan finds 4000
    r = anon.post(f"/api/scan/{entry['id']}", headers=ha)
    assert r.json()["alert_triggered"] is True
    assert [m["to"] for m in mailbox.sent] == ["a@example.com"]


def test_delete_me_removes_everything(anon, db, scans, mailbox, two_users):
    a, ha, b, hb = two_users
    # A signs in for real so there are refresh tokens and an OTP record
    anon.post("/api/auth/otp/request", json={"email": "a@example.com"})
    tokens = anon.post(
        "/api/auth/otp/verify", json={"email": "a@example.com", "code": mailbox.code_for("a@example.com")}
    ).json()
    ea = create(anon, ha)
    anon.post(f"/api/scan/{ea['id']}", headers=ha)  # history + alert
    eb = create(anon, hb)
    anon.post(f"/api/scan/{eb['id']}", headers=hb)
    assert db[ALERTS_SENT].count_documents({"watchlist_id": ea["id"]}) == 1

    assert anon.delete("/api/me", headers=ha).status_code == 204

    assert db[USERS].find_one({"_id": a.id}) is None
    assert db[WATCHLIST].count_documents({"user_id": a.id}) == 0
    assert db[PRICE_HISTORY].count_documents({"watchlist_id": ea["id"]}) == 0
    assert db[ALERTS_SENT].count_documents({"watchlist_id": ea["id"]}) == 0
    assert db[REFRESH_TOKENS].count_documents({"user_id": a.id}) == 0
    assert db[OTP_CODES].find_one({"_id": "a@example.com"}) is None
    assert anon.get("/api/me", headers=ha).status_code == 401
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert anon.get("/api/watchlist", headers=bearer).status_code == 401
    assert anon.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401

    # B untouched
    assert len(anon.get("/api/watchlist", headers=hb).json()) == 1
    assert db[PRICE_HISTORY].count_documents({"watchlist_id": eb["id"]}) == 1
