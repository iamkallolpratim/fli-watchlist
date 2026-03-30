"""
alert_service.py – sends price-drop email alerts.

In development (no RESEND_API_KEY set) it just logs the alert to console
so you can test the full pipeline without a real email provider.
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import AlertSent, PriceHistory, Watchlist

logger = logging.getLogger(__name__)

# Minimum hours between repeat alerts for the same watchlist row
MIN_HOURS_BETWEEN_ALERTS = 24


def _already_alerted_recently(db: Session, watchlist_id: int) -> bool:
    """Return True if an alert was sent in the last MIN_HOURS_BETWEEN_ALERTS hours."""
    cutoff = datetime.utcnow() - timedelta(hours=MIN_HOURS_BETWEEN_ALERTS)
    recent = (
        db.query(AlertSent)
        .filter(
            AlertSent.watchlist_id == watchlist_id,
            AlertSent.sent_at >= cutoff,
        )
        .first()
    )
    return recent is not None


def _record_alert(db: Session, watchlist_id: int, price: float, best_date: str | None) -> None:
    """Persist a deduplication record."""
    db.add(AlertSent(watchlist_id=watchlist_id, triggered_price=price, best_date=best_date))
    db.commit()


def _build_email_html(entry: Watchlist, price: float, best_date: str | None) -> str:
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
        <td style="padding:8px;border:1px solid #ddd;color:#16a34a"><b>${price:.2f}</b></td></tr>
    <tr><td style="padding:8px;border:1px solid #ddd"><b>Your threshold</b></td>
        <td style="padding:8px;border:1px solid #ddd">${entry.max_price:.2f}</td></tr>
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
    db: Session,
    entry: Watchlist,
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

    subject = f"✈️ Deal Alert: {entry.origin}→{entry.destination} now ${price:.0f}"
    html_body = _build_email_html(entry, price, best_date)

    if not settings.resend_api_key or settings.resend_api_key == "re_your_key_here":
        # ── Dev fallback: just log ────────────────────────────────────────────
        logger.info(
            "📧 [DEV] Would send alert to %s | Subject: %s | Price: $%.2f | Date: %s",
            entry.notify_email,
            subject,
            price,
            best_date,
        )
        _record_alert(db, entry.id, price, best_date)
        return True

    # ── Production: send via Resend ───────────────────────────────────────────
    try:
        import resend

        resend.api_key = settings.resend_api_key
        resend.Emails.send(
            {
                "from": settings.alert_from_email,
                "to": [entry.notify_email],
                "subject": subject,
                "html": html_body,
            }
        )
        logger.info("Alert sent to %s for watchlist %d (price $%.2f)", entry.notify_email, entry.id, price)
        _record_alert(db, entry.id, price, best_date)
        return True

    except Exception as exc:
        logger.error("Failed to send alert email: %s", exc, exc_info=True)
        return False