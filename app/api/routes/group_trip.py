"""
group_trip.py – Group Trip Optimizer API endpoints.

POST /api/group-trip              – create + immediately run optimizer
GET  /api/group-trip/{id}         – get results
GET  /api/group-trip/share/{token} – shared link (no auth needed)
POST /api/group-trip/{id}/vote    – cast a poll vote
GET  /api/group-trip/{id}/poll    – get vote tallies
DELETE /api/group-trip/{id}       – delete trip
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import GroupTrip, PollVote, TripMember, TripResult, get_db
from app.db.schemas import (
    GroupTripCreate, GroupTripRead, MemberBreakdownItem,
    PollVoteCreate, PollVoteRead, TripResultRead,
)
from app.services.optimizer import run_optimizer

router = APIRouter(prefix="/api/group-trip", tags=["group-trip"])
logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _build_result_read(result: TripResult, votes: list[PollVote]) -> TripResultRead:
    breakdown_raw = json.loads(result.member_breakdown)
    urls_raw = json.loads(result.booking_urls)
    vote_count = sum(1 for v in votes if v.result_id == result.id)

    return TripResultRead(
        id=result.id,
        destination=result.destination,
        departure_date=result.departure_date,
        return_date=result.return_date,
        total_cost=result.total_cost,
        per_person_avg=result.per_person_avg,
        member_breakdown=[MemberBreakdownItem(**item) for item in breakdown_raw],
        booking_urls=urls_raw,
        vote_count=vote_count,
    )


def _build_trip_read(trip: GroupTrip, base_url: str) -> GroupTripRead:
    votes = trip.votes
    results_read = [_build_result_read(r, votes) for r in trip.results]
    results_read.sort(key=lambda r: r.total_cost)

    return GroupTripRead(
        id=trip.id,
        share_token=trip.share_token,
        share_url=f"{base_url}/api/group-trip/share/{trip.share_token}",
        date_range_start=trip.date_range_start,
        date_range_end=trip.date_range_end,
        cabin_class=trip.cabin_class,
        max_stops=trip.max_stops,
        currency=trip.currency,
        trip_duration_days=trip.trip_duration_days,
        status=trip.status,
        members=[
            {"name": m.name, "home_airport": m.home_airport, "passengers": m.passengers}
            for m in trip.members
        ],
        results=results_read,
        created_at=trip.created_at,
    )


def _run_and_persist(trip_id: int):
    """Background task: run the optimizer and write results to DB."""
    db = next(get_db())
    try:
        trip = db.get(GroupTrip, trip_id)
        if not trip:
            return

        trip.status = "searching"
        db.commit()

        members_input = [
            {"name": m.name, "home_airport": m.home_airport, "passengers": m.passengers}
            for m in trip.members
        ]

        pending_dests = [r.destination for r in trip.results if r.total_cost == -1]
        if not pending_dests:
            return

        # Clear placeholder rows
        for r in trip.results:
            db.delete(r)
        db.commit()

        # Read stored filter fields from the trip row
        departure_window = getattr(trip, "departure_window", None)
        max_layover = getattr(trip, "max_layover", None)

        options = run_optimizer(
            members=members_input,
            destinations=pending_dests,
            date_range_start=trip.date_range_start,
            date_range_end=trip.date_range_end,
            cabin_class=trip.cabin_class,
            max_stops=trip.max_stops,
            currency=trip.currency,
            trip_duration_days=trip.trip_duration_days,
            departure_window=departure_window,
            max_layover=max_layover,
        )

        for opt in options:
            db.add(TripResult(
                trip_id=trip.id,
                destination=opt.destination,
                departure_date=opt.departure_date,
                return_date=opt.return_date,
                total_cost=opt.total_cost,
                per_person_avg=opt.per_person_avg,
                member_breakdown=json.dumps(opt.member_breakdown),
                booking_urls=json.dumps(opt.booking_urls),
            ))

        trip.status = "done" if options else "no_results"
        db.commit()
        logger.info("Group trip #%d complete: %d options", trip_id, len(options))

    except Exception as exc:
        logger.error("Group trip #%d failed: %s", trip_id, exc, exc_info=True)
        trip = db.get(GroupTrip, trip_id)
        if trip:
            trip.status = "error"
            db.commit()
    finally:
        db.close()


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def create_group_trip(
    payload: GroupTripCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """
    Create a group trip and immediately kick off the optimizer in the background.
    Returns the trip ID and share URL straight away — poll GET /api/group-trip/{id}
    until status == 'done'.

    Optional filter fields:
      departure_window – 'HH-HH' departure time filter applied to all member searches, e.g. '6-20'
      max_layover      – maximum layover in minutes for all member legs
    """
    trip = GroupTrip(
        date_range_start=payload.date_range_start,
        date_range_end=payload.date_range_end,
        cabin_class=payload.cabin_class,
        max_stops=payload.max_stops,
        currency=payload.currency,
        trip_duration_days=payload.trip_duration_days,
        status="pending",
        departure_window=payload.departure_window,
        max_layover=payload.max_layover,
    )
    db.add(trip)
    db.flush()

    for m in payload.members:
        db.add(TripMember(
            trip_id=trip.id,
            name=m.name,
            home_airport=m.home_airport,
            passengers=m.passengers,
        ))

    # Write placeholder rows so the background task knows which destinations to search
    for dest in payload.destinations:
        db.add(TripResult(
            trip_id=trip.id,
            destination=dest,
            departure_date="",
            total_cost=-1,
            per_person_avg=-1,
            member_breakdown="[]",
            booking_urls="{}",
        ))

    db.commit()
    db.refresh(trip)

    background_tasks.add_task(_run_and_persist, trip.id)

    filters_summary = []
    if payload.departure_window:
        filters_summary.append(f"departure_window={payload.departure_window}")
    if payload.max_layover:
        filters_summary.append(f"max_layover={payload.max_layover}min")
    filters_note = f" ({', '.join(filters_summary)})" if filters_summary else ""

    return {
        "trip_id": trip.id,
        "share_token": trip.share_token,
        "share_url": f"{settings.base_url}/api/group-trip/share/{trip.share_token}",
        "status": "pending",
        "message": (
            f"Optimizer running {len(payload.members)} members × "
            f"{len(payload.destinations)} destinations{filters_note}. "
            f"Poll GET /api/group-trip/{trip.id} for results."
        ),
    }


@router.get("/{trip_id}")
def get_group_trip(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(GroupTrip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    trip.results = [r for r in trip.results if r.total_cost != -1]
    return _build_trip_read(trip, settings.base_url)


@router.get("/share/{token}")
def get_shared_trip(token: str, db: Session = Depends(get_db)):
    """Public shareable link — no auth needed."""
    trip = db.query(GroupTrip).filter(GroupTrip.share_token == token).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    trip.results = [r for r in trip.results if r.total_cost != -1]
    return _build_trip_read(trip, settings.base_url)


@router.post("/{trip_id}/vote", status_code=status.HTTP_201_CREATED)
def cast_vote(trip_id: int, payload: PollVoteCreate, db: Session = Depends(get_db)):
    """Cast or update a member's vote for a preferred trip option."""
    trip = db.get(GroupTrip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    result = db.get(TripResult, payload.result_id)
    if not result or result.trip_id != trip_id:
        raise HTTPException(status_code=404, detail="Result not found for this trip")

    existing = (
        db.query(PollVote)
        .filter(PollVote.trip_id == trip_id, PollVote.member_name == payload.member_name)
        .first()
    )
    if existing:
        db.delete(existing)

    db.add(PollVote(trip_id=trip_id, member_name=payload.member_name, result_id=payload.result_id))
    db.commit()
    return {"message": f"{payload.member_name} voted for option #{payload.result_id}"}


@router.get("/{trip_id}/poll", response_model=list[PollVoteRead])
def get_poll(trip_id: int, db: Session = Depends(get_db)):
    """Return vote tallies grouped by result_id."""
    trip = db.get(GroupTrip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")

    tally: dict[int, list[str]] = {}
    for vote in trip.votes:
        tally.setdefault(vote.result_id, []).append(vote.member_name)

    results_by_id = {r.id: r for r in trip.results if r.total_cost != -1}
    poll = []
    for result_id, voters in sorted(tally.items(), key=lambda x: -len(x[1])):
        r = results_by_id.get(result_id)
        if r:
            poll.append(PollVoteRead(
                result_id=result_id,
                destination=r.destination,
                departure_date=r.departure_date,
                votes=len(voters),
                voters=voters,
            ))
    return poll


@router.delete("/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trip(trip_id: int, db: Session = Depends(get_db)):
    trip = db.get(GroupTrip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    db.delete(trip)
    db.commit()