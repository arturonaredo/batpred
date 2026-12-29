"""Manual EV preference, separate from the short-lived relay lease."""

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


def _storage(base):
    """Use only the configured Storage component for consent."""
    return base.components.get_component("storage")


def _persist(base, record):
    """Require acknowledged Storage writes for both grants and tombstones."""
    from ha import run_async

    storage = _storage(base)
    if not storage or run_async(storage.save("car_charging", "manual_consent", record, format="json", expiry=None)) is not True:
        raise ValueError("manual consent storage write failed")


def restore_manual_consent(base, now):
    """Restore only the original preference, never a lease or an HA switch state."""
    from ha import run_async

    setattr(base, CONSENT_ATTRIBUTE, None)
    try:
        storage = _storage(base)
        if not storage:
            return False
        record = run_async(storage.load_checked("car_charging", "manual_consent"))
        if not record or record == {"enabled": False}:
            return False
        if set(record) != {"id", "granted_at"} or not isinstance(record["id"], str) or len(record["id"]) != 24:
            raise ValueError("invalid consent record")
        granted_at = _utc_datetime(datetime.fromisoformat(record["granted_at"]))
        if granted_at > _utc_datetime(now if now is not None else datetime.now(timezone.utc)):
            raise ValueError("future consent")
        setattr(base, CONSENT_ATTRIBUTE, {"id": record["id"], "granted_at": granted_at, "expires_at": None})
        return True
    except Exception:
        base.log("Warn: unable to restore manual EV preference")
        return False


def grant_manual_consent(base, minutes, now=None):
    """Persist explicit switch grants; honour bounded durations for legacy callers."""
    if minutes is None:
        granted_at = _utc_datetime(now if now is not None else datetime.now(timezone.utc))
        token = secrets.token_urlsafe(18)
        _persist(base, {"id": token, "granted_at": granted_at.isoformat()})
        setattr(base, CONSENT_ATTRIBUTE, {"id": token, "granted_at": granted_at, "expires_at": None})
        return token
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
        checked_at = _utc_datetime(now if now is not None else datetime.now(timezone.utc))
        if "granted_at" in consent and consent.get("expires_at") is None:
            return consent.copy() if _utc_datetime(consent["granted_at"]) <= checked_at else None
        expires_at = _utc_datetime(consent.get("expires_at"))
    except ValueError:
        revoke_manual_consent(base)
        return None

    if checked_at >= expires_at:
        revoke_manual_consent(base)
        return None

    return {"id": consent["id"], "expires_at": expires_at}


def revoke_manual_consent(base, *, temporary_only=False):
    """Block execution on faults without erasing a standing preference."""
    token = getattr(base, CONSENT_ATTRIBUTE, None)
    persistent = isinstance(token, dict) and "granted_at" in token
    if persistent and temporary_only:
        return
    if hasattr(base, CONSENT_ATTRIBUTE):
        delattr(base, CONSENT_ATTRIBUTE)
    if persistent:
        _persist(base, {"enabled": False})
