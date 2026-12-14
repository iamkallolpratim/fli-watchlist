import json
from datetime import timedelta

from app.db.mongo import SEARCH_CACHE
from app.services import search_cache
from app.services.fli_service import FlightSearchError
from app.services.search_cache import SearchParams

from .conftest import TRAVEL_DATE, make_flights, wait_idle

BODY = {"origin": "del", "destination": "BOM", "departure_date": TRAVEL_DATE}
PARAMS = SearchParams(origin="DEL", destination="BOM", departure_date=TRAVEL_DATE)


def post(client, **extra):
    return client.post("/api/search/instant", json={**BODY, **extra})


# ── POST /api/search/instant ──────────────────────────────────────────────────


def test_miss_goes_live_then_hits_cache(client, fli):
    first = post(client)
    assert first.status_code == 200
    a = first.json()
    assert a["source"] == "live" and a["stale"] is False
    assert a["origin"] == "DEL" and a["count"] == 12
    assert a["flights"][0]["price"] == 3000.0
    assert a["flights"][0]["booking_url"]

    b = post(client).json()
    assert b["source"] == "cache" and b["stale"] is False
    assert b["flights"] == a["flights"]
    assert len(fli.flight_calls) == 1


def test_top_n_slices_without_new_scrape(client, fli):
    post(client)
    r = post(client, top_n=3).json()
    assert r["count"] == 3 and [f["price"] for f in r["flights"]] == [3000.0, 3100.0, 3200.0]
    assert len(fli.flight_calls) == 1


def test_currency_and_cabin_are_part_of_key(client, fli):
    post(client)
    usd = post(client, currency="usd").json()
    assert usd["source"] == "live" and usd["currency"] == "USD"
    assert post(client, cabin_class="business").json()["source"] == "live"
    assert len(fli.flight_calls) == 3
    assert fli.flight_calls[1]["currency"] == "USD"


def test_stale_entry_served_and_refreshed_once(client, db, fli):
    post(client)
    db[SEARCH_CACHE].update_many({}, {"$set": {"fetched_at": search_cache._now() - timedelta(hours=1)}})
    fli.flights = make_flights(2, base=1500.0)

    r = post(client).json()
    assert r["source"] == "cache" and r["stale"] is True
    assert r["flights"][0]["price"] == 3000.0           # old answer, instantly
    wait_idle()
    assert len(fli.flight_calls) == 2                    # one background refresh

    fresh = post(client).json()
    assert fresh["stale"] is False and fresh["flights"][0]["price"] == 1500.0


def test_failure_is_502_and_not_cached(client, db, fli):
    fli.fail = FlightSearchError("rate limited")
    r = post(client)
    assert r.status_code == 502
    assert r.json()["detail"] == "Flight search failed: rate limited"
    assert db[SEARCH_CACHE].count_documents({}) == 0

    fli.fail = None
    assert post(client).json()["source"] == "live"


def test_failed_refresh_keeps_old_entry(client, db, fli):
    post(client)
    db[SEARCH_CACHE].update_many({}, {"$set": {"fetched_at": search_cache._now() - timedelta(hours=1)}})
    fli.fail = FlightSearchError("down")
    assert post(client).json()["stale"] is True
    wait_idle()
    again = post(client).json()
    assert again["source"] == "cache" and again["flights"][0]["price"] == 3000.0


def test_validation_errors_are_422(client):
    assert post(client, origin="XXXX").status_code == 422
    assert post(client, departure_date="27-12-2026").status_code == 422
    assert post(client, currency="DOGE").status_code == 422
    assert post(client, passengers=12).status_code == 422


def test_identical_concurrent_fetches_share_one_scrape(db, fli):
    fli.gate.clear()
    f1 = search_cache.fetch(db, PARAMS)
    f2 = search_cache.fetch(db, PARAMS)
    assert f1 is f2
    fli.gate.set()
    assert f1.result(5)["data"][0]["price"] == 3000.0
    assert len(fli.flight_calls) == 1
    assert search_cache._inflight == {}


def test_ad_hoc_search_warms_instant_cache(client, fli):
    r = client.post("/api/search", json=BODY)
    assert r.status_code == 200 and "source" not in r.json()   # old contract unchanged
    assert post(client).json()["source"] == "cache"
    assert len(fli.flight_calls) == 1


def test_calendar_window_clamps_to_today():
    from datetime import date

    today = date.today().isoformat()
    assert search_cache.calendar_window(today)[0] == today
    assert search_cache.calendar_window("2000-01-01") is None


# ── GET /api/search/stream ────────────────────────────────────────────────────


def stream(client, **extra) -> list[tuple[str, dict]]:
    with client.stream("GET", "/api/search/stream", params={**BODY, **extra}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def test_stream_cold(client, fli):
    events = stream(client, top_n=2)
    names = [n for n, _ in events]
    assert names[0] == "status" and names[-1] == "done"
    assert sorted(names[1:-1]) == ["calendar", "flights"]
    flights = dict(events)["flights"]
    assert flights["source"] == "live" and flights["count"] == 2
    cal = dict(events)["calendar"]
    assert cal["days"][0]["price"] == 2999.0


def test_stream_warm_is_cache_only(client, fli):
    stream(client)
    events = stream(client)
    assert [n for n, _ in events] == ["cached", "calendar", "done"]
    assert all(d.get("source", "cache") == "cache" for _, d in events)
    assert len(fli.flight_calls) == 1 and len(fli.calendar_calls) == 1


def test_stream_stale_sends_cached_then_live(client, db, fli):
    stream(client)
    db[SEARCH_CACHE].update_many({}, {"$set": {"fetched_at": search_cache._now() - timedelta(hours=1)}})
    names = [n for n, _ in stream(client)]
    assert names[:3] == ["cached", "status", "calendar"]
    assert sorted(names[3:-1]) == ["calendar", "flights"] and names[-1] == "done"


def test_stream_error_event(client, fli):
    fli.fail = FlightSearchError("boom")
    fli.calendar_fail = FlightSearchError("cal boom")
    events = stream(client)
    errors = sorted((d["stage"], d["status"]) for n, d in events if n == "error")
    assert errors == [("calendar", 502), ("flights", 502)]
    assert events[-1][0] == "done"


def test_stream_validation_422(client):
    r = client.get("/api/search/stream", params={**BODY, "origin": "ZZZZ"})
    assert r.status_code == 422
