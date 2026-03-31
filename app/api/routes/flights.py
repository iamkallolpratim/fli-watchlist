"""
flights.py – Drop-in replacement for the paid 3rd-party /flights endpoint.

POST /flights  – accepts the exact same JSON body and returns a response
that matches the 3rd-party structure field-for-field.

Add to app/main.py:
    from app.api.routes.flights import router as flights_router
    app.include_router(flights_router)
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from fli.core import build_flight_segments, parse_airlines, resolve_airport
from fli.core.parsers import ParseError
from fli.models import FlightSearchFilters, PassengerInfo
from fli.models.airline import Airline
from fli.models.airport import Airport
from fli.models.google_flights.base import MaxStops, SeatType, SortBy
from fli.search import SearchFlights
from app.services.fli_service import build_google_flights_url

logger = logging.getLogger(__name__)

router = APIRouter(tags=["flights-compat"])

# Full-service carriers — everything else is LCC
FSC_CARRIERS = {
    "AI", "SQ", "MH", "TG", "GA", "CX", "EK", "EY", "QR",
    "ET", "KE", "NH", "JL", "BA", "AF", "LH", "UA", "AA",
    "DL", "CA", "MU", "CZ", "BR", "CI", "OZ", "UL", "KL",
    "IB", "TK", "MS", "RJ", "SV",
}

GSTATIC_LOGO = "https://www.gstatic.com/flights/airline_logos/70px/{code}.png"
GSTATIC_MULTI = "https://www.gstatic.com/flights/airline_logos/70px/multi.png"


# ─────────────────────────────────────────────────────────────────────────────
# Request schema  (exact mirror of the 3rd-party payload)
# ─────────────────────────────────────────────────────────────────────────────

class FlightsRequest(BaseModel):
    sessionId: int | str = Field(..., description="Caller session ID – echoed back")
    departure_id: str
    arrival_id: str
    outbound_date: str                    # YYYY-MM-DD
    return_date: str | None = None        # required when type=1
    type: int = Field(2, description="1=round-trip, 2=one-way")
    adults: int = Field(1, ge=1)
    children: int = Field(0, ge=0)
    infants: int = Field(0, ge=0)
    stopovers: int = Field(2, ge=0)
    include_airlines: list[str] = Field(default_factory=list)
    max_flight_hours: float | None = None
    luggage_weight: float | None = None   # informational only
    start_day: str = "Both"              # informational only
    single_airline: bool = False         # informational only
    isDepartureDate: bool = True         # informational only
    currency: str = Field("USD", min_length=3, max_length=3)


# ─────────────────────────────────────────────────────────────────────────────
# Response schemas — field-for-field match with 3rd-party JSON
# ─────────────────────────────────────────────────────────────────────────────

class LayoverOut(BaseModel):
    name: str   # full airport name
    code: str   # IATA code
    duration: str


class FlightLegOut(BaseModel):
    departure_airport: str        # full name from Airport.value
    departure_airport_code: str   # IATA code
    arrival_airport: str
    arrival_airport_code: str
    departure_time: str           # "YYYY-MM-DD HH:MM"
    arrival_time: str
    duration: str                 # "2h 5m"               # not exposed by fli → "Unknown"
    airline: str                  # full name from Airline.value
    flight_number: str
    travel_class: str             # "Economy"               # not exposed by fli → "Unknown"
    airline_logo: str             # gstatic URL
    booking_url: str


class FlightOptionOut(BaseModel):
    flights: list[FlightLegOut]
    layovers: list[LayoverOut]
    total_duration: str
    price: float
    type: str              # "Round trip" | "One way"
    carrier_type: str      # "FSC" | "LCC"
    airline_logo: str      # single-carrier gstatic URL or multi.png
    booking_url: str
    departure_token: None = None
    booking_token: None = None


class FlightsResponse(BaseModel):
    sessionId: int | str
    flights: list[FlightOptionOut]


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _fmt(minutes: int) -> str:
    """123 → '2h 3m'"""
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m"


def _iata(attr: Any) -> str:
    """Extract plain IATA string from a fli Airport/Airline enum (strips leading _)."""
    return (attr.name if hasattr(attr, "name") else str(attr)).lstrip("_")


def _airport_name(airport: Airport) -> str:
    """Full display name directly from the fli Airport enum value."""
    return airport.value


def _airline_name(airline: Airline) -> str:
    """Full display name directly from the fli Airline enum value."""
    return airline.value


def _carrier_type(iata: str) -> str:
    return "FSC" if iata.upper() in FSC_CARRIERS else "LCC"


def _dominant_iata(legs: list[Any]) -> str:
    codes = [_iata(leg.airline) for leg in legs]
    return max(set(codes), key=codes.count) if codes else "ZZ"


def _option_logo(legs: list[Any]) -> str:
    """Single-carrier → gstatic logo for that carrier. Mixed → multi.png."""
    codes = {_iata(leg.airline) for leg in legs}
    if len(codes) == 1:
        return GSTATIC_LOGO.format(code=next(iter(codes)))
    return GSTATIC_MULTI




def _build_leg(leg: Any) -> FlightLegOut:
    airline_iata = _iata(leg.airline)
    raw_fn = leg.flight_number or ""
    # fli sometimes embeds the IATA twice — clean it up
    fn_clean = raw_fn.replace(airline_iata, "").strip()
    flight_number = f"{airline_iata} {fn_clean}" if fn_clean else airline_iata

    return FlightLegOut(
        # Airport full names come from Airport.value — no static dict needed
        departure_airport=_airport_name(leg.departure_airport),
        departure_airport_code=_iata(leg.departure_airport),
        arrival_airport=_airport_name(leg.arrival_airport),
        arrival_airport_code=_iata(leg.arrival_airport),
        departure_time=leg.departure_datetime.strftime("%Y-%m-%d %H:%M"),
        arrival_time=leg.arrival_datetime.strftime("%Y-%m-%d %H:%M"),
        duration=_fmt(leg.duration),           # not exposed by fli / Google Flights API
        # Airline full name comes from Airline.value — no static dict needed
        airline=_airline_name(leg.airline),
        flight_number=flight_number,
        travel_class="Economy",            # not exposed by fli / Google Flights API
        airline_logo=GSTATIC_LOGO.format(code=airline_iata),
        booking_url="",  # set by _build_option
    )


def _build_layovers(legs: list[Any]) -> list[LayoverOut]:
    """Compute layover gaps between consecutive legs."""
    layovers: list[LayoverOut] = []
    for i in range(len(legs) - 1):
        gap_min = int(
            (legs[i + 1].departure_datetime - legs[i].arrival_datetime).total_seconds() / 60
        )
        if gap_min > 0:
            via: Airport = legs[i].arrival_airport
            layovers.append(LayoverOut(
                name=_airport_name(via),       # full name from Airport.value
                code=_iata(via),
                duration=_fmt(gap_min),
            ))
    return layovers


def _build_option(flight: Any, is_round_trip: bool, currency: str = "USD", passengers: int = 1, return_date: str | None = None) -> FlightOptionOut:
    # fli returns a tuple (outbound, return) for round-trip results
    if isinstance(flight, tuple):
        outbound, _ = flight
        # Google Flights puts the combined RT price on the outbound leg
        price = outbound.price
        legs = outbound.legs
        duration = outbound.duration
    else:
        price = flight.price
        legs = flight.legs
        duration = flight.duration

    dominant = _dominant_iata(legs)

    # Build per-leg booking URLs using actual leg departure date/airports
    built_legs = []
    for leg in legs:
        bl = _build_leg(leg)
        bl.booking_url = build_google_flights_url(
            origin=_iata(leg.departure_airport),
            destination=_iata(leg.arrival_airport),
            departure_date=leg.departure_datetime.strftime("%Y-%m-%d"),
            cabin_class="ECONOMY",
            passengers=passengers,
            currency=currency,
            trip_type="ROUND_TRIP" if is_round_trip else "ONE_WAY",
            return_date=return_date if is_round_trip else None,
        )
        built_legs.append(bl)

    # Option-level booking URL — full journey (origin → final destination)
    first_leg = legs[0]
    option_booking_url = build_google_flights_url(
        origin=_iata(first_leg.departure_airport),
        destination=_iata(legs[-1].arrival_airport),
        departure_date=first_leg.departure_datetime.strftime("%Y-%m-%d"),
        cabin_class="ECONOMY",
        passengers=passengers,
        currency=currency,
        trip_type="ROUND_TRIP" if is_round_trip else "ONE_WAY",
        return_date=return_date if is_round_trip else None,
    )

    return FlightOptionOut(
        flights=built_legs,
        layovers=_build_layovers(legs),
        total_duration=_fmt(duration),
        price=round(price, 2),
        type="Round trip" if is_round_trip else "One way",
        carrier_type=_carrier_type(dominant),
        airline_logo=_option_logo(legs),
        booking_url=option_booking_url,
        departure_token=None,
        booking_token=None,
    )


def _map_stopovers(stopovers: int) -> MaxStops:
    return {
        0: MaxStops.NON_STOP,
        1: MaxStops.ONE_STOP_OR_FEWER,
        2: MaxStops.TWO_OR_FEWER_STOPS,
    }.get(stopovers, MaxStops.ANY)


# ─────────────────────────────────────────────────────────────────────────────
# Route
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/api/flights", response_model=FlightsResponse)
def search_flights_compat(payload: FlightsRequest) -> FlightsResponse:
    """
    Drop-in replacement for the paid 3rd-party /flights endpoint.

    Airport and airline display names are sourced directly from the fli library's
    Airport.value and Airline.value enums — no static lookup tables required.

    departure_token and booking_token are null (not applicable with fli).
    """
    is_round_trip = payload.type == 1
    return_date = payload.return_date if is_round_trip else None

    if is_round_trip and not return_date:
        logger.error("round-trip requested without return_date")
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Resolve airports using fli ────────────────────────────────────────────
    try:
        origin_airport = resolve_airport(payload.departure_id.upper())
        dest_airport = resolve_airport(payload.arrival_id.upper())
    except (ParseError, Exception) as exc:
        logger.error("airport resolution failed: %s", exc)
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Airlines filter ───────────────────────────────────────────────────────
    try:
        airlines = parse_airlines(payload.include_airlines) if payload.include_airlines else None
    except Exception:
        airlines = None

    # ── max_duration: hours → minutes ────────────────────────────────────────
    max_dur_min: int | None = (
        int(payload.max_flight_hours * 60) if payload.max_flight_hours else None
    )

    # ── Build flight segments ─────────────────────────────────────────────────
    try:
        segments, resolved_trip_type = build_flight_segments(
            origin=origin_airport,
            destination=dest_airport,
            departure_date=payload.outbound_date,
            return_date=return_date,
        )
    except Exception as exc:
        logger.error("segment build failed: %s", exc)
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Search filters ────────────────────────────────────────────────────────
    filters = FlightSearchFilters(
        trip_type=resolved_trip_type,
        passenger_info=PassengerInfo(
            adults=payload.adults,
            children=payload.children,
            infants_on_lap=payload.infants,
        ),
        flight_segments=segments,
        stops=_map_stopovers(payload.stopovers),
        seat_type=SeatType.ECONOMY,
        airlines=airlines,
        max_duration=max_dur_min,
        sort_by=SortBy.CHEAPEST,
    )

    # ── Execute search ────────────────────────────────────────────────────────
    try:
        raw = SearchFlights().search(filters, top_n=25) or []
    except Exception as exc:
        logger.error("fli search failed: %s", exc, exc_info=True)
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Filter zero-price results ─────────────────────────────────────────────
    # fli returns tuples (outbound, return) for round-trip, single objects for one-way.
    def _outbound(f):
        return f[0] if isinstance(f, tuple) else f

    valid = [f for f in raw if _outbound(f).price > 0]

    # ── Deduplicate ───────────────────────────────────────────────────────────
    # For round-trip fli returns (outbound x return) pairs — e.g. top_n=5 outbound
    # flights x 5 return flights = up to 25 tuples. Since we only display the
    # outbound leg, identical outbound flights paired with different return flights
    # produce duplicate rows in the response. Keep only the first occurrence of
    # each unique outbound flight, identified by (flight_number, departure_time).
    def _fingerprint(f) -> str:
        ob = _outbound(f)
        first_leg = ob.legs[0]
        return (
            f"{_iata(first_leg.airline)}"
            f"{first_leg.flight_number}"
            f"{first_leg.departure_datetime.isoformat()}"
        )

    seen: set[str] = set()
    deduped = []
    for f in valid:
        fp = _fingerprint(f)
        if fp not in seen:
            seen.add(fp)
            deduped.append(f)

    logger.info(
        "%d raw -> %d valid -> %d unique results for %s->%s on %s",
        len(raw), len(valid), len(deduped),
        payload.departure_id, payload.arrival_id, payload.outbound_date,
    )

    return FlightsResponse(
        sessionId=payload.sessionId,
        flights=[
            _build_option(
                f,
                is_round_trip,
                currency=payload.currency.upper(),
                passengers=payload.adults + payload.children + payload.infants,
                return_date=return_date,
            )
            for f in deduped
        ],
    )