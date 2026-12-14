"""
alert_service.py – sends price-drop email alerts.

Alerts go to the entry owner's account email (looked up from `users`, with
the entry's stored `notify_email` – set to the account email on create – as
the fallback for legacy entries).

In development (Resend not configured, see app/services/email.py) it just logs
the alert to console so you can test the full pipeline without a real email
provider.
"""

import logging
from datetime import datetime, timedelta

from types import SimpleNamespace

from fli.core import format_price
from pymongo.database import Database

from app.db.mongo import ALERTS_SENT, USERS, insert_with_id
from app.services.email import EmailSendError, send_email

logger = logging.getLogger(__name__)

# Minimum hours between repeat alerts for the same watchlist row
MIN_HOURS_BETWEEN_ALERTS = 24


def _recipient(db: Database, entry: SimpleNamespace) -> str:
    """The owner's account email; legacy entries without an owner use notify_email."""
    user_id = getattr(entry, "user_id", None)
    if user_id:
        user = db[USERS].find_one({"_id": user_id}, {"email": 1})
        if user:
            return user["email"]
    return entry.notify_email


def _money(amount: float, entry: SimpleNamespace) -> str:
    """Format a price in the entry's currency, e.g. ₹6,061.00 or $66.50."""
    return format_price(amount, getattr(entry, "currency", "INR"))


def _already_alerted_recently(db: Database, watchlist_id: int) -> bool:
    """Return True if an alert was sent in the last MIN_HOURS_BETWEEN_ALERTS hours."""
    cutoff = datetime.utcnow() - timedelta(hours=MIN_HOURS_BETWEEN_ALERTS)
    recent = db[ALERTS_SENT].find_one({"watchlist_id": watchlist_id, "sent_at": {"$gte": cutoff}})
    return recent is not None


def _record_alert(db: Database, watchlist_id: int, price: float, best_date: str | None) -> None:
    """Persist a deduplication record."""
    insert_with_id(db, ALERTS_SENT, {
        "watchlist_id": watchlist_id,
        "sent_at": datetime.utcnow(),
        "triggered_price": price,
        "best_date": best_date,
    })


def _build_email_html(entry: SimpleNamespace, price: float, best_date: str | None) -> str:
    deep_link = (
        f"https://www.google.com/travel/flights?"
        f"q=Flights+from+{entry.origin}+to+{entry.destination}"
        f"+on+{best_date or entry.date_range_start}"
    )
    return f"""
<html><body style="font-family:sans-serif;max-width:600px;margin:auto;padding:24px">
  <h2 style="color:#1a1a2e">✈️ Price Drop Alert: {entry.origin} → {entry.destination}</h2>
  <p>Good news! A fare below your threshold was found.</p>
  <table style="border-collapse:collapse;width:100%">
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Route</b></td>
        <td style="padding:8px;border:1px solid #ddd">{entry.origin} → {entry.destination}</td></tr>
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Best date</b></td>
        <td style="padding:8px;border:1px solid #ddd">{best_date or "—"}</td></tr>
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Price found</b></td>
        <td style="padding:8px;border:1px solid #ddd;color:#16a34a"><b>{_money(price, entry)}</b></td></tr>
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Your threshold</b></td>
        <td style="padding:8px;border:1px solid #ddd">{_money(entry.max_price, entry)}</td></tr>
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Cabin</b></td>
        <td style="padding:8px;border:1px solid #ddd">{entry.cabin_class}</td></tr>
  </table>
  <br>
  <a href="{deep_link}"
     style="background:#2563eb;color:white;padding:12px 24px;border-radius:6px;
            text-decoration:none;font-weight:bold;display:inline-block;margin-top:8px">
    🔥 Steal This Deal
  </a>
  <p style="color:#666;font-size:12px;margin-top:24px">
    You're receiving this because you set up a watchlist alert.<br>
    Search window: {entry.date_range_start} – {entry.date_range_end}
  </p>
</body></html>
"""


def maybe_send_alert(
    db: Database,
    entry: SimpleNamespace,
    price: float,
    best_date: str | None,
) -> bool:
    """
    Send a price-drop alert email if:
      1. price < entry.max_price
      2. No alert was sent in the last 24 hours

    Returns True if an alert was sent.
    """
    if price >= entry.max_price:
        return False

    if _already_alerted_recently(db, entry.id):
        logger.info("Skipping alert for watchlist %d – sent too recently", entry.id)
        return False

    to = _recipient(db, entry)
    subject = f"✈️ Deal Alert: {entry.origin}→{entry.destination} now {_money(price, entry)}"
    html_body = _build_email_html(entry, price, best_date)

    try:
        sent = send_email(to, subject, html_body)
    except EmailSendError as exc:
        logger.error("Failed to send alert email for watchlist %d: %s", entry.id, exc)
        return False

    if sent:
        logger.info("Alert sent to %s for watchlist %d (price %s)", to, entry.id, _money(price, entry))
    else:
        # ── Dev fallback: just log ────────────────────────────────────────────
        logger.info(
            "📧 [DEV] Would send alert to %s | Subject: %s | Price: %s | Date: %s",
            to,
            subject,
            _money(price, entry),
            best_date,
        )
    _record_alert(db, entry.id, price, best_date)
    return True