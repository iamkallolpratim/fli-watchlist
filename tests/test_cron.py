from datetime import date, timedelta

import pytest

from app.db.mongo import PRICE_HISTORY

START = (date.today() + timedelta(days=10)).isoformat()
END = (date.today() + timedelta(days=20)).isoformat()
ENTRY = {"origin": "DEL", "destination": "BOM", "date_range_start": START, "date_range_end": END, "max_price": 5000}
CRON = {"X-Appengine-Cron": "true"}


@pytest.fixture
def on_gae(monkeypatch):
    monkeypatch.setenv("GAE_APPLICATION", "s~fli-test")


def test_cron_scans_every_users_entries(anon, db, make_user, scans, on_gae):
    for email in ("a@example.com", "b@example.com"):
        _, h = make_user(email)
        assert anon.post("/api/watchlist", json=ENTRY, headers=h).status_code == 201

    r = anon.get("/internal/cron/scan", headers=CRON)
    assert r.status_code == 200, r.text
    # FakeScanner price 4000 < max_price 5000 → both entries alert
    assert r.json() == {"scanned": 2, "alerts_sent": 2}
    assert len(scans.calls) == 2
    assert db[PRICE_HISTORY].count_documents({}) == 2


def test_cron_rejects_missing_header(anon, scans, on_gae):
    assert anon.get("/internal/cron/scan").status_code == 403
    assert anon.get("/internal/cron/scan", headers={"X-Appengine-Cron": "1"}).status_code == 403
    assert scans.calls == []


def test_cron_header_ignored_off_app_engine(anon, scans, monkeypatch):
    # Outside App Engine nothing strips the header, so anyone could forge it
    monkeypatch.delenv("GAE_APPLICATION", raising=False)
    assert anon.get("/internal/cron/scan", headers=CRON).status_code == 403
    assert scans.calls == []


def test_cron_not_in_openapi(anon):
    assert "/internal/cron/scan" not in anon.get("/openapi.json").json()["paths"]
