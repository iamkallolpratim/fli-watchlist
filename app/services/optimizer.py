"""
optimizer.py – Group Trip Optimizer core service.

Algorithm:
  1. For every (member_airport, destination) pair run fli.SearchDates concurrently.
  2. For each destination, build a date-indexed price map per member.
  3. Find all dates where EVERY member has a price (intersection).
  4. Sum total group cost per (destination, date), rank cheapest first.
  5. Return a ranked list of TripOption objects ready to persist.

Concurrency: uses ThreadPoolExecutor because fli uses sync curl-cffi.
fli's own rate-limiter (10 req/s) throttles the threads automatically — no
extra semaphore needed.
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from urllib.parse import urlencode

from fli.core import (
    build_date_search_segments,
    build_time_restrictions,
    parse_cabin_class,
    parse_max_stops,
    resolve_airport,
)
from fli.models import DateSearchFilters, PassengerInfo, TripType
from fli.models.google_flights.base import LayoverRestrictions
from fli.search import SearchDates

logger = logging.getLogger(__name__)

CURRENCY_TO_GL = {
    "INR": "in", "USD": "us", "EUR": "de", "GBP": "gb",
    "AED": "ae", "SGD": "sg", "AUD": "au", "CAD": "ca",
    "JPY": "jp", "THB": "th", "MYR": "my", "HKD": "hk",
}
CABIN_TO_CODE = {
    "ECONOMY": "1", "PREMIUM_ECONOMY": "2", "BUSINESS": "3", "FIRST": "4",
}


# ── Value objects ─────────────────────────────────────────────────────────────


@dataclass
class LegPrice:
    """Price for one member flying from their home airport to a destination on a date."""
    member_name: str
    home_airport: str
    destination: str
    date: str           # YYYY-MM-DD
    price: float
    passengers: int


@dataclass
class TripOption:
    """A fully-costed group trip option: one destination + one date for all members."""
    destination: str
    departure_date: str
    return_date: str | None
    total_cost: float
    per_person_avg: float
    member_breakdown: list[dict]    # [{member, home_airport, price, booking_url}]
    booking_urls: dict[str, str]    # {member_name: url}


# ── URL builder ───────────────────────────────────────────────────────────────


def _booking_url(origin: str, destination: str, date: str,
                 cabin_class: str, passengers: int, currency: str,
                 trip_type: str = "ONE_WAY", return_date: str | None = None) -> str:
    cabin_code = CABIN_TO_CODE.get(cabin_class.upper(), "1")
    gl = CURRENCY_TO_GL.get(currency.upper(), "us")
    is_round = trip_type.upper() == "ROUND_TRIP"
    query = f"Flights from {origin} to {destination} on {date}"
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


# ── Single leg search ─────────────────────────────────────────────────────────


def _search_one_leg(
    member_name: str,
    home_airport: str,
    destination: str,
    date_range_start: str,
    date_range_end: str,
    cabin_class: str,
    max_stops: str,
    passengers: int,
    currency: str,
    is_round_trip: bool,
    trip_duration_days: int,
    departure_window: str | None = None,
    max_layover: int | None = None,
) -> list[LegPrice]:
    """
    Run fli.SearchDates for one (origin, destination) pair.
    Returns a list of LegPrice for every date that has a parseable price.

    Args:
        departure_window: Departure time filter 'HH-HH', e.g. '6-20'.
        max_layover:      Maximum layover in minutes (fli LayoverRestrictions).
    """
    try:
        origin_airport = resolve_airport(home_airport)
        dest_airport = resolve_airport(destination)
        cabin = parse_cabin_class(cabin_class)
        stops = parse_max_stops(max_stops)

        # ── Time restrictions ─────────────────────────────────────────────────
        time_restrictions = None
        if departure_window:
            try:
                time_restrictions = build_time_restrictions(departure_window=departure_window)
            except Exception as exc:
                logger.warning(
                    "Invalid departure_window '%s' for %s->%s, ignoring: %s",
                    departure_window, home_airport, destination, exc,
                )

        # ── Layover restrictions ──────────────────────────────────────────────
        layover_restrictions = None
        if max_layover is not None:
            layover_restrictions = LayoverRestrictions(max_duration=max_layover)

        segments, trip_type = build_date_search_segments(
            origin=origin_airport,
            destination=dest_airport,
            start_date=date_range_start,
            is_round_trip=is_round_trip,
            trip_duration=trip_duration_days if is_round_trip else None,
            time_restrictions=time_restrictions,
        )

        filters = DateSearchFilters(
            passenger_info=PassengerInfo(adults=passengers),
            flight_segments=segments,
            from_date=date_range_start,
            to_date=date_range_end,
            trip_type=trip_type,
            seat_type=cabin,
            stops=stops,
            duration=trip_duration_days if is_round_trip else None,
            layover_restrictions=layover_restrictions,
        )

        results = SearchDates().search(filters)
        if not results:
            logger.info("No results: %s -> %s", home_airport, destination)
            return []

        legs = []
        for r in results:
            if r.price <= 0:
                continue   # filter unparseable prices (same fix as watchlist)
            date_str = r.date[0].strftime("%Y-%m-%d")
            # Multiply price by passengers — fli returns per-person price
            total_price = r.price * passengers
            legs.append(LegPrice(
                member_name=member_name,
                home_airport=home_airport,
                destination=destination,
                date=date_str,
                price=total_price,
                passengers=passengers,
            ))

        logger.info("  %s -> %s: %d date(s) found", home_airport, destination, len(legs))
        return legs

    except Exception as exc:
        logger.error("Search failed %s -> %s: %s", home_airport, destination, exc, exc_info=True)
        return []


# ── Main optimizer ────────────────────────────────────────────────────────────


def run_optimizer(
    members: list[dict],           # [{name, home_airport, passengers}]
    destinations: list[str],
    date_range_start: str,
    date_range_end: str,
    cabin_class: str = "ECONOMY",
    max_stops: str = "ANY",
    currency: str = "INR",
    trip_duration_days: int = 0,   # 0 = one-way
    top_n: int = 20,               # max results to return
    departure_window: str | None = None,
    max_layover: int | None = None,
) -> list[TripOption]:
    """
    Run N×M fli.SearchDates calls in parallel and return the top_n cheapest
    group trip options ranked by total group cost.

    Args:
        departure_window: Departure time filter 'HH-HH' applied to all member legs, e.g. '6-20'.
        max_layover:      Maximum layover in minutes applied to all member legs.
    """
    is_round_trip = trip_duration_days > 0
    trip_type_str = "ROUND_TRIP" if is_round_trip else "ONE_WAY"

    total_calls = len(members) * len(destinations)
    logger.info(
        "Starting optimizer: %d members × %d destinations = %d fli calls%s%s",
        len(members), len(destinations), total_calls,
        f" | departure_window={departure_window}" if departure_window else "",
        f" | max_layover={max_layover}min" if max_layover else "",
    )

    # ── Step 1: fan out all searches in parallel ──────────────────────────────
    all_legs: list[LegPrice] = []

    with ThreadPoolExecutor(max_workers=min(total_calls, 10)) as pool:
        futures = {
            pool.submit(
                _search_one_leg,
                member["name"],
                member["home_airport"],
                dest,
                date_range_start,
                date_range_end,
                cabin_class,
                max_stops,
                member.get("passengers", 1),
                currency,
                is_round_trip,
                trip_duration_days,
                departure_window,
                max_layover,
            ): (member["name"], dest)
            for member in members
            for dest in destinations
        }

        for future in as_completed(futures):
            name, dest = futures[future]
            try:
                legs = future.result()
                all_legs.extend(legs)
                logger.info("Completed: %s -> %s (%d legs)", name, dest, len(legs))
            except Exception as exc:
                logger.error("Future failed %s -> %s: %s", name, dest, exc)

    if not all_legs:
        logger.warning("Optimizer returned no legs at all")
        return []

    # ── Step 2: build price map {destination → {date → {member_name → LegPrice}}} ──
    price_map: dict[str, dict[str, dict[str, LegPrice]]] = {}
    for leg in all_legs:
        price_map \
            .setdefault(leg.destination, {}) \
            .setdefault(leg.date, {}) \
            [leg.member_name] = leg

    member_names = {m["name"] for m in members}

    # ── Step 3: find options where ALL members have a price ───────────────────
    options: list[TripOption] = []

    for dest, date_map in price_map.items():
        for date, member_map in date_map.items():
            if not member_names.issubset(member_map.keys()):
                missing = member_names - member_map.keys()
                logger.debug("Skip %s on %s – missing: %s", dest, date, missing)
                continue

            total_cost = sum(leg.price for leg in member_map.values())
            num_people = sum(leg.passengers for leg in member_map.values())
            per_person_avg = total_cost / num_people if num_people else 0

            breakdown = []
            booking_urls = {}
            for member in members:
                leg = member_map[member["name"]]
                url = _booking_url(
                    origin=leg.home_airport,
                    destination=dest,
                    date=date,
                    cabin_class=cabin_class,
                    passengers=leg.passengers,
                    currency=currency,
                    trip_type=trip_type_str,
                )
                breakdown.append({
                    "member": leg.member_name,
                    "home_airport": leg.home_airport,
                    "price": leg.price,
                    "booking_url": url,
                })
                booking_urls[leg.member_name] = url

            # Compute approximate return date for display
            return_date = None
            if is_round_trip and trip_duration_days > 0:
                from datetime import datetime, timedelta
                dep = datetime.strptime(date, "%Y-%m-%d")
                return_date = (dep + timedelta(days=trip_duration_days)).strftime("%Y-%m-%d")

            options.append(TripOption(
                destination=dest,
                departure_date=date,
                return_date=return_date,
                total_cost=round(total_cost, 2),
                per_person_avg=round(per_person_avg, 2),
                member_breakdown=breakdown,
                booking_urls=booking_urls,
            ))

    # ── Step 4: sort by total cost, return top N ──────────────────────────────
    options.sort(key=lambda o: o.total_cost)
    logger.info("Optimizer complete: %d valid group options found", len(options))
    return options[:top_n]