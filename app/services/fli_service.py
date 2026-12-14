"""
fli_service.py – wrapper around the `fli` library.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote, urlencode

from fli.core import (
    build_date_search_segments,
    build_flight_segments,
    build_time_restrictions,
    parse_cabin_class,
    parse_max_stops,
    resolve_airport,
)
from fli.models import DateSearchFilters, FlightSearchFilters, PassengerInfo, TripType
from fli.models.google_flights.base import LayoverRestrictions
from fli.search import SearchDates, SearchFlights

logger = logging.getLogger(__name__)


class FlightSearchError(Exception):
    """fli/Google search failed (rate limit, network, bad response).

    Distinct from "no flights found", which the search functions report by
    returning None / an empty list.
    """


# ── Currency helpers ──────────────────────────────────────────────────────────

CURRENCY_TO_GL = {
    "INR": "in", "USD": "us", "EUR": "de", "GBP": "gb",
    "AED": "ae", "SGD": "sg", "AUD": "au", "CAD": "ca",
    "JPY": "jp", "THB": "th", "MYR": "my", "HKD": "hk",
}

CABIN_TO_CODE = {
    "ECONOMY": "1", "PREMIUM_ECONOMY": "2", "BUSINESS": "3", "FIRST": "4",
}


# ── Booking URL builder ───────────────────────────────────────────────────────


def build_google_flights_url(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    passengers: int = 1,
    currency: str = "INR",
    trip_type: str = "ONE_WAY",
    return_date: str | None = None,
) -> str:
    """
    Build a Google Flights deep-link using the ?q= format (confirmed working).
    sort=2 = cheapest in Google Flights query string.
    """
    cabin_code = CABIN_TO_CODE.get(cabin_class.upper(), "1")
    gl = CURRENCY_TO_GL.get(currency.upper(), "us")
    is_round = trip_type.upper() in ("ROUND_TRIP", "ROUNDTRIP", "ROUND")

    query = f"Flights from {origin} to {destination} on {departure_date}"

    params = {
        "q": query,
        "curr": currency.upper(),
        "gl": gl,
        "hl": "en",
        "trip": "r" if is_round else "o",
        "cabin": cabin_code,
        "adults": passengers,
        "sort": "2",
    }

    return f"https://www.google.com/travel/flights?{urlencode(params)}"


# ── Value objects ─────────────────────────────────────────────────────────────


@dataclass
class BestFlight:
    airline: str
    flight_number: str
    departure: str
    arrival: str
    stops: int
    duration_minutes: int


@dataclass
class DatePriceResult:
    date: str
    price: float
    currency: str
    raw: list
    booking_url: str = ""
    best_flight: BestFlight | None = None


@dataclass
class FlightSummary:
    price: float
    currency: str
    departure: str
    arrival: str
    airline: str
    flight_number: str
    stops: int
    duration_minutes: int
    booking_url: str = ""


# ── Date-range sweep ──────────────────────────────────────────────────────────


def search_cheapest_dates(
    origin: str,
    destination: str,
    date_range_start: str,
    date_range_end: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
    trip_type: str = "ONE_WAY",
    departure_window: str | None = None,
    max_layover: int | None = None,
) -> DatePriceResult | None:
    """
    1. SearchDates sweep → cheapest date + price
    2. SearchFlights on that date → flight details
    3. Build pre-filled Google Flights booking URL

    Args:
        departure_window: Departure time filter in 'HH-HH' format, e.g. '6-20'.
        max_layover: Maximum layover in minutes (applied via fli LayoverRestrictions).
    """
    try:
        origin_airport = resolve_airport(origin)
        dest_airport = resolve_airport(destination)
        cabin = parse_cabin_class(cabin_class)
        stops = parse_max_stops(max_stops)
        is_round = trip_type.upper() in ("ROUND_TRIP", "ROUNDTRIP", "ROUND")
        fli_trip_type = TripType.ROUND_TRIP if is_round else TripType.ONE_WAY

        # ── Time restrictions ─────────────────────────────────────────────────
        time_restrictions = None
        if departure_window:
            try:
                time_restrictions = build_time_restrictions(departure_window=departure_window)
                logger.info("Date search time restriction: departure_window=%s", departure_window)
            except Exception as exc:
                logger.warning("Invalid departure_window '%s', ignoring: %s", departure_window, exc)

        # ── Layover restrictions ──────────────────────────────────────────────
        layover_restrictions = None
        if max_layover is not None:
            layover_restrictions = LayoverRestrictions(max_duration=max_layover)

        segments, resolved_trip_type = build_date_search_segments(
            origin=origin_airport,
            destination=dest_airport,
            start_date=date_range_start,
            is_round_trip=is_round,
            time_restrictions=time_restrictions,
        )

        filters = DateSearchFilters(
            passenger_info=PassengerInfo(adults=passengers),
            flight_segments=segments,
            from_date=date_range_start,
            to_date=date_range_end,
            trip_type=resolved_trip_type,
            seat_type=cabin,
            stops=stops,
            layover_restrictions=layover_restrictions,
        )

        date_results = SearchDates().search(filters, currency=currency)

        if not date_results:
            logger.info("No results for %s->%s (%s - %s)", origin, destination, date_range_start, date_range_end)
            return None

        # Drop entries with no usable price (None = Google gave no fare, 0 = unparseable)
        valid_dates = [r for r in date_results if r.price and r.price > 0]
        if not valid_dates:
            logger.warning("No date results with a price for %s->%s – returning None", origin, destination)
            return None

        sorted_dates = sorted(valid_dates, key=lambda r: r.price)

        logger.info(
            "fli SearchDates returned %d date(s) for %s->%s (after price filter):",
            len(sorted_dates), origin, destination,
        )
        for dp in sorted_dates[:10]:
            logger.info("  %s  →  %.0f %s", dp.date[0].strftime("%Y-%m-%d"), dp.price, currency)

        best = sorted_dates[0]
        best_date = best.date[0].strftime("%Y-%m-%d")
        return_date = best.date[1].strftime("%Y-%m-%d") if is_round and len(best.date) > 1 else None

        raw = [
            {
                "date": r.date[0].strftime("%Y-%m-%d"),
                "price": r.price,
                "currency": currency,
            }
            for r in sorted_dates
        ]

        booking_url = build_google_flights_url(
            origin=origin,
            destination=destination,
            departure_date=best_date,
            cabin_class=cabin_class,
            passengers=passengers,
            currency=currency,
            trip_type=trip_type,
            return_date=return_date,
        )

        best_flight = _get_best_flight_on_date(
            origin=origin,
            destination=destination,
            departure_date=best_date,
            cabin_class=cabin_class,
            max_stops=max_stops,
            passengers=passengers,
            currency=currency,
            trip_type=trip_type,
            departure_window=departure_window,
            max_layover=max_layover,
        )

        return DatePriceResult(
            date=best_date,
            price=best.price,
            currency=currency,
            raw=raw,
            booking_url=booking_url,
            best_flight=best_flight,
        )

    except Exception as exc:
        logger.error("fli date search failed for %s->%s: %s", origin, destination, exc, exc_info=True)
        raise FlightSearchError(f"{type(exc).__name__}: {exc}") from exc


def _get_best_flight_on_date(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str,
    max_stops: str,
    passengers: int,
    currency: str,
    trip_type: str,
    departure_window: str | None = None,
    max_layover: int | None = None,
) -> BestFlight | None:
    try:
        flights = search_flights_on_date(
            origin=origin,
            destination=destination,
            departure_date=departure_date,
            cabin_class=cabin_class,
            max_stops=max_stops,
            passengers=passengers,
            currency=currency,
            trip_type=trip_type,
            top_n=1,
            departure_window=departure_window,
            max_layover=max_layover,
        )
        if not flights:
            return None
        f = flights[0]
        return BestFlight(
            airline=f.airline,
            flight_number=f.flight_number,
            departure=f.departure,
            arrival=f.arrival,
            stops=f.stops,
            duration_minutes=f.duration_minutes,
        )
    except Exception as exc:
        logger.warning("Could not fetch flight details for %s->%s on %s: %s", origin, destination, departure_date, exc)
        return None


# ── Single-date flight search ─────────────────────────────────────────────────


def search_flights_on_date(
    origin: str,
    destination: str,
    departure_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
    trip_type: str = "ONE_WAY",
    top_n: int = 5,
    departure_window: str | None = None,
    arrival_window: str | None = None,
    max_layover: int | None = None,
) -> list[FlightSummary]:
    """
    Search for specific flights on a given date.

    Args:
        departure_window: Departure time filter 'HH-HH', e.g. '6-20'.
        arrival_window:   Arrival time filter 'HH-HH', e.g. '8-22'.
        max_layover:      Maximum layover in minutes (fli LayoverRestrictions).
    """
    try:
        origin_airport = resolve_airport(origin)
        dest_airport = resolve_airport(destination)
        cabin = parse_cabin_class(cabin_class)
        stops = parse_max_stops(max_stops)

        # ── Time restrictions ─────────────────────────────────────────────────
        time_restrictions = None
        if departure_window or arrival_window:
            try:
                time_restrictions = build_time_restrictions(
                    departure_window=departure_window,
                    arrival_window=arrival_window,
                )
            except Exception as exc:
                logger.warning("Invalid time window, ignoring: %s", exc)

        # ── Layover restrictions ──────────────────────────────────────────────
        layover_restrictions = None
        if max_layover is not None:
            layover_restrictions = LayoverRestrictions(max_duration=max_layover)

        segments, resolved_trip_type = build_flight_segments(
            origin=origin_airport,
            destination=dest_airport,
            departure_date=departure_date,
            return_date=None,
            time_restrictions=time_restrictions,
        )

        filters = FlightSearchFilters(
            trip_type=resolved_trip_type,
            passenger_info=PassengerInfo(adults=passengers),
            flight_segments=segments,
            stops=stops,
            seat_type=cabin,
            layover_restrictions=layover_restrictions,
        )

        results = SearchFlights().search(filters, top_n=top_n, currency=currency)

        if not results:
            logger.info("fli returned 0 flights for %s->%s on %s", origin, destination, departure_date)
            return []

        logger.info(
            "fli returned %d flight(s) for %s->%s on %s (before price filter):",
            len(results), origin, destination, departure_date,
        )
        for i, flight in enumerate(results):
            legs_str = " → ".join(
                f"{leg.airline.name}{leg.flight_number} "
                f"{leg.departure_datetime.strftime('%H:%M')}-{leg.arrival_datetime.strftime('%H:%M')}"
                for leg in flight.legs
            )
            logger.info(
                "  [%d] price=%s  stops=%d  duration=%dmin  legs: %s",
                i + 1, flight.price, flight.stops, flight.duration, legs_str,
            )

        # Drop flights with no usable price (None = Google gave no fare, 0 = unparseable)
        valid_results = [f for f in results if f.price and f.price > 0]
        if not valid_results:
            logger.warning("None of the %d flights had a price for %s->%s on %s – skipping",
                           len(results), origin, destination, departure_date)
            return []

        logger.info("%d flight(s) remaining after dropping unpriced ones", len(valid_results))

        summaries = []
        for flight in valid_results:
            first_leg = flight.legs[0]
            last_leg = flight.legs[-1]
            dep_date = first_leg.departure_datetime.strftime("%Y-%m-%d")
            summaries.append(
                FlightSummary(
                    price=flight.price,
                    currency=currency,
                    departure=first_leg.departure_datetime.strftime("%Y-%m-%d %H:%M"),
                    arrival=last_leg.arrival_datetime.strftime("%Y-%m-%d %H:%M"),
                    airline=first_leg.airline.name,
                    flight_number=first_leg.flight_number,
                    stops=flight.stops,
                    duration_minutes=flight.duration,
                    booking_url=build_google_flights_url(
                        origin=origin,
                        destination=destination,
                        departure_date=dep_date,
                        cabin_class=cabin_class,
                        passengers=passengers,
                        currency=currency,
                        trip_type=trip_type,
                    ),
                )
            )

        return sorted(summaries, key=lambda s: s.price)

    except Exception as exc:
        logger.error("fli flight search failed for %s->%s on %s: %s", origin, destination, departure_date, exc, exc_info=True)
        raise FlightSearchError(f"{type(exc).__name__}: {exc}") from exc

# ── Price calendar (cheapest fare per day) ────────────────────────────────────


def search_date_prices(
    origin: str,
    destination: str,
    start_date: str,
    end_date: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    passengers: int = 1,
    currency: str = "INR",
) -> list[dict]:
    """Cheapest one-way fare for each day in [start_date, end_date], sorted by date.

    One SearchDates call, no per-flight lookup, so it is much faster than
    search_cheapest_dates(). Days without a usable price are left out.
    """
    try:
        segments, resolved_trip_type = build_date_search_segments(
            origin=resolve_airport(origin),
            destination=resolve_airport(destination),
            start_date=start_date,
            is_round_trip=False,
        )
        filters = DateSearchFilters(
            passenger_info=PassengerInfo(adults=passengers),
            flight_segments=segments,
            from_date=start_date,
            to_date=end_date,
            trip_type=resolved_trip_type,
            seat_type=parse_cabin_class(cabin_class),
            stops=parse_max_stops(max_stops),
        )
        results = SearchDates().search(filters, currency=currency) or []
        days = [
            {"date": r.date[0].strftime("%Y-%m-%d"), "price": r.price, "currency": currency}
            for r in results
            if r.price and r.price > 0
        ]
        return sorted(days, key=lambda d: d["date"])
    except Exception as exc:
        logger.error("fli date-price search failed for %s->%s: %s", origin, destination, exc, exc_info=True)
        raise FlightSearchError(f"{type(exc).__name__}: {exc}") from exc
