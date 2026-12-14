"""
Pydantic schemas used by the API layer.
These are separate from the MongoDB documents so we control exactly
what goes in and what comes out of each endpoint.

Watchlist input is validated with the same fli parsers the scanner uses, so an
entry that saves is an entry that can be scanned.
"""

import re
from datetime import date, datetime, timezone

from fli.core import build_time_restrictions, parse_cabin_class, parse_max_stops, resolve_airport
from fli.models import Currency
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

# Longest date window one watchlist entry may sweep.
MAX_DATE_RANGE_DAYS = 180

TRIP_TYPES = ("ONE_WAY", "ROUND_TRIP")
CURRENCIES = {c.value for c in Currency}


# ── Field validators (shared by create + update) ──────────────────────────────


def skip_none(fn):
    """Let explicit nulls through; Pydantic's type check handles required fields."""
    def wrapper(v):
        return None if v is None else fn(v)
    return wrapper


def _with_fli(parser, value: str) -> str:
    """Normalise to upper case and let the fli parser reject bad values."""
    value = value.strip().upper()
    try:
        parser(value)
    except Exception as exc:  # fli raises ParseError with a readable message
        raise ValueError(str(exc)) from None
    return value


def validate_airport(v: str) -> str:
    return _with_fli(resolve_airport, v)


def validate_cabin(v: str) -> str:
    return _with_fli(parse_cabin_class, v)


def validate_stops(v: str) -> str:
    return _with_fli(parse_max_stops, v)


def validate_currency(v: str) -> str:
    v = v.strip().upper()
    if v not in CURRENCIES:
        raise ValueError(f"Unsupported currency '{v}'. Supported: {', '.join(sorted(CURRENCIES))}")
    return v


def validate_trip_type(v: str) -> str:
    v = v.strip().upper()
    if v not in TRIP_TYPES:
        raise ValueError(f"trip_type must be one of {', '.join(TRIP_TYPES)}")
    return v


