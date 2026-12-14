"""
instant.py – cached, instant flight search.

POST /api/search/instant  – JSON; cache hit in milliseconds, miss waits for fli
GET  /api/search/stream   – Server-Sent Events: cached result first, then live
                            flights and a ±3-day price calendar as they land

See app/services/search_cache.py for the fresh / stale / miss rules.
Both need a signed-in user (they hit Google); the cache is shared by everyone.
"""

import asyncio
import json
from concurrent.futures import Future
from typing import Annotated, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from pymongo.database import Database

from app.api.deps import get_current_user
from app.db.mongo import get_db
from app.db.schemas import (
    skip_none,
    validate_airport,
    validate_cabin,
    validate_currency,
    validate_date,
    validate_stops,
)
from app.services import search_cache
from app.services.fli_service import FlightSearchError
from app.services.search_cache import SearchParams

router = APIRouter(tags=["instant search"])

KEEPALIVE_SECONDS = 15


class InstantSearchRequest(BaseModel):
    origin: str
    destination: str
    departure_date: str          # YYYY-MM-DD
    cabin_class: str = "ECONOMY"
    max_stops: str = "ANY"
    passengers: int = Field(default=1, ge=1, le=9)
    currency: str = "INR"
    top_n: int | None = Field(default=None, ge=1, le=100)   # None = every flight

    _airports = field_validator("origin", "destination")(skip_none(validate_airport))
    _date = field_validator("departure_date")(skip_none(validate_date))
    _cabin = field_validator("cabin_class")(skip_none(validate_cabin))
    _stops = field_validator("max_stops")(skip_none(validate_stops))
    _currency = field_validator("currency")(skip_none(validate_currency))

    def params(self) -> SearchParams:
        return SearchParams(
            origin=self.origin,
            destination=self.destination,
            departure_date=self.departure_date,
            cabin_class=self.cabin_class,
            max_stops=self.max_stops,
            passengers=self.passengers,
            currency=self.currency,
        )


def _await(fut: Future) -> asyncio.Future:
    # shield: a client leaving must not cancel a scrape other callers share.
    return asyncio.shield(asyncio.wrap_future(fut))


def _search_failed(exc: Exception) -> str:
    return f"Flight search failed: {exc}"


# ── JSON ──────────────────────────────────────────────────────────────────────


@router.post("/api/search/instant", dependencies=[Depends(get_current_user)])
async def instant_search(payload: InstantSearchRequest, db: Database = Depends(get_db)):
    """Cheapest flights for one date, served from cache when possible.

    `source` says where the answer came from; `stale: true` means it is older
    than SEARCH_FRESH_SECONDS and a refresh is already running.
    """
    params = payload.params()
    state, doc = await run_in_threadpool(search_cache.lookup, db, params)
    if state != "miss":
        return search_cache.to_response(doc, source="cache", stale=state == "stale", top_n=payload.top_n)
    try:
        doc = await _await(search_cache.fetch(db, params))
    except FlightSearchError as exc:
        raise HTTPException(status_code=502, detail=_search_failed(exc)) from None
    return search_cache.to_response(doc, source="live", stale=False, top_n=payload.top_n)


# ── SSE ───────────────────────────────────────────────────────────────────────


def _event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def _stream(request: Request, db: Database, req: InstantSearchRequest) -> AsyncIterator[str]:
    params = req.params()
    pending: dict[asyncio.Future, str] = {}

    state, doc = await run_in_threadpool(search_cache.lookup, db, params, "flights")
    if doc is not None:
        yield _event("cached", search_cache.to_response(doc, source="cache", stale=state == "stale", top_n=req.top_n))
    if state != "fresh":
        yield _event("status", {"state": "searching"})
        pending[_await(search_cache.fetch(db, params, "flights"))] = "flights"

    cal_state, cal_doc = await run_in_threadpool(search_cache.lookup, db, params, "calendar")
    if cal_doc is not None:
        yield _event("calendar", search_cache.to_response(cal_doc, source="cache", stale=cal_state == "stale"))
    if cal_state != "fresh":
        pending[_await(search_cache.fetch(db, params, "calendar"))] = "calendar"

    while pending:
        if await request.is_disconnected():
            return
        done, _ = await asyncio.wait(pending, timeout=KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            yield ": keepalive\n\n"
            continue
        for task in done:
            kind = pending.pop(task)
            try:
                live = task.result()
            except FlightSearchError as exc:
                yield _event("error", {"status": 502, "stage": kind, "detail": _search_failed(exc)})
                continue
            top_n = req.top_n if kind == "flights" else None
            yield _event(kind, search_cache.to_response(live, source="live", stale=False, top_n=top_n))

    yield _event("done", {})


@router.get("/api/search/stream", dependencies=[Depends(get_current_user)])
async def stream_search(
    request: Request,
    query: Annotated[InstantSearchRequest, Query()],
    db: Database = Depends(get_db),
):
    """Server-Sent Events. Events, in order of arrival:

    cached   – cached flights (if any), with `stale`
    status   – {"state": "searching"} when a live scrape was started
    calendar – cheapest fare per day for date ± 3 (cached and/or live)
    flights  – live flights
    error    – {"status": 502, "stage": "flights"|"calendar", "detail": …}
    done     – always last
    """
    return StreamingResponse(
        _stream(request, db, query),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
