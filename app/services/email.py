"""
email.py – one place that talks to Resend.

Dev mode (log instead of send) when any of these hold:
  * RESEND_API_KEY is empty or still an example placeholder (`re_your…`)
  * ALERT_FROM_EMAIL is still a placeholder sender (`@yourdomain.com`,
    `@example.com`): Resend rejects senders on unverified domains, so sending
    would only ever fail.
"""

import logging

from app.core.config import settings

logger = logging.getLogger(__name__)

PLACEHOLDER_SENDER_DOMAINS = ("@yourdomain.com", "@example.com")


class EmailSendError(Exception):
    """Resend is configured but the send failed."""


def sender_is_placeholder() -> bool:
    sender = settings.alert_from_email.strip().lower().rstrip(">")
    return any(sender.endswith(d) for d in PLACEHOLDER_SENDER_DOMAINS)


def resend_configured() -> bool:
    """True only for a real-looking key and a real sender."""
    key = settings.resend_api_key.strip()
    return bool(key) and not key.startswith("re_your") and not sender_is_placeholder()


def send_email(to: str, subject: str, html: str, text: str | None = None) -> bool:
    """Send one email.

    Returns True when Resend accepted it, False in dev mode (nothing sent; the
    caller decides what to log). Raises EmailSendError if a real send fails.
    Never logs the subject or body when Resend is configured.
    """
    if not resend_configured():
        logger.info("📧 [DEV] Resend not configured – email to %s not sent", to)
        return False

    try:
        import resend

        resend.api_key = settings.resend_api_key
        message = {
            "from": settings.alert_from_email,
            "to": [to],
            "subject": subject,
            "html": html,
        }
        if text:
            message["text"] = text
        resend.Emails.send(message)
    except Exception as exc:
        logger.error("Resend send to %s failed: %s", to, type(exc).__name__)
        raise EmailSendError(str(exc)) from exc
    return True
