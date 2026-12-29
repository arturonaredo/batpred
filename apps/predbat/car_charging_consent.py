"""Runtime-only, expiring consent for manually verified EV charging sessions."""

from datetime import datetime, timedelta, timezone
import math
import secrets

CONSENT_ATTRIBUTE = "_car_charging_manual_consent"
MIN_CONSENT_MINUTES = 5
MAX_CONSENT_MINUTES = 720


def _utc_datetime(value):
    """Return an aware datetime in UTC or raise when the supplied clock is unsafe."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("manual EV consent requires a timezone-aware clock")
    return value.astimezone(timezone.utc)


def grant_manual_consent(base, minutes, now=None):
    """Create a fresh in-memory consent token with a bounded lifetime."""
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not math.isfinite(minutes):
        raise ValueError("manual EV consent duration must be a finite number of minutes")
    if int(minutes) != minutes or not MIN_CONSENT_MINUTES <= minutes <= MAX_CONSENT_MINUTES:
        raise ValueError("manual EV consent duration must be between 5 and 720 whole minutes")

    granted_at = _utc_datetime(now if now is not None else datetime.now(timezone.utc))
    token = secrets.token_urlsafe(18)
    setattr(
        base,
        CONSENT_ATTRIBUTE,
        {
            "id": token,
            "expires_at": granted_at + timedelta(minutes=int(minutes)),
        },
    )
    return token


def current_manual_consent(base, now=None):
    """Return the active runtime token and expiry, deleting expired or malformed authority."""
    consent = getattr(base, CONSENT_ATTRIBUTE, None)
    if not isinstance(consent, dict) or not isinstance(consent.get("id"), str) or not consent["id"]:
        revoke_manual_consent(base)
        return None

    try:
        expires_at = _utc_datetime(consent.get("expires_at"))
        checked_at = _utc_datetime(now if now is not None else datetime.now(timezone.utc))
    except ValueError:
        revoke_manual_consent(base)
        return None

    if checked_at >= expires_at:
        revoke_manual_consent(base)
        return None

    return {"id": consent["id"], "expires_at": expires_at}


def revoke_manual_consent(base):
    """Remove runtime EV consent immediately."""
    if hasattr(base, CONSENT_ATTRIBUTE):
        delattr(base, CONSENT_ATTRIBUTE)
