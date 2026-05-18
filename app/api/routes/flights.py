"""
flights.py – Drop-in replacement for the paid 3rd-party /flights endpoint.

POST /flights  – accepts the exact same JSON body and returns a response
that matches the 3rd-party structure field-for-field.

New parameters vs original:
  departure_window  – "HH-HH" departure time filter, e.g. "6-20" (6am–8pm)
  arrival_window    – "HH-HH" arrival time filter, e.g. "8-22"
  exclude_airlines  – IATA codes to exclude from results, e.g. ["DL","B6"]
  min_layover       – minimum layover in minutes (post-filter, fli has no native field)
  max_layover       – maximum layover in minutes (native fli LayoverRestrictions)

Add to app/main.py:
    from app.api.routes.flights import router as flights_router
    app.include_router(flights_router)
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from fli.core import build_flight_segments, build_time_restrictions, parse_airlines, resolve_airport
from fli.core.parsers import ParseError
from fli.models import FlightSearchFilters, PassengerInfo
from fli.models.airline import Airline
from fli.models.airport import Airport
from fli.models.google_flights.base import LayoverRestrictions, MaxStops, SeatType, SortBy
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
# Request schema  (exact mirror of the 3rd-party payload + new filter fields)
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
    exclude_airlines: list[str] = Field(
        default_factory=list,
        description="IATA codes to exclude from results, e.g. ['DL', 'B6']",
    )
    departure_window: str | None = Field(
        default=None,
        description="Departure time window in 'HH-HH' format, e.g. '6-20' (6am–8pm)",
    )
    arrival_window: str | None = Field(
        default=None,
        description="Arrival time window in 'HH-HH' format, e.g. '8-22'",
    )
    min_layover: int | None = Field(
        default=None,
        ge=0,
        description="Minimum layover duration in minutes (for multi-stop flights)",
    )
    max_layover: int | None = Field(
        default=None,
        ge=1,
        description="Maximum layover duration in minutes (for multi-stop flights)",
    )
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
    duration: str                 # "2h 5m"
    airline: str                  # full name from Airline.value
    flight_number: str
    travel_class: str             # "Economy"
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
    return airport.value


def _airline_name(airline: Airline) -> str:
    return airline.value


def _carrier_type(iata: str) -> str:
    return "FSC" if iata.upper() in FSC_CARRIERS else "LCC"


def _dominant_iata(legs: list[Any]) -> str:
    codes = [_iata(leg.airline) for leg in legs]
    return max(set(codes), key=codes.count) if codes else "ZZ"


def _option_logo(legs: list[Any]) -> str:
    """Single-carrier → gstatic logo. Mixed → multi.png."""
    codes = {_iata(leg.airline) for leg in legs}
    if len(codes) == 1:
        return GSTATIC_LOGO.format(code=next(iter(codes)))
    return GSTATIC_MULTI


def _build_leg(leg: Any) -> FlightLegOut:
    airline_iata = _iata(leg.airline)
    raw_fn = leg.flight_number or ""
    fn_clean = raw_fn.replace(airline_iata, "").strip()
    flight_number = f"{airline_iata} {fn_clean}" if fn_clean else airline_iata

    return FlightLegOut(
        departure_airport=_airport_name(leg.departure_airport),
        departure_airport_code=_iata(leg.departure_airport),
        arrival_airport=_airport_name(leg.arrival_airport),
        arrival_airport_code=_iata(leg.arrival_airport),
        departure_time=leg.departure_datetime.strftime("%Y-%m-%d %H:%M"),
        arrival_time=leg.arrival_datetime.strftime("%Y-%m-%d %H:%M"),
        duration=_fmt(leg.duration),
        airline=_airline_name(leg.airline),
        flight_number=flight_number,
        travel_class="Economy",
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
                name=_airport_name(via),
                code=_iata(via),
                duration=_fmt(gap_min),
            ))
    return layovers


def _layover_minutes(legs: list[Any]) -> list[int]:
    """Return gap durations in minutes between consecutive legs."""
    gaps = []
    for i in range(len(legs) - 1):
        gap_min = int(
            (legs[i + 1].departure_datetime - legs[i].arrival_datetime).total_seconds() / 60
        )
        gaps.append(gap_min)
    return gaps


def _build_option(
    flight: Any,
    is_round_trip: bool,
    currency: str = "USD",
    passengers: int = 1,
    return_date: str | None = None,
) -> FlightOptionOut:
    # fli returns a tuple (outbound, return) for round-trip results
    if isinstance(flight, tuple):
        outbound, _ = flight
        price = outbound.price
        legs = outbound.legs
        duration = outbound.duration
    else:
        price = flight.price
        legs = flight.legs
        duration = flight.duration

    dominant = _dominant_iata(legs)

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


def _outbound(f: Any) -> Any:
    """Return the outbound leg object for both one-way and round-trip fli results."""
    return f[0] if isinstance(f, tuple) else f


# ─────────────────────────────────────────────────────────────────────────────
# Route
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/api/flights", response_model=FlightsResponse)
def search_flights_compat(payload: FlightsRequest) -> FlightsResponse:
    """
    Drop-in replacement for the paid 3rd-party /flights endpoint.

    New optional fields:
      departure_window  – "HH-HH" e.g. "6-20" filters departure time via fli TimeRestrictions
      arrival_window    – "HH-HH" e.g. "8-22" filters arrival time via fli TimeRestrictions
      exclude_airlines  – IATA codes to strip from results post-search (e.g. ["DL","B6"])
      min_layover       – minimum layover minutes, applied as post-search filter
      max_layover       – maximum layover minutes, passed to fli LayoverRestrictions
    """
    is_round_trip = payload.type == 1
    return_date = payload.return_date if is_round_trip else None

    if is_round_trip and not return_date:
        logger.error("round-trip requested without return_date")
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Resolve airports ──────────────────────────────────────────────────────
    try:
        origin_airport = resolve_airport(payload.departure_id.upper())
        dest_airport = resolve_airport(payload.arrival_id.upper())
    except (ParseError, Exception) as exc:
        logger.error("airport resolution failed: %s", exc)
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Airlines filter (include) ─────────────────────────────────────────────
    try:
        airlines = parse_airlines(payload.include_airlines) if payload.include_airlines else None
    except Exception:
        airlines = None

    # ── Exclude airlines set (for post-search filter) ─────────────────────────
    exclude_iatas: set[str] = {c.strip().upper() for c in payload.exclude_airlines if c.strip()}

    # ── max_duration: hours → minutes ────────────────────────────────────────
    max_dur_min: int | None = (
        int(payload.max_flight_hours * 60) if payload.max_flight_hours else None
    )

    # ── Time restrictions (departure_window + arrival_window) ─────────────────
    time_restrictions = None
    if payload.departure_window or payload.arrival_window:
        try:
            time_restrictions = build_time_restrictions(
                departure_window=payload.departure_window,
                arrival_window=payload.arrival_window,
            )
            logger.info(
                "Time restrictions: departure=%s arrival=%s",
                payload.departure_window, payload.arrival_window,
            )
        except Exception as exc:
            logger.warning("Invalid time window, ignoring: %s", exc)

    # ── Layover restrictions (max_layover → native fli field) ─────────────────
    layover_restrictions = None
    if payload.max_layover is not None:
        layover_restrictions = LayoverRestrictions(max_duration=payload.max_layover)
        logger.info("Layover restriction: max=%d min", payload.max_layover)

    # ── Build flight segments (with time restrictions baked in) ───────────────
    try:
        segments, resolved_trip_type = build_flight_segments(
            origin=origin_airport,
            destination=dest_airport,
            departure_date=payload.outbound_date,
            return_date=return_date,
            time_restrictions=time_restrictions,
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
        layover_restrictions=layover_restrictions,
        sort_by=SortBy.CHEAPEST,
    )

    # ── Execute search ────────────────────────────────────────────────────────
    try:
        raw = SearchFlights().search(filters, top_n=25) or []
    except Exception as exc:
        logger.error("fli search failed: %s", exc, exc_info=True)
        return FlightsResponse(sessionId=payload.sessionId, flights=[])

    # ── Filter zero-price results ─────────────────────────────────────────────
    valid = [f for f in raw if _outbound(f).price > 0]

    # ── Exclude airlines (post-search filter) ─────────────────────────────────
    # fli has no native exclude_airlines field, so we strip them here.
    if exclude_iatas:
        before = len(valid)
        valid = [
            f for f in valid
            if not any(
                _iata(leg.airline).upper() in exclude_iatas
                for leg in _outbound(f).legs
            )
        ]
        logger.info(
            "exclude_airlines %s: %d → %d results", exclude_iatas, before, len(valid)
        )

    # ── min_layover filter (post-search) ──────────────────────────────────────
    # LayoverRestrictions only supports max_duration; enforce min ourselves.
    if payload.min_layover is not None and payload.min_layover > 0:
        before = len(valid)
        def _passes_min_layover(f: Any) -> bool:
            legs = _outbound(f).legs
            if len(legs) <= 1:
                return True  # non-stop: no layover constraint applies
            gaps = _layover_minutes(legs)
            return all(g >= payload.min_layover for g in gaps)

        valid = [f for f in valid if _passes_min_layover(f)]
        logger.info(
            "min_layover %d min: %d → %d results", payload.min_layover, before, len(valid)
        )

    # ── Deduplicate round-trip outbound legs ──────────────────────────────────
    def _fingerprint(f: Any) -> str:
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
        "%d raw → %d valid → %d after filters → %d unique results for %s→%s on %s",
        len(raw), len([f for f in raw if _outbound(f).price > 0]),
        len(valid), len(deduped),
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