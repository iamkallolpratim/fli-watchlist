import re
import threading
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api.routes import results
from app.core.config import settings
from app.db.mongo import client as mongo_client
from app.db.mongo import create_indexes, get_db
from app.main import app
from app.scheduler import scanner
from app.services import alert_service, fli_service, otp_service, search_cache
from app.services.auth_tokens import create_access_token
from app.services.fli_service import DatePriceResult, FlightSearchError, FlightSummary
from app.services.users import login_user

TEST_DB = "fli_watchlist_test"

TRAVEL_DATE = (date.today() + timedelta(days=30)).isoformat()


def make_flights(n: int, base: float = 3000.0) -> list[FlightSummary]:
    return [
        FlightSummary(
            price=base + i * 100,
            currency="INR",
            departure=f"{TRAVEL_DATE} 0{i % 10}:00",
            arrival=f"{TRAVEL_DATE} 1{i % 10}:00",
            airline="IndiGo",
            flight_number=f"6E{100 + i}",
            stops=0,
            duration_minutes=130,
            booking_url="https://example.test",
        )
        for i in range(n)
    ]


class FakeFli:
    """Stands in for the live fli calls; counts calls, can block or fail."""

    def __init__(self):
        self.flight_calls = []
        self.calendar_calls = []
        self.flights = make_flights(12)
        self.fail: Exception | None = None
        self.calendar_fail: Exception | None = None
        self.gate = threading.Event()
        self.gate.set()

    def search_flights_on_date(self, **kw):
        self.flight_calls.append(kw)
        self.gate.wait(5)
        if self.fail:
            raise self.fail
        return list(self.flights)

    def search_date_prices(self, **kw):
        self.calendar_calls.append(kw)
        if self.calendar_fail:
            raise self.calendar_fail
        return [{"date": kw["start_date"], "price": 2999.0, "currency": kw["currency"]}]


@pytest.fixture
def db():
    """A real, separate Mongo database, dropped before and after every test."""
    mongo_client.drop_database(TEST_DB)
    database = mongo_client[TEST_DB]
    create_indexes(database)
    yield database
    mongo_client.drop_database(TEST_DB)


class Mailbox:
    """Captures emails instead of calling Resend."""

    def __init__(self):
        self.sent: list[dict] = []
        self.fail = False

    def send(self, to, subject, html, text=None):
        if self.fail:
            raise otp_service.EmailSendError("boom")
        self.sent.append({"to": to, "subject": subject, "html": html, "text": text})
        return True

    def code_for(self, email: str) -> str:
        for msg in reversed(self.sent):
            if msg["to"] == email:
                return re.match(r"(\d{6}) is your Fli sign-in code", msg["subject"]).group(1)
        raise AssertionError(f"no code sent to {email}")


class FakeScanner:
    """Stands in for the watchlist date sweep; records which entries it saw."""

    def __init__(self):
        self.calls = []

    def search_cheapest_dates(self, **kw):
        self.calls.append(kw)
        return DatePriceResult(date=TRAVEL_DATE, price=4000.0, currency=kw.get("currency", "INR"), raw=[])


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    box = Mailbox()
    monkeypatch.setattr(otp_service, "send_email", box.send)
    monkeypatch.setattr(alert_service, "send_email", box.send)
    return box


@pytest.fixture
def scans(monkeypatch):
    fake = FakeScanner()
    monkeypatch.setattr(scanner, "search_cheapest_dates", fake.search_cheapest_dates)
    return fake


@pytest.fixture
def fli(monkeypatch):
    fake = FakeFli()
    monkeypatch.setattr(fli_service, "search_flights_on_date", fake.search_flights_on_date)
    monkeypatch.setattr(fli_service, "search_date_prices", fake.search_date_prices)
    monkeypatch.setattr(results, "search_flights_on_date", fake.search_flights_on_date)
    monkeypatch.setattr(settings, "search_fresh_seconds", 600)
    monkeypatch.setattr(settings, "search_max_age_seconds", 21600)
    search_cache._inflight.clear()
    yield fake
    fake.gate.set()


@pytest.fixture
def anon(db, fli, scans):
    """Unauthenticated client against the test database."""
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)  # no `with`: skips lifespan (real Mongo + scheduler)
    app.dependency_overrides.clear()


@pytest.fixture
def make_user(db):
    """make_user(email) -> (user, {"Authorization": "Bearer …"}) without the OTP dance."""

    def _make(email: str = "a@example.com"):
        user, _ = login_user(db, email)
        token, _ = create_access_token(user.id)
        return user, {"Authorization": f"Bearer {token}"}

    return _make


@pytest.fixture
def client(anon, make_user):
    """Client signed in as a@example.com."""
    _, headers = make_user("a@example.com")
    anon.headers.update(headers)
    return anon


def wait_idle(timeout: float = 5.0) -> None:
    """Block until every in-flight scrape has finished."""
    for fut in list(search_cache._inflight.values()):
        try:
            fut.result(timeout)
        except FlightSearchError:
            pass