def validate_date(v: str) -> str:
    try:
        return datetime.strptime(v.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError(f"Invalid date '{v}'. Expected YYYY-MM-DD") from None


def validate_window(v: str) -> str:
    v = v.strip()
    try:
        build_time_restrictions(departure_window=v)
    except Exception as exc:
        raise ValueError(str(exc)) from None
    return v


def check_date_range(start: str, end: str) -> None:
    """Cross-field rules for a watchlist search window. Raises ValueError."""
    start_d, end_d = date.fromisoformat(start), date.fromisoformat(end)
    if start_d > end_d:
        raise ValueError("date_range_start must be on or before date_range_end")
    if end_d < date.today():
        raise ValueError("date_range_end is in the past")
    if (end_d - start_d).days > MAX_DATE_RANGE_DAYS:
        raise ValueError(f"Date range can be at most {MAX_DATE_RANGE_DAYS} days")


# ── Watchlist ─────────────────────────────────────────────────────────────────


class WatchlistCreate(BaseModel):
    origin: str = Field(..., description="IATA airport code, e.g. DEL")
    destination: str = Field(..., description="IATA airport code, e.g. BOM")
    date_range_start: str = Field(..., description="YYYY-MM-DD")
    date_range_end: str = Field(..., description="YYYY-MM-DD")
    cabin_class: str = Field(default="ECONOMY", description="ECONOMY | PREMIUM_ECONOMY | BUSINESS | FIRST")
    max_stops: str = Field(default="ANY", description="ANY | NON_STOP | ONE_STOP | TWO_PLUS_STOPS")
    passengers: int = Field(default=1, ge=1, le=9)
    trip_type: str = Field(default="ONE_WAY", description="ONE_WAY | ROUND_TRIP")
    currency: str = Field(default="INR", description="ISO 4217 currency code, e.g. INR, USD, EUR")
    max_price: float = Field(..., gt=0, description="Alert when cheapest price drops below this")
    # No notify_email: alerts go to the account email. Unknown fields (old
    # clients still sending notify_email) are ignored, not rejected.
    departure_window: str | None = Field(
        default=None,
        description="Departure time filter in 'HH-HH' format, e.g. '6-20' (6am–8pm)",
    )
    max_layover: int | None = Field(
        default=None,
        ge=1,
        description="Maximum layover in minutes for connecting flights",
    )

    _origin = field_validator("origin", "destination")(skip_none(validate_airport))
    _cabin = field_validator("cabin_class")(skip_none(validate_cabin))
    _stops = field_validator("max_stops")(skip_none(validate_stops))
    _currency = field_validator("currency")(skip_none(validate_currency))
    _trip_type = field_validator("trip_type")(skip_none(validate_trip_type))
    _dates = field_validator("date_range_start", "date_range_end")(skip_none(validate_date))
    _window = field_validator("departure_window")(skip_none(validate_window))

    @model_validator(mode="after")
    def _check_route_and_dates(self):
        if self.origin == self.destination:
            raise ValueError("origin and destination must differ")
        check_date_range(self.date_range_start, self.date_range_end)
        return self


class WatchlistUpdate(BaseModel):
    """All fields optional. Validators run only on fields that are sent."""

    max_price: float | None = Field(default=None, gt=0)
    date_range_start: str | None = None
    date_range_end: str | None = None
    cabin_class: str | None = None
    max_stops: str | None = None
    passengers: int | None = Field(default=None, ge=1, le=9)
    trip_type: str | None = None
    currency: str | None = None
    is_active: bool | None = None
    departure_window: str | None = None
    max_layover: int | None = Field(default=None, ge=1)

    _cabin = field_validator("cabin_class")(skip_none(validate_cabin))
    _stops = field_validator("max_stops")(skip_none(validate_stops))
    _currency = field_validator("currency")(skip_none(validate_currency))
    _trip_type = field_validator("trip_type")(skip_none(validate_trip_type))
    _dates = field_validator("date_range_start", "date_range_end")(skip_none(validate_date))
    _window = field_validator("departure_window")(skip_none(validate_window))


class WatchlistRead(BaseModel):
    id: int
    origin: str
    destination: str
    date_range_start: str
    date_range_end: str
    cabin_class: str
    max_stops: str
    passengers: int
    trip_type: str
    currency: str
    max_price: float
    notify_email: str  # always the owner's account email
    departure_window: str | None = None
    max_layover: int | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ── Price history ─────────────────────────────────────────────────────────────


class PriceHistoryRead(BaseModel):
    id: int
    watchlist_id: int
    checked_at: datetime
    cheapest_price: float
    best_date: str | None

    model_config = {"from_attributes": True}


# ── Manual trigger response ───────────────────────────────────────────────────


class ScanResult(BaseModel):
    watchlist_id: int
    origin: str
    destination: str
    cheapest_price: float | None
    currency: str | None
    best_date: str | None
    booking_url: str | None
    best_flight: "BestFlightSchema | None"
    alert_triggered: bool
    message: str


class BestFlightSchema(BaseModel):
    airline: str
    flight_number: str
    departure: str
    arrival: str
    stops: int
    duration_minutes: int


# ── Auth ──────────────────────────────────────────────────────────────────────


def _utc(v: datetime) -> datetime:
    """Mongo hands back naive UTC; make it aware so it serialises with `Z`."""
    if v.tzinfo is None:
        return v.replace(tzinfo=timezone.utc)
    return v.astimezone(timezone.utc)


class _EmailIn(BaseModel):
    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("email")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.lower()


class OtpRequestIn(_EmailIn):
    pass


class OtpVerifyIn(_EmailIn):
    code: str = Field(..., description="The 6-digit code from the email")

    @field_validator("code")
    @classmethod
    def _six_digits(cls, v: str) -> str:
        v = re.sub(r"\s+", "", v)
        if not re.fullmatch(r"[0-9]{6}", v):
            raise ValueError("code must be exactly 6 digits")
        return v


class RefreshIn(BaseModel):
    refresh_token: str


class OtpRequestOut(BaseModel):
    message: str
    expires_in: int
    resend_in: int


class UserRead(BaseModel):
    id: str
    email: str
    name: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}

    _created = field_validator("created_at")(_utc)


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserRead


class VerifyOut(TokenOut):
    is_new_user: bool


class MeUpdate(BaseModel):
    """Only `name` is editable. Unknown fields (e.g. email) are ignored."""

    name: str | None = Field(default=None, description="1–60 chars; null or empty clears it")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 60:
            raise ValueError("name must be at most 60 characters")
        return v
