"""
Database layer: SQLAlchemy models + engine factory.

Schema:
  watchlist      – routes the user wants monitored
  price_history  – every price snapshot the cron writes
  alerts_sent    – deduplication log so we don't re-alert the same deal
  group_trip     – group trip optimizer sessions
  trip_member    – members (travellers) within a group trip
  trip_result    – ranked flight options from the optimizer
  poll_vote      – member votes on trip options

Migration note: if you have an existing watchlist.db, the new columns
(departure_window, max_layover) on watchlist and group_trip won't be added
by create_tables() automatically. Either delete the DB and let it recreate,
or run:
  ALTER TABLE watchlist ADD COLUMN departure_window TEXT;
  ALTER TABLE watchlist ADD COLUMN max_layover INTEGER;
  ALTER TABLE group_trip ADD COLUMN departure_window TEXT;
  ALTER TABLE group_trip ADD COLUMN max_layover INTEGER;
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from app.core.config import settings

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if "sqlite" in settings.database_url else {},
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


# ── Models ────────────────────────────────────────────────────────────────────


class Watchlist(Base):
    __tablename__ = "watchlist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)

    # Route
    origin: Mapped[str] = mapped_column(String(3), nullable=False)
    destination: Mapped[str] = mapped_column(String(3), nullable=False)

    # Search window (flexible-date sweep)
    date_range_start: Mapped[str] = mapped_column(String(10), nullable=False)
    date_range_end: Mapped[str] = mapped_column(String(10), nullable=False)

    # Filters
    cabin_class: Mapped[str] = mapped_column(String(20), default="ECONOMY")
    max_stops: Mapped[str] = mapped_column(String(20), default="ANY")
    passengers: Mapped[int] = mapped_column(Integer, default=1)
    trip_type: Mapped[str] = mapped_column(String(20), default="ONE_WAY")
    currency: Mapped[str] = mapped_column(String(3), default="INR")

    # Time / layover filters (optional)
    departure_window: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # e.g. "6-20" → 6am–8pm departure filter passed to fli TimeRestrictions
    max_layover: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # maximum layover in minutes, passed to fli LayoverRestrictions

    # Alert threshold
    max_price: Mapped[float] = mapped_column(Float, nullable=False)
    notify_email: Mapped[str] = mapped_column(String(255), nullable=False)

    # Metadata
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    # Relationships
    price_history: Mapped[list["PriceHistory"]] = relationship(
        "PriceHistory", back_populates="watchlist_entry", cascade="all, delete-orphan"
    )
    alerts_sent: Mapped[list["AlertSent"]] = relationship(
        "AlertSent", back_populates="watchlist_entry", cascade="all, delete-orphan"
    )


class PriceHistory(Base):
    __tablename__ = "price_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    watchlist_id: Mapped[int] = mapped_column(Integer, ForeignKey("watchlist.id"), nullable=False)

    checked_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    cheapest_price: Mapped[float] = mapped_column(Float, nullable=False)
    best_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    raw_results: Mapped[str | None] = mapped_column(Text, nullable=True)

    watchlist_entry: Mapped["Watchlist"] = relationship("Watchlist", back_populates="price_history")


class AlertSent(Base):
    __tablename__ = "alerts_sent"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    watchlist_id: Mapped[int] = mapped_column(Integer, ForeignKey("watchlist.id"), nullable=False)

    sent_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    triggered_price: Mapped[float] = mapped_column(Float, nullable=False)
    best_date: Mapped[str | None] = mapped_column(String(10), nullable=True)

    watchlist_entry: Mapped["Watchlist"] = relationship("Watchlist", back_populates="alerts_sent")


# ── Group Trip Optimizer models ───────────────────────────────────────────────

import secrets as _secrets


class GroupTrip(Base):
    __tablename__ = "group_trip"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    share_token: Mapped[str] = mapped_column(
        String(32), unique=True, index=True,
        default=lambda: _secrets.token_urlsafe(16),
    )
    date_range_start: Mapped[str] = mapped_column(String(10))
    date_range_end: Mapped[str] = mapped_column(String(10))
    cabin_class: Mapped[str] = mapped_column(String(20), default="ECONOMY")
    max_stops: Mapped[str] = mapped_column(String(20), default="ANY")
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    trip_duration_days: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")

    # Time / layover filters (optional) — same semantics as Watchlist
    departure_window: Mapped[str | None] = mapped_column(String(10), nullable=True)
    max_layover: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    members: Mapped[list["TripMember"]] = relationship("TripMember", back_populates="trip", cascade="all, delete-orphan")
    results: Mapped[list["TripResult"]] = relationship("TripResult", back_populates="trip", cascade="all, delete-orphan")
    votes: Mapped[list["PollVote"]] = relationship("PollVote", back_populates="trip", cascade="all, delete-orphan")


class TripMember(Base):
    __tablename__ = "trip_member"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, ForeignKey("group_trip.id"))
    name: Mapped[str] = mapped_column(String(100))
    home_airport: Mapped[str] = mapped_column(String(3))
    passengers: Mapped[int] = mapped_column(Integer, default=1)

    trip: Mapped["GroupTrip"] = relationship("GroupTrip", back_populates="members")


class TripResult(Base):
    __tablename__ = "trip_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, ForeignKey("group_trip.id"))
    destination: Mapped[str] = mapped_column(String(3))
    departure_date: Mapped[str] = mapped_column(String(10))
    return_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    total_cost: Mapped[float] = mapped_column(Float)
    per_person_avg: Mapped[float] = mapped_column(Float)
    member_breakdown: Mapped[str] = mapped_column(Text)
    booking_urls: Mapped[str] = mapped_column(Text)

    trip: Mapped["GroupTrip"] = relationship("GroupTrip", back_populates="results")


class PollVote(Base):
    __tablename__ = "poll_vote"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trip_id: Mapped[int] = mapped_column(Integer, ForeignKey("group_trip.id"))
    member_name: Mapped[str] = mapped_column(String(100))
    result_id: Mapped[int] = mapped_column(Integer, ForeignKey("trip_result.id"))
    voted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    trip: Mapped["GroupTrip"] = relationship("GroupTrip", back_populates="votes")


# ── Helpers ───────────────────────────────────────────────────────────────────


def get_db():
    """FastAPI dependency: yields a DB session and closes it after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    """Create all tables (called once at startup)."""
    Base.metadata.create_all(bind=engine)