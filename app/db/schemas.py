"""
Pydantic schemas used by the API layer.
These are separate from the SQLAlchemy models so we control exactly
what goes in and what comes out of each endpoint.
"""

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator


# ── Watchlist ─────────────────────────────────────────────────────────────────


class WatchlistCreate(BaseModel):
    origin: str = Field(..., min_length=3, max_length=3, description="IATA airport code, e.g. JFK")
    destination: str = Field(..., min_length=3, max_length=3, description="IATA airport code, e.g. LHR")
    date_range_start: str = Field(..., description="YYYY-MM-DD")
    date_range_end: str = Field(..., description="YYYY-MM-DD")
    cabin_class: str = Field(default="ECONOMY", description="ECONOMY | PREMIUM_ECONOMY | BUSINESS | FIRST")
    max_stops: str = Field(default="ANY", description="ANY | NON_STOP | ONE_STOP | TWO_PLUS_STOPS")
    passengers: int = Field(default=1, ge=1, le=9)
    trip_type: str = Field(default="ONE_WAY", description="ONE_WAY | ROUND_TRIP")
    currency: str = Field(default="INR", description="ISO 4217 currency code, e.g. INR, USD, EUR")
    max_price: float = Field(..., gt=0, description="Alert when cheapest price drops below this")
    notify_email: str = Field(..., description="Email address for price-drop alerts")
    departure_window: str | None = Field(
        default=None,
        description="Departure time filter in 'HH-HH' format, e.g. '6-20' (6am–8pm)",
    )
    max_layover: int | None = Field(
        default=None,
        ge=1,
        description="Maximum layover in minutes for connecting flights",
    )

    @field_validator("origin", "destination", mode="before")
    @classmethod
    def uppercase_iata(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("cabin_class", mode="before")
    @classmethod
    def uppercase_cabin(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("max_stops", mode="before")
    @classmethod
    def uppercase_stops(cls, v: str) -> str:
        return v.strip().upper()


class WatchlistUpdate(BaseModel):
    max_price: float | None = Field(default=None, gt=0)
    date_range_start: str | None = None
    date_range_end: str | None = None
    cabin_class: str | None = None
    max_stops: str | None = None
    passengers: int | None = Field(default=None, ge=1, le=9)
    trip_type: str | None = None
    currency: str | None = None
    notify_email: str | None = None
    is_active: bool | None = None
    departure_window: str | None = None
    max_layover: int | None = Field(default=None, ge=1)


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
    notify_email: str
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


# ── Group Trip Optimizer schemas ──────────────────────────────────────────────


class MemberInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    home_airport: str = Field(..., min_length=3, max_length=3)
    passengers: int = Field(default=1, ge=1, le=9)

    def model_post_init(self, __context):
        self.home_airport = self.home_airport.upper()


class GroupTripCreate(BaseModel):
    members: list[MemberInput] = Field(..., min_length=2, max_length=10)
    destinations: list[str] = Field(..., min_length=1, max_length=20,
                                    description="IATA destination codes to compare")
    date_range_start: str = Field(..., description="YYYY-MM-DD")
    date_range_end: str = Field(..., description="YYYY-MM-DD")
    cabin_class: str = Field(default="ECONOMY")
    max_stops: str = Field(default="ANY")
    currency: str = Field(default="INR")
    trip_duration_days: int = Field(default=0, ge=0,
                                    description="0 = one-way, >0 = round-trip of this many days")
    departure_window: str | None = Field(
        default=None,
        description="Departure time filter 'HH-HH' applied to all member searches, e.g. '6-20'",
    )
    max_layover: int | None = Field(
        default=None,
        ge=1,
        description="Maximum layover in minutes for all member legs",
    )

    def model_post_init(self, __context):
        self.destinations = [d.upper() for d in self.destinations]
        self.cabin_class = self.cabin_class.upper()
        self.max_stops = self.max_stops.upper()
        self.currency = self.currency.upper()


class MemberBreakdownItem(BaseModel):
    member: str
    home_airport: str
    price: float
    booking_url: str


class TripResultRead(BaseModel):
    id: int
    destination: str
    departure_date: str
    return_date: str | None
    total_cost: float
    per_person_avg: float
    member_breakdown: list[MemberBreakdownItem]
    booking_urls: dict[str, str]
    vote_count: int = 0

    model_config = {"from_attributes": True}


class GroupTripRead(BaseModel):
    id: int
    share_token: str
    share_url: str
    date_range_start: str
    date_range_end: str
    cabin_class: str
    max_stops: str
    currency: str
    trip_duration_days: int
    status: str
    members: list[dict]
    results: list[TripResultRead]
    created_at: datetime

    model_config = {"from_attributes": True}


class PollVoteCreate(BaseModel):
    member_name: str
    result_id: int


class PollVoteRead(BaseModel):
    result_id: int
    destination: str
    departure_date: str
    votes: int
    voters: list[str]