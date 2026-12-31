"""Opt-in daily EV intent with sensor-derived sessions and durable metering evidence.

Standing user intent is not a daily operator confirmation or an EV execution lease.
Only the existing combined executor can consume the resulting bounded planning session.
"""

from car_charging_config import measurement_policy, minimum_off_minutes, read_car_charging_config
from car_charging_measurements import normalise_car_meter
from const import PREDICT_STEP

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from threading import RLock
from zoneinfo import ZoneInfo

_LOCK = RLock()


def recurring_enabled(settings):
    """Recognise explicit opt-in without reading entities or changing legacy behaviour."""
    return isinstance(settings, dict) and settings.get("mode") == "apply" and isinstance(settings.get("recurring_session"), dict) and settings["recurring_session"].get("enabled") is True


def next_departure(base, now):
    """Use the native ready time on the next local calendar day, including DST changes."""
    ready = datetime.strptime(base.car_charging_plan_time[0], "%H:%M:%S").time()
    zone = ZoneInfo(base.args["timezone"])
    local = now.astimezone(zone)
    date = local.date()
    departure = datetime.combine(date, ready, tzinfo=zone)
    if departure <= local:
        departure = datetime.combine(date + timedelta(days=1), ready, tzinfo=zone)
    return departure.astimezone(timezone.utc)


def _save(storage, before, after):
    """Require the real Storage acknowledgement; a memory mutation is not persistence."""
    from ha import run_async

    if before != after and run_async(storage.save("car_charging", "recurring_session", after, format="json", expiry=None)) is not True:
        raise ValueError("recurring_storage_write_failed")


def _record_valid(record, now):
    """Validate persisted evidence before it can grant or retain any session authority."""
    from car_charging_plan import _number, _parse_entity_timestamp

    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1 or type(record.get("active")) is not bool or not isinstance(record.get("policy"), str) or not isinstance(record.get("invalid"), str):
        raise ValueError("recurring_storage_corrupt")
    if record.get("session") is None:
        if "meter_cycle" in record:
            raise ValueError("recurring_storage_corrupt")
        return
    session = record["session"]
    required = {
        "identity",
        "started_at",
        "home_transition",
        "connection_checked_at",
        "initial_kwh",
        "meter_baseline",
        "soc_observed_at",
        "last_energy",
        "last_checked",
        "last_energy_progress_at",
        "departure",
        "assessment",
        "anchor_kwh",
        "anchor_energy",
        "anchor_soc_at",
        "last_vehicle_value",
    }
    if not isinstance(session, dict) or set(session) != required or not isinstance(session["identity"], str):
        raise ValueError("recurring_storage_corrupt")
    for name in ("started_at", "home_transition", "connection_checked_at", "soc_observed_at", "last_checked", "last_energy_progress_at", "anchor_soc_at"):
        if _parse_entity_timestamp(session[name], name) > now:
            raise ValueError("recurring_storage_future")
    _parse_entity_timestamp(session["departure"], "departure")
    for name in ("initial_kwh", "meter_baseline", "last_energy", "anchor_kwh", "anchor_energy", "last_vehicle_value"):
        _number(session[name], name)
    if not isinstance(session["assessment"], dict):
        raise ValueError("recurring_storage_corrupt")
    assessment = session["assessment"]
    if "now_standby" in assessment and (assessment["now_standby"] is not True or "now_draw_at" in assessment):
        raise ValueError("recurring_storage_corrupt")
    if "now_draw_at" in assessment and _parse_entity_timestamp(assessment["now_draw_at"], "now_draw_at") > _parse_entity_timestamp(session["last_checked"], "last_checked"):
        raise ValueError("recurring_storage_corrupt")
    if "meter_cycle" in record:
        cycle = record["meter_cycle"]
        if not isinstance(cycle, dict) or set(cycle) not in ({"identity", "last_reset"}, {"identity", "last_reset", "publication"}) or cycle["identity"] != session["identity"]:
            raise ValueError("recurring_storage_corrupt")
        if "publication" in cycle:
            pub = cycle["publication"]
            if not isinstance(pub, list) or len(pub) != 2 or not _parse_entity_timestamp(pub[0], "meter_changed") <= _parse_entity_timestamp(pub[1], "meter_updated") <= _parse_entity_timestamp(session["last_checked"], "last_checked"):
                raise ValueError("recurring_storage_corrupt")
        if cycle["last_reset"] is not None and _parse_entity_timestamp(cycle["last_reset"], "stored_meter_cycle") > _parse_entity_timestamp(session["started_at"], "session_start"):
            raise ValueError("recurring_storage_corrupt")


def _close_deadline(record, now, unavailable=False):
    """Preserve the previous deadline's own evidence, never later energy or an absent SOC."""
    from car_charging_plan import _parse_entity_timestamp

    session = record.get("session")
    if not session or now < _parse_entity_timestamp(session["departure"], "previous_departure"):
        return
    if (record.get("latest_deadline") or {}).get("departure") == session["departure"]:
        return
    previous = session["assessment"]
    met = True if not unavailable and previous.get("observed_target_met") is True else None
    record["latest_deadline"] = {"departure": session["departure"], "last_evidence": deepcopy(previous), "met": met, "unavailable": unavailable}


def _home_history_continuous(base, entity, since, transition, now):
    """Reconcile a cold-cache heartbeat against Recorder, never against refreshed hardware.

    The exact retained error and session are checked by the caller. History must
    cover the anchor and the current publication, with only home states between.
    Cache failed reads briefly so a missing recorder is not queried every tick.
    """
    from car_charging_plan import _parse_entity_timestamp

    key = (entity, since.isoformat(), transition.isoformat())
    cached = getattr(base, "car_charging_home_history_check", None)
    if cached and cached["key"] == key and 0 <= (now - cached["at"]).total_seconds() < 60:
        return cached["continuous"]
    continuous = False
    try:
        history = base.ha_interface.get_history_window(entity, since, now)
        if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
            return False
        stamps = []
        for item in history[0]:
            if item.get("entity_id") != entity or item.get("state") != "home":
                return False
            changed = _parse_entity_timestamp(item["last_changed"], "home_history_changed")
            updated = _parse_entity_timestamp(item["last_updated"], "home_history_updated")
            if changed > updated or updated > now or (stamps and updated < stamps[-1]):
                return False
            stamps.append(updated)
        continuous = stamps[0] <= since and stamps[-1] >= transition
        return continuous
    except Exception:
        return False
    finally:
        base.car_charging_home_history_check = {"key": key, "at": now, "continuous": continuous}


def _meter_epoch(attributes, updated):
    """Canonical reset instant at publication, or None for a meter without a cycle marker."""
    from car_charging_plan import _parse_entity_timestamp

    marker = attributes.get("last_reset")
    if marker is None:
        return None
    epoch = _parse_entity_timestamp(marker, "meter_last_reset")
    if epoch > updated:
        raise ValueError("recurring_meter_contradiction")
    return epoch.isoformat()


def _live_meter_cycle(base, meter, publication, last_energy, total, *, require_chain=False):
    """Check a running counter against its saved sample and any intervening live HA transitions."""
    from car_charging_plan import _parse_entity_timestamp

    changed = _parse_entity_timestamp(publication[0], "meter_changed")
    updated = _parse_entity_timestamp(publication[1], "meter_updated")
    if meter["last_changed"] < changed or meter["last_updated"] < updated or (total != last_energy and meter["last_changed"] <= updated):
        return None

    # The cache can expose a drop followed by a rebound between lease checks.
    # HA drops the chain on a cold snapshot. For a manual AC budget without
    # a reset marker we need both endpoints, even if the total looks unchanged.
    previous, previous_at = last_energy, updated
    anchored = False
    try:
        for row in meter.get("value_history") or ():
            stamp = _parse_entity_timestamp(row["at"], "meter_transition")
            if stamp <= updated and previous_at == updated:
                if require_chain and stamp >= changed:
                    if not changed <= _parse_entity_timestamp(row["first_updated"], "meter_anchor") <= updated:
                        return None
                    if anchored or stamp != changed or normalise_car_meter(base, {"state": row["state"], "attributes": meter["attributes"]}, "kWh")["state"] != last_energy:
                        return None
                    anchored = True
                continue
            if (require_chain and not anchored) or not previous_at < stamp <= meter["last_changed"]:
                return None
            value = normalise_car_meter(base, {"state": row["state"], "attributes": meter["attributes"]}, "kWh")["state"]
            if value < previous:
                return False
            previous, previous_at = value, stamp
    except (KeyError, TypeError, ValueError):
        return None
    if require_chain:
        # Linked attribute updates advance last_updated only. The last real
        # transition must still be the accepted anchor or a subsequent value.
        endpoint = changed if previous_at == updated else previous_at
        if not anchored or endpoint != meter["last_changed"] or previous != total:
            return None
    return total >= previous


def _legacy_meter_cycle(base, entity, session, meter, now, publication=None, *, pending=None):
    """Check all recorded totals from an accepted sample (or the legacy session start) to cache."""
    from car_charging_plan import _parse_entity_timestamp

    since = _parse_entity_timestamp(publication[1] if publication else session["started_at"], "history_start")
    anchor_total = session["last_energy"] if publication else session["meter_baseline"]
    try:
        history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
        if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
            return None
        previous = None
        cache_epoch = _meter_epoch(meter["attributes"], meter["last_updated"])
        anchored = False
        for row in history[0]:
            if row["entity_id"] != entity:
                return None
            changed = _parse_entity_timestamp(row["last_changed"], "meter_history_changed")
            updated = _parse_entity_timestamp(row["last_updated"], "meter_history_updated")
            total = normalise_car_meter(base, row, "kWh")["state"]
            if changed > updated or updated > now or (previous and (changed < previous[0] or updated < previous[1])):
                return None
            if publication and updated < since:
                # The HA request starts at whole-second precision.
                if anchored:
                    return None
                continue
            if (not anchored and updated > since) or (updated <= since and total != anchor_total):
                return None
            if publication and not anchored and (changed != _parse_entity_timestamp(publication[0], "meter_changed") or updated != since):
                return None
            anchored = True
            if _meter_epoch(row["attributes"], updated) != cache_epoch or (previous and total < previous[2]):
                return False
            previous = (changed, updated, total)
        # HA may publish a new total seconds before Recorder commits it. Only
        # signal a missing tail if the last row is the exact accepted sample.
        if pending is not None and publication and previous == (since, since, anchor_total) and since < meter["last_changed"] == meter["last_updated"] and meter["state"] > anchor_total:
            pending.append(meter["last_updated"])
        if not anchored or previous != (meter["last_changed"], meter["last_updated"], meter["state"]) or previous[1] < since:
            return None
        return True
    except Exception:
        return None


def _meter_confirms_idle_restores(base, entity, meter, since, now, restores, max_age):
    """Require the same AC total at plug-in and through the latest post-connection meter publication."""
    from car_charging_plan import _parse_entity_timestamp

    history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
    if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
        return False
    # A reset can hide delivery even when the displayed total stays exactly flat.
    # Meters without a reset marker may still supply a lifetime total.
    cache_epoch = _meter_epoch(meter["attributes"], meter["last_updated"])
    stamps = []
    previous = None
    for row in history[0]:
        if row.get("entity_id") != entity or normalise_car_meter(base, row, "kWh")["state"] != meter["state"]:
            return False
        changed = _parse_entity_timestamp(row["last_changed"], "meter_history_changed")
        updated = _parse_entity_timestamp(row["last_updated"], "meter_history_updated")
        if _meter_epoch(row["attributes"], updated) != cache_epoch:
            return False
        if changed > updated or updated > now or (previous and (changed < stamps[-1] or updated < previous)) or (not stamps and updated > since):
            return False
        stamps.append(changed)
        previous = updated
    if stamps[-1] != meter["last_changed"] or previous != meter["last_updated"] or previous <= since or (now - previous).total_seconds() > max_age:
        return False
    # Timestamps of sibling entities restored from one device update can differ
    # by milliseconds. The energy comparison itself is exact.
    return all(any(stamp > since and abs((stamp - restore).total_seconds()) <= 1 for stamp in stamps) for restore in restores)


def _relay_activation_since(base, entity, relay, since, now, meter_entity, meter, max_meter_age):
    """Return observed activation, corroborated idle evidence, or unknown; never certify physical continuity."""
    from car_charging_plan import _parse_entity_timestamp

    try:
        # HA history has no continuity token; request all rows and reject visible gaps.
        # Silent Recorder loss that preserves these markers remains undetectable.
        history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
        if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
            return None
        previous_changed = None
        previous_updated = None
        previous_state = None
        anchor_state = None
        activated = False
        latest_state = None
        latest_changed = None
        latest_updated = None
        restores = []
        for item in history[0]:
            if not isinstance(item, dict) or item.get("entity_id") != entity or item.get("state") not in ("on", "off"):
                return None
            changed = _parse_entity_timestamp(item["last_changed"], "relay_history_changed")
            updated = _parse_entity_timestamp(item["last_updated"], "relay_history_updated")
            if changed > updated or updated > now or (previous_updated is None and updated > since) or (previous_changed and changed < previous_changed) or (previous_updated and updated < previous_updated):
                return None
            if previous_state is not None and item["state"] == previous_state and changed != previous_changed:
                if item["state"] != "off":
                    return None
                restores.append(changed)
            if changed <= since:
                anchor_state = item["state"]
            elif item["state"] == "on":
                activated = True
            previous_changed, previous_updated = changed, updated
            previous_state = item["state"]
            latest_state = item["state"]
            latest_changed, latest_updated = changed, updated
        if anchor_state is None or latest_state != relay["state"] or latest_changed != relay["last_changed"] or latest_updated != relay["last_updated"]:
            return None
        if activated or anchor_state == "on":
            return True
        # A missing ON/OFF cycle need not change Recorder's visible relay timestamps.
        # Cache evidence can veto, but it cannot replace the independent interval counter.
        cached_anchor = None
        for row in relay.get("value_history") or []:
            stamp = _parse_entity_timestamp(row["at"], "relay_transition")
            if stamp <= since:
                cached_anchor = row["state"]
            elif row["state"] != "off":
                return None
        if cached_anchor not in (None, "off") or not _meter_confirms_idle_restores(base, meter_entity, meter, since, now, restores, max_meter_age):
            return None
        return False
    except Exception:
        return None


def _connection_history_status(base, entity, since, transition, current_state, current_updated, allowed, now, *, allow_inactive_reconnect=False, unplugged_state=None, connection_measured_at=None):
    """Prove connection continuity or a post-stall reconnect from ordered Recorder evidence."""
    from car_charging_plan import _parse_entity_timestamp
    from car_charging_observation import valid_connection_state

    try:
        # Stall recovery also compares the most recent attribute publication.
        if unplugged_state is not None:
            history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
        else:
            history = base.ha_interface.get_history_window(entity, since, now)
        if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], list) or not history[0]:
            return "invalid"
        previous_changed = None
        previous_updated = None
        anchor_state = None
        disconnected = False
        telemetry_gap = False
        latest = None
        for item in history[0]:
            if not isinstance(item, dict) or item.get("entity_id") != entity or not isinstance(item.get("state"), str):
                return "invalid"
            changed = _parse_entity_timestamp(item["last_changed"], "connection_history_changed")
            updated = _parse_entity_timestamp(item["last_updated"], "connection_history_updated")
            if changed > updated or updated > now or (previous_changed and changed < previous_changed) or (previous_updated and updated < previous_updated):
                return "invalid"
            state = item["state"]
            if changed <= since:
                anchor_state = state
            elif not valid_connection_state(state):
                if not allow_inactive_reconnect or state.lower() not in ("unknown", "unavailable"):
                    return "invalid"
                telemetry_gap = True
            elif state not in allowed:
                if unplugged_state is None or (state == unplugged_state and changed > since):
                    if connection_measured_at is not None and changed >= connection_measured_at:
                        return "invalid"
                    disconnected = True
            previous_changed, previous_updated = changed, updated
            latest = (state, changed, updated)
        if anchor_state is None or not valid_connection_state(anchor_state):
            return "invalid"
        if latest[:2] != (current_state, transition) or latest[2] < current_updated:
            return "invalid"
        # Missing data never proves either continuity or a physical unplug.
        # Recovery requires a separate observed disconnect *after* the old anchor.
        if telemetry_gap:
            return "reconnected_after_gap" if disconnected else "invalid"
        if unplugged_state is not None:
            if anchor_state not in allowed and not disconnected:
                return "invalid"
            return "disconnected" if disconnected else "continuous"
        return "disconnected" if disconnected or anchor_state not in allowed else "continuous"
    except Exception:
        return "invalid"


def _acknowledged_recurring_stop(base, settings, record, home, connection, now):
    """Recognise an operator-reconciled interruption of one existing physical session.

    This is not standing permission to ignore charging errors. A new publication,
    session, departure, genuine home transition or contrary cached history
    loses the exception. Reconciliation never supplies a new SOC or meter value.
    """
    from car_charging_plan import _parse_entity_timestamp
    from car_charging_observation import valid_connection_state, vehicle_policy

    ack = settings.get("connection_error_acknowledgement")
    session = record.get("session")
    if not isinstance(ack, dict) or set(ack) != {"state", "observed_at", "acknowledged_at", "departure", "session_identity"} or not session:
        return False
    observed = _parse_entity_timestamp(ack["observed_at"], "stop_observed_at")
    accepted = _parse_entity_timestamp(ack["acknowledged_at"], "stop_acknowledged_at")
    departure = _parse_entity_timestamp(ack["departure"], "stop_departure")
    if not valid_connection_state(ack["state"]) or ack["session_identity"] != session["identity"] or connection["state"] != ack["state"] or connection["last_updated"] != observed:
        return False
    if not _parse_entity_timestamp(session["started_at"], "session_start") <= observed <= accepted <= now < departure:
        return False
    if departure != next_departure(base, now) or departure != _parse_entity_timestamp(session["departure"], "session_departure"):
        return False
    if home is not None:
        transition = home.get("value_last_changed", home["last_changed"])
        home_anchor = max(accepted, _parse_entity_timestamp(session["home_transition"], "home_transition"))
        if transition > home_anchor:
            if any(item["state"] != "home" and _parse_entity_timestamp(item["at"], "home_history") > home_anchor for item in home.get("value_history") or []):
                return False
            if not _home_history_continuous(base, settings["home_entity"], home_anchor, transition, now):
                return False
    checked = _parse_entity_timestamp(session["connection_checked_at"], "connection_checked_at")
    allowed, _, _ = vehicle_policy(settings, base.args)
    for item in connection.get("value_history") or []:
        stamp = _parse_entity_timestamp(item["at"], "connection_history")
        if stamp > checked and item["state"] not in (allowed or []) and not (item["state"] == ack["state"] and stamp == observed):
            return False
    return True


def _silent_breaker_idle(base, settings, config, relay, meter, power, since, now, max_age):
    """Corroborate change-only breaker channels with the independently renewed Predbat OFF lease."""
    from car_charging_plan import _parse_entity_timestamp, _read_entity_state

    # Recorder clips an unchanged initial state to the requested whole second.
    # Accept only that single row, never an update, restore or unexplained gap.
    start = since.replace(microsecond=0)
    if power["state"] != 0 or relay["state"] != "off" or now - since > timedelta(hours=24):
        return False
    try:
        for entity, cached, unit in ((settings["relay_entity"], relay, None), (config["energy_entity"], meter, "kWh"), (config["power_entity"], power, "kW")):
            if not cached["last_changed"] <= cached["last_updated"] < start:
                return False
            if any(_parse_entity_timestamp(item["at"], "transition") >= start for item in cached.get("value_history") or []):
                return False
            history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
            if len(history) != 1 or len(history[0]) != 1:
                return False
            row = history[0][0]
            if row["entity_id"] != entity or any(_parse_entity_timestamp(row[key], key) != start for key in ("last_changed", "last_updated")):
                return False
            if (normalise_car_meter(base, row, unit) if unit else row)["state"] != cached["state"]:
                return False
            if unit == "kWh" and _meter_epoch(row["attributes"], start) != _meter_epoch(cached["attributes"], cached["last_updated"]):
                return False

        lease = "binary_sensor." + base.prefix + "_car_charging_slot"
        history = base.ha_interface.get_history_window(lease, since, now, significant_changes_only=False)
        if len(history) != 1 or len(history[0]) < 2:
            return False
        # A newer live grant can arrive before Recorder persists it. The first
        # clipped row alone cannot establish the real OFF transition time.
        live = _read_entity_state(base, lease)
        if not live or live["state"] != "off" or live["last_changed"] > start:
            return False
        if config.get("manual_metered") and 0 <= (now - live["last_updated"]).total_seconds() <= 10:
            # Publishing an OFF plan immediately before planning can outrun
            # Recorder's commit. Re-read the same closed interval, never
            # substitute a cached state for a missing recorded renewal.
            import time

            for _ in range(6):
                if _parse_entity_timestamp(history[0][-1]["last_updated"], "lease_updated") >= live["last_updated"]:
                    break
                time.sleep(1)
                history = base.ha_interface.get_history_window(lease, since, now, significant_changes_only=False)
                if not history or len(history) != 1 or len(history[0]) < 2:
                    return False
                latest = _read_entity_state(base, lease)
                if not latest or any(latest[key] != live[key] for key in ("state", "last_changed", "last_updated")):
                    return False
        previous = None
        for row in history[0]:
            changed = _parse_entity_timestamp(row["last_changed"], "lease_changed")
            updated = _parse_entity_timestamp(row["last_updated"], "lease_updated")
            if row["entity_id"] != lease or row["state"] != "off" or changed > start or updated > now:
                return False
            if previous is None:
                if updated != start:
                    return False
            elif changed != live["last_changed"] or not 0 < (updated - previous).total_seconds() <= max_age:
                return False
            previous = updated
        return previous == live["last_updated"] and previous > since and (now - previous).total_seconds() <= max_age
    except Exception:
        return False


def _restored_off_lease(base, since, now, restored, recovered, max_age):
    """Require renewed OFF authority on both sides of exactly one Recorder restart."""
    from car_charging_plan import _parse_entity_timestamp, _read_entity_state

    entity = "binary_sensor." + base.prefix + "_car_charging_slot"
    live = _read_entity_state(base, entity)
    if not live or live["state"] != "off" or not restored <= live["last_changed"] <= recovered:
        return False
    history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
    if len(history) != 1 or len(history[0]) < 4:
        return False
    start = since.replace(microsecond=0)
    previous = before = None
    reset = False
    for row in history[0]:
        changed = _parse_entity_timestamp(row["last_changed"], "lease_changed")
        updated = _parse_entity_timestamp(row["last_updated"], "lease_updated")
        if row["entity_id"] != entity or row["state"] != "off" or changed > updated or updated > now:
            return False
        if previous is None:
            if updated != start:
                return False
        elif not 0 < (updated - previous).total_seconds() <= max_age:
            return False
        elif updated < restored:
            if changed > start or (before is not None and before != changed):
                return False
            before = changed
        elif changed != live["last_changed"] or (not reset and changed != updated):
            return False
        else:
            reset = True
        previous = updated
    return before is not None and reset and recovered < previous == live["last_updated"] and (now - previous).total_seconds() <= max_age


def _restored_breaker_idle(base, settings, config, relay, meter, power, since, now, max_age):
    """Recognise only a synchronised idle restart, never a generic stale meter or a stalled session."""
    from car_charging_plan import _parse_entity_timestamp, _read_entity_state

    restored = relay["last_updated"]
    recovered = power["last_updated"]
    if relay["state"] != "off" or power["state"] != 0 or not since < restored < recovered <= now or now - since > timedelta(hours=24):
        return False
    if (now - meter["last_updated"]).total_seconds() <= max_age or (recovered - restored).total_seconds() > min(180, max_age):
        return False
    try:
        for entity, cached, unit in ((settings["relay_entity"], relay, None), (config["energy_entity"], meter, "kWh"), (config["power_entity"], power, "kW")):
            # Keep raw power so the intermediate unknown cannot be converted to zero.
            raw = _read_entity_state(base, entity)
            if any(raw[key] != cached[key] for key in ("last_changed", "last_updated")):
                return False
            rows = _now_history(base, entity, raw, since, now)
            if len(rows) != (3 if unit == "kW" else 2) or abs((rows[1][0] - restored).total_seconds()) > 1:
                return False
            for index, (changed, updated, row) in enumerate(rows):
                if changed != updated:
                    return False
                if unit == "kW" and index == 1:
                    if row["state"] != "unknown":
                        return False
                elif (normalise_car_meter(base, row, unit) if unit else row)["state"] != cached["state"]:
                    return False
                if unit == "kWh" and _meter_epoch(row["attributes"], updated) != _meter_epoch(cached["attributes"], cached["last_updated"]):
                    return False
            for item in raw.get("value_history") or []:
                stamp = _parse_entity_timestamp(item["at"], "transition")
                if stamp >= since and not any(stamp == changed and item["state"] == row["state"] for changed, _, row in rows):
                    return False
        return _restored_off_lease(base, since, now, restored, recovered, min(600, max_age))
    except Exception:
        return False


def _recovery_breaker_witness(base, settings, since, now, max_age, *, silent, waiting=None):
    """Reject live contradictions and require a recorded voltage change for a silent breaker."""
    from car_charging_plan import _parse_entity_timestamp, _read_entity_state

    witness = settings.get("breaker_witness")
    if not isinstance(witness, dict) or set(witness) != {"voltage_entity", "current_entity", "fault_entity"}:
        return False
    start = since.replace(microsecond=0)
    try:
        if len(set(witness.values())) != 3:
            return False
        for key, unit in (("current_entity", "A"), ("fault_entity", None), ("voltage_entity", "V")):
            entity = witness[key]
            if not entity.startswith("sensor." if unit else "binary_sensor."):
                return False
            live = _read_entity_state(base, entity)
            if not live or not live["last_changed"] <= live["last_updated"] <= now:
                return False
            if unit and (live["attributes"]["unit_of_measurement"] != unit or isinstance(live["state"], bool)):
                return False
            current_value = float(live["state"]) if unit else live["state"]
            if unit == "V":
                if not 100 <= current_value <= 260:
                    return False
            elif current_value != (0 if unit else "off"):
                return False
            if not silent:
                continue
            history = base.ha_interface.get_history_window(entity, since, now, significant_changes_only=False)
            if len(history) != 1 or not history[0]:
                return False
            previous = last_change = updated = None
            for row in history[0]:
                stamp = _parse_entity_timestamp(row["last_updated"], "witness_updated")
                if row["entity_id"] != entity or stamp > now or (stamp != start if updated is None else stamp <= updated):
                    return False
                updated = stamp
                value = row["state"]
                if unit:
                    if row["attributes"]["unit_of_measurement"] != unit or isinstance(value, bool):
                        return False
                    value = float(value)
                if unit == "V":
                    if not 100 <= value <= 260:
                        return False
                    if previous is not None and value != previous:
                        last_change = _parse_entity_timestamp(row["last_changed"], "voltage_changed")
                        if last_change != stamp:
                            return False
                elif value != (0 if unit else "off"):
                    return False
                previous = value
            if previous != current_value or updated != max(start, live["last_updated"]):
                return False
            if unit == "V":
                if last_change is not None and not since < last_change == live["last_changed"]:
                    return False
                if not last_change or (now - last_change).total_seconds() > min(60, max_age):
                    if waiting is not None and (last_change or live["last_changed"] <= start):
                        waiting.append("recurring_voltage_pending")
                    return False
            if unit != "V" and live["last_changed"] >= start:
                return False
        return True
    except Exception:
        return False


def _now_history(base, entity, cached, since, now, unit=None):
    """Require a clipped Recorder anchor, ordered publications and the actual live endpoint."""
    from car_charging_plan import _parse_entity_timestamp

    start = since.replace(microsecond=0)
    history = base.ha_interface.get_history_window(entity, start, now, significant_changes_only=False)
    if not isinstance(history, list) or len(history) != 1 or not history[0]:
        raise ValueError("recurring_meter_stopped")
    samples = []
    for row in history[0]:
        changed = _parse_entity_timestamp(row["last_changed"], "history_changed")
        updated = _parse_entity_timestamp(row["last_updated"], "history_updated")
        if row["entity_id"] != entity or changed > updated or updated > now or (samples and (changed < samples[-1][0] or updated <= samples[-1][1])):
            raise ValueError("recurring_meter_stopped")
        if not samples and (changed != start or updated != start):
            raise ValueError("recurring_meter_stopped")
        samples.append((changed, updated, normalise_car_meter(base, row, unit) if unit else row))
    changed, updated, last = samples[-1]
    if updated != max(start, cached["last_updated"]) or changed != max(start, cached["last_changed"]) or last["state"] != cached["state"]:
        raise ValueError("recurring_meter_stopped")
    return samples


def _now_idle_recovery(base, settings, measurements, stopped_at, relay, meter, power, now):
    """Identify an old timeout caused solely by standby, not a failed delivery measurement."""
    config = settings["recurring_session"]
    stall = timedelta(seconds=measurements["meter_stall_seconds"])
    try:
        if not stopped_at <= relay["last_changed"] <= stopped_at + timedelta(minutes=5) or power["state"] != 0:
            return False
        switches = _now_history(base, settings["relay_entity"], relay, stopped_at - 2 * stall, now)
        if [row["state"] for _, _, row in switches] != ["off", "on", "off"]:
            return False
        on = switches[1][0]
        if stopped_at - on <= stall or meter["last_updated"] >= on.replace(microsecond=0):
            return False
        # A rebound, a reset or even an unexplained extra publication cannot
        # establish an unchanged counter throughout that specific ON interval.
        totals = _now_history(base, config["energy_entity"], meter, on, now, "kWh")
        if len(totals) != 1 or _meter_epoch(totals[0][2]["attributes"], on) != _meter_epoch(meter["attributes"], meter["last_updated"]):
            return False
        readings = _now_history(base, config["power_entity"], power, on, now, "kW")
        return readings[0][2]["state"] == 0 and all(0 <= row["state"] <= measurements["idle_power_kw"] for _, _, row in readings) and any(on < changed <= stopped_at for changed, _, _ in readings) and readings[-1][0] >= relay["last_changed"]
    except Exception:
        return False


def _now_arrival_evidence(base, settings, connection, soc, plug_clock, soc_clock, plugged, measured, now, max_age):
    """Verify the original post-plug sample, not the age of an HA restore of that sample."""
    from car_charging_observation import vehicle_state_valid

    if not plugged <= measured <= now or now - plugged > timedelta(hours=24):
        return False
    try:
        for field, live, source in (
            ("connection_entity", connection, plugged),
            ("connection_observed_at_entity", plug_clock, plugged),
            ("soc_entity", soc, measured),
            ("soc_observed_at_entity", soc_clock, measured),
        ):
            samples = _now_history(base, settings[field], live, plugged, now)
            if len(samples) < 2 or not source <= samples[1][1] <= source + max_age:
                return False
            if field == "connection_entity" and samples[0][2]["state"] != settings["recurring_session"]["unplugged_state"]:
                return False
            # A brief integration reload may republish the same four fields.
            # It must not supply the original plug, SoC or either source time.
            gap = None
            for _, updated, row in samples[1:]:
                if row["state"] in ("unknown", "unavailable") and updated > samples[1][1] and gap is None:
                    gap = updated
                    continue
                if row["state"] != live["state"] or (gap and updated - gap > timedelta(seconds=5)):
                    return False
                if field in ("connection_entity", "soc_entity") and not vehicle_state_valid(settings, row, base.args):
                    return False
                gap = None
        return True
    except Exception:
        return False


def _now_standby(session, power, idle_kw, on_at, progress_at):
    """Distinguish a waiting vehicle from unmetered demand without inventing meter progress."""
    from car_charging_plan import _parse_entity_timestamp

    previous = session["assessment"]
    checked = _parse_entity_timestamp(session["last_checked"], "last_checked")
    since = max(on_at, progress_at)
    if "now_draw_at" in previous:
        draw_at = _parse_entity_timestamp(previous["now_draw_at"], "now_draw_at")
        # A power dip or a later wattage change does not restart this watch.
        if draw_at >= since:
            return draw_at, {"now_draw_at": draw_at.isoformat()}
    if not on_at <= power["last_changed"] <= power["last_updated"]:
        return since, {}
    if power["state"] <= idle_kw:
        return since, {"now_standby": True}
    if on_at < progress_at and power["last_changed"] <= progress_at:
        # A newly credited batch can cover the last high power sample. The
        # timeout still runs from progress, but the next sample may be idle.
        return since, {}
    # Charge may begin between checks. Count from the last observation of
    # standby, not from the latest change in power or a lease renewal.
    if previous.get("now_standby") and since <= checked <= power["last_changed"]:
        since = checked
    return since, {"now_draw_at": since.isoformat()}


def _resolve(base, settings, now):
    """Resolve cached observations, reconciling cold home continuity against Recorder if needed."""
    from ha import run_async
    from car_charging_plan import _ev_charging_priority, _number, _parse_entity_timestamp, _parse_soc_raw, _read_entity_state
    from car_charging_observation import valid_connection_state, vehicle_policy, vehicle_state_valid, log_connection_warning

    config = settings["recurring_session"]
    measurements = measurement_policy(base)
    power_factor = 1 + measurements["meter_power_tolerance_percent"] / 100
    use_preconnection_soc_estimate = base.args.get("car_charging_use_preconnection_soc_estimate", False)
    if type(use_preconnection_soc_estimate) is not bool:
        raise ValueError("recurring_preconnection_soc_estimate_invalid")
    required_config = {"enabled", "policy_authorised_at", "energy_entity", "power_entity"}
    if not isinstance(config, dict) or set(config) not in (required_config, required_config | {"unplugged_state"}):
        raise ValueError("recurring_config_invalid")
    if "unplugged_state" in config and not valid_connection_state(config["unplugged_state"]):
        raise ValueError("recurring_unplugged_state_invalid")
    authorised = _parse_entity_timestamp(config["policy_authorised_at"], "policy_authorised_at")
    if authorised > now or settings.get("mode") != "apply" or settings.get("control_model") != "deye_solarman" or not settings.get("grid_charge_support"):
        raise ValueError("recurring_policy_invalid")
    if settings.get("execution_authorised") is not True or settings.get("household_fallback") is not True:
        raise ValueError("recurring_not_authorised")
    if any(not isinstance(config[name], str) or not config[name].startswith("sensor.") for name in ("energy_entity", "power_entity")):
        raise ValueError("recurring_meter_mapping_invalid")
    components = getattr(base, "components", None)
    storage = components.get_component("storage") if components else None
    if storage is None:
        raise ValueError("recurring_storage_required")
    before = run_async(storage.load_checked("car_charging", "recurring_session"))
    if before is not None:
        _record_valid(before, now)
    else:
        legacy = run_async(storage.load_checked("car_charging", "confirmed_session_guard"))
        if legacy is not None and (not isinstance(legacy, dict) or legacy.get("invalid") is not False):
            raise ValueError("recurring_legacy_session_requires_reconciliation")
    policy_inputs = {"config": config, "home": settings.get("home_entity"), "connection": settings.get("connection_entity"), "soc": settings.get("soc_entity")}
    policy = hashlib.sha256(json.dumps(policy_inputs, sort_keys=True).encode()).hexdigest()
    policy_migration = False
    if before is not None and before["policy"] != policy:
        legacy_config = deepcopy(config)
        unplugged_state_added = "unplugged_state" in legacy_config
        legacy_config.pop("unplugged_state", None)
        legacy_policy_inputs = {**policy_inputs, "config": legacy_config}
        legacy_policy = hashlib.sha256(json.dumps(legacy_policy_inputs, sort_keys=True).encode()).hexdigest()
        if not unplugged_state_added or before["policy"] != legacy_policy or before.get("invalid") != "recurring_meter_stopped" or before.get("session") is None:
            raise ValueError("recurring_policy_changed_requires_reconciliation")
        policy_migration = True
    record = deepcopy(before) if before is not None else {"version": 1, "policy": policy, "active": False, "invalid": "", "session": None, "latest_deadline": None}

    def read(entity):
        """Validate actual cached timestamps, never substitute the planning clock."""
        value = _read_entity_state(base, entity)
        if value is None or value["last_changed"] > now or value["last_updated"] > now:
            raise ValueError("recurring_entity_unavailable_or_future")
        return value

    def unavailable(reason, end_session=True):
        """Retain invalidation and close availability without reading any vehicle energy."""
        if end_session:
            record["active"] = False
        _close_deadline(record, now, unavailable=True)
        _save(storage, before, record)
        return {"status": "blocked", "reason": reason, "latest_deadline": record["latest_deadline"]}

    # Availability always precedes SOC and the EV meter, including resumed sessions.
    # A configured tracker remains a strict gate. Omitting the optional mapping
    # selects connection-only availability; it never manufactures a home reading.
    home = None
    if settings.get("home_entity") is not None:
        try:
            home = read(settings["home_entity"])
        except ValueError:
            return unavailable("ev_not_home")
        if home["state"] != "home":
            return unavailable("ev_not_home")
    try:
        connection = read(settings.get("connection_entity"))
    except ValueError:
        return unavailable("connection_not_confirmed", end_session=False)
    allowed, _, _ = vehicle_policy(settings, base.args)
    unplugged_state = config.get("unplugged_state")
    if unplugged_state is not None and allowed is not None and unplugged_state in allowed:
        raise ValueError("recurring_unplugged_state_invalid")
    # Missing telemetry withdraws execution permission, but is not evidence of a
    # physical unplug. Retain the original meter anchor for delayed energy batches.
    if not vehicle_state_valid(settings, connection, base.args):
        return unavailable("connection_not_confirmed", end_session=False)
    if not isinstance(allowed, (list, tuple)) or not allowed:
        return unavailable("connection_not_confirmed")
    acknowledged = _acknowledged_recurring_stop(base, settings, record, home, connection, now) if connection["state"] not in allowed else False
    if connection["state"] not in allowed and not acknowledged:
        return unavailable("connection_not_confirmed")
    log_connection_warning(base, settings, connection)
    try:
        permission = read(settings.get("permission_entity"))
    except ValueError:
        return unavailable("permission_not_granted", end_session=False)
    if permission["state"] != "on":
        return unavailable("permission_not_granted", end_session=False)
    priority = _ev_charging_priority(base)
    recovering_meter_stop = record["invalid"] == "recurring_meter_stopped" and record["session"] is not None
    now_recovery = recovering_meter_stop and priority == "now" and not acknowledged
    standby_stop = False
    plugged = None
    meter_stopped_at = None
    if recovering_meter_stop:
        if unplugged_state is None:
            return unavailable("recurring_unplugged_state_required", end_session=False)
        try:
            meter_stopped_at = _parse_entity_timestamp(record["meter_stopped_at"], "meter_stopped_at")
            last_progress = _parse_entity_timestamp(record["session"]["last_energy_progress_at"], "last_energy_progress_at")
        except Exception:
            return unavailable("recurring_meter_stop_time_unproven", end_session=False)
        possible_stall = last_progress + timedelta(seconds=measurements["meter_stall_seconds"])
        if meter_stopped_at <= possible_stall or meter_stopped_at > now:
            return unavailable("recurring_meter_stop_time_unproven", end_session=False)
    if record["invalid"] and not recovering_meter_stop:
        return unavailable(record["invalid"], end_session=False)
    if getattr(base, "car_charging_manual_soc", None) and base.car_charging_manual_soc[0]:
        return unavailable("recurring_manual_soc_override", end_session=False)
    capacity = _number(base.car_charging_battery_size[0], "capacity", 0.001)
    rate = _number(base.car_charging_rate[0], "rate", 0.001)
    efficiency = _number(base.car_charging_loss, "efficiency", 0.001, 1)
    target = _number(base.car_charging_limit[0], "target", 0, capacity)
    departure = next_departure(base, now)
    relay = read(settings.get("relay_entity"))
    if relay["state"] not in ("off", "on"):
        return unavailable("recurring_relay_unavailable", end_session=False)
    soc = read(settings.get("soc_entity"))
    raw_meter = read(config["energy_entity"])
    meter = normalise_car_meter(base, raw_meter, "kWh")
    power = normalise_car_meter(base, read(config["power_entity"]), "kW")
    if not vehicle_state_valid(settings, soc, base.args):
        return unavailable("recurring_observation_invalid", end_session=False)
    measured = _parse_soc_raw(soc["state"], settings.get("soc_entity_unit", "kWh"), capacity)
    if measured is None or not 0 <= measured <= capacity or isinstance(meter["state"], bool) or isinstance(power["state"], bool):
        return unavailable("recurring_observation_invalid", end_session=False)
    total = _number(float(meter["state"]), "meter")
    power_kw = _number(float(power["state"]), "power", 0, rate * power_factor)
    session = record["session"]
    # The legacy persisted anchor uses the observed plug transition when GPS is
    # not configured. Charging-state changes are handled independently below.
    anchor = home if home is not None else connection
    transition = anchor.get("value_last_changed", anchor["last_changed"])
    new_home = home is not None and not acknowledged and session is not None and transition > _parse_entity_timestamp(session["home_transition"], "home_transition")
    new_connection = False
    reconnected_after_gap = False
    reconnect_at = None

    def archive_meter_stop():
        """Retain the stopped session and the physical meter publication that retires it."""
        record["previous_stopped_session"] = {
            "invalid": record["invalid"],
            "meter_stopped_at": record.get("meter_stopped_at"),
            "archived_at": now.isoformat(),
            "meter_value": total,
            "meter_observed_at": meter["last_updated"].isoformat(),
            "session": deepcopy(session),
        }
        record.pop("meter_stopped_at", None)

    try:
        meter_epoch = _meter_epoch(meter["attributes"], meter["last_updated"])
    except ValueError:
        if session is None:
            return unavailable("recurring_arrival_soc_pending", end_session=False)
        if recovering_meter_stop:
            archive_meter_stop()
        record["invalid"] = "recurring_meter_contradiction"
        return unavailable(record["invalid"], end_session=False)
    if session is not None:
        if total < session["last_energy"] or ("meter_cycle" in record and record["meter_cycle"]["last_reset"] != meter_epoch):
            if recovering_meter_stop:
                archive_meter_stop()
            record["invalid"] = "recurring_meter_contradiction"
            return unavailable(record["invalid"], end_session=False)
        checked = _parse_entity_timestamp(session["connection_checked_at"], "connection_checked_at")
        history_since = checked
        if recovering_meter_stop:
            last_checked = _parse_entity_timestamp(session["last_checked"], "last_checked")
            # Recorder must show a physical unplug after the previous valid
            # assessment and persisted stall latch, not a stale old cycle.
            history_since = max(checked, last_checked, meter_stopped_at)
        if connection["last_updated"] < checked:
            return unavailable("recurring_connection_clock_reversed")
        if not acknowledged and connection["value_last_changed"] > history_since:
            history = connection.get("value_history")
            # Eligible charging-state changes and unavailable telemetry are not
            # physical unplug evidence. A fresh eligible connection is still
            # required above; no permission exists during the telemetry gap.
            # A real ineligible state, or an unobserved cache gap, remains distinct.
            if history is None or history == [] or history == ():
                cache_gap = True
            elif not isinstance(history, (list, tuple)):
                return unavailable("connection_not_confirmed", end_session=False)
            else:
                try:
                    cache_gap = _parse_entity_timestamp(history[0]["at"], "connection_history") > history_since
                except Exception:
                    return unavailable("connection_not_confirmed", end_session=False)
            if cache_gap or recovering_meter_stop:
                cache_disconnected = False
                cache_telemetry_gap = False
                if history:
                    try:
                        previous = None
                        for item in history:
                            if not isinstance(item, dict):
                                return unavailable("connection_not_confirmed", end_session=False)
                            if item.get("state") in ("unavailable", "unknown") and (now_recovery or not recovering_meter_stop):
                                cache_telemetry_gap = True
                            elif not valid_connection_state(item.get("state")):
                                return unavailable("connection_not_confirmed", end_session=False)
                            stamp = _parse_entity_timestamp(item["at"], "connection_history")
                            if stamp > now or (previous and stamp < previous):
                                return unavailable("connection_not_confirmed", end_session=False)
                            if recovering_meter_stop:
                                if item["state"] == unplugged_state and stamp > history_since:
                                    cache_disconnected = True
                            elif item["state"] not in allowed and item["state"] not in ("unknown", "unavailable"):
                                cache_disconnected = True
                            previous = stamp
                        if (history[-1]["state"], previous) != (connection["state"], connection["value_last_changed"]):
                            return unavailable("connection_not_confirmed", end_session=False)
                    except Exception:
                        return unavailable("connection_not_confirmed", end_session=False)
                if now_recovery and settings.get("connection_observed_at_entity"):
                    try:
                        plug_clock = read(settings["connection_observed_at_entity"])
                        plugged = _parse_entity_timestamp(plug_clock["state"], "connection_observed_at")
                    except ValueError:
                        return unavailable("recurring_meter_stopped", end_session=False)
                    if not meter_stopped_at < plugged <= plug_clock["last_updated"]:
                        return unavailable("recurring_meter_stopped", end_session=False)
                evidence = _connection_history_status(
                    base,
                    settings["connection_entity"],
                    history_since,
                    connection["value_last_changed"],
                    connection["state"],
                    connection["last_updated"],
                    allowed,
                    now,
                    allow_inactive_reconnect=(not record["active"] or recovering_meter_stop) and total == session["last_energy"] and relay["state"] == "off" and power_kw <= measurements["idle_power_kw"],
                    unplugged_state=unplugged_state if recovering_meter_stop else None,
                    connection_measured_at=plugged,
                )
                if cache_telemetry_gap and not now_recovery and evidence != "reconnected_after_gap":
                    return unavailable("connection_not_confirmed", end_session=False)
                if evidence == "continuous" and not cache_disconnected:
                    new_connection = False
                elif evidence in ("disconnected", "reconnected_after_gap"):
                    new_connection = True
                    reconnected_after_gap = evidence == "reconnected_after_gap"
                else:
                    return unavailable("connection_not_confirmed", end_session=False)
            else:
                try:
                    new_connection = any(
                        _parse_entity_timestamp(item["at"], "connection_history") > history_since and (item["state"] == unplugged_state if recovering_meter_stop else item["state"] not in allowed and item["state"] not in ("unknown", "unavailable"))
                        for item in history
                    )
                except Exception:
                    return unavailable("connection_not_confirmed", end_session=False)
        if recovering_meter_stop:
            reconnect_at = connection.get("value_last_changed", connection["last_changed"])
            recovery_max_age = min(measurements["meter_stall_seconds"], 600)
            if not new_connection or total != session["last_energy"] or relay["state"] != "off" or power_kw > measurements["idle_power_kw"]:
                return unavailable("recurring_meter_stopped", end_session=False)
            fresh = all(item["last_updated"] >= reconnect_at and now - item["last_updated"] <= timedelta(seconds=recovery_max_age) for item in (relay, meter, power))
            silent = all(item["last_updated"] < reconnect_at for item in (relay, meter, power))
            if not (fresh or silent):
                return unavailable("recurring_meter_stopped", end_session=False)
            if "breaker_witness" in settings and not _recovery_breaker_witness(base, settings, reconnect_at, now, recovery_max_age, silent=silent):
                return unavailable("recurring_meter_stopped", end_session=False)
            if silent:
                standby_stop = now_recovery and not record.get("pending_meter_batch") and _now_idle_recovery(base, settings, measurements, meter_stopped_at, relay, meter, power, now)
                if not standby_stop and "breaker_witness" not in settings:
                    return unavailable("recurring_meter_stopped", end_session=False)
    new_session = (not record["active"] and not acknowledged) or session is None or new_home or new_connection
    if meter["last_changed"] > meter["last_updated"]:
        return unavailable("recurring_meter_cycle_unproven", end_session=False)
    publication = [meter[key].isoformat() for key in ("last_changed", "last_updated")]
    cycle = record.get("meter_cycle", {})
    previous_pub = cycle.get("publication")
    delay = record.get("pending_meter_batch")
    if delay:
        paused = _parse_entity_timestamp(delay["at"], "batch_pause")
        age = (now - paused).total_seconds()
        if (
            new_session
            or acknowledged
            or session["identity"] != delay["identity"]
            or connection["value_last_changed"] > paused
            or not 0 <= age <= min(900, 2 * measurements["meter_stall_seconds"])
            or (relay["state"] == "on" and relay["last_changed"].isoformat() != delay["on"])
        ):
            record.pop("pending_meter_batch")
            record.update(invalid="recurring_meter_stopped", meter_stopped_at=paused.isoformat())
            return unavailable(record["invalid"], end_session=False)
        if not (
            relay["state"] == "off"
            and paused <= relay["last_changed"] <= paused + timedelta(seconds=300)
            and power_kw <= measurements["idle_power_kw"]
            and power["last_updated"] >= relay["last_changed"]
            and all((now - item["last_updated"]).total_seconds() <= 600 for item in (relay, power, meter))
            and paused < meter["last_changed"] <= meter["last_updated"]
            and total > session["last_energy"]
            and previous_pub
        ):
            return unavailable("recurring_meter_batch_pending", end_session=False)
    if session is not None and (not new_session or recovering_meter_stop) and (delay or not cycle or (meter_epoch is None and (previous_pub != publication or total != session["last_energy"]))):
        if previous_pub and relay["state"] == "on" and not (delay or recovering_meter_stop or acknowledged):
            consistent = _live_meter_cycle(base, raw_meter, previous_pub, session["last_energy"], total)
        else:
            consistent = _legacy_meter_cycle(base, config["energy_entity"], session, meter, now, previous_pub)
        if consistent is None:
            return unavailable("recurring_meter_cycle_unproven", end_session=False)
        if not consistent:
            if recovering_meter_stop:
                archive_meter_stop()
            record["invalid"] = "recurring_meter_contradiction"
            return unavailable(record["invalid"], end_session=False)
    _close_deadline(record, now, unavailable=new_session)

    def arrival_clocks():
        """Read actual configured field times, never infer measurement time from publication."""
        values = []
        for name in ("soc_observed_at_entity", "connection_observed_at_entity"):
            stamp = read(settings.get(name))
            measured_at = _parse_entity_timestamp(stamp["state"], name)
            if measured_at > now:
                raise ValueError("recurring_arrival_soc_pending")
            values.append(measured_at)
        return values

    soc_observed_at = soc["last_updated"]
    soc_source_at = soc["last_changed"]
    if new_session:
        record.pop("forecast_ac_kw", None)
        record.pop("batch_recovered", None)
        if relay["state"] != "off" or power_kw > measurements["idle_power_kw"]:
            return unavailable("recurring_new_baseline_requires_off", end_session=False)
        arrival_soc_at = None
        arrival_connected_at = None
        if use_preconnection_soc_estimate:
            if not settings.get("soc_observed_at_entity") or not settings.get("connection_observed_at_entity"):
                return unavailable("recurring_arrival_soc_pending", end_session=False)
            try:
                arrival_soc_at, arrival_connected_at = arrival_clocks()
            except ValueError:
                return unavailable("recurring_arrival_soc_pending", end_session=False)
        if measured >= target and (now - soc["last_updated"]).total_seconds() > measurements["soc_recent_seconds"] and not (use_preconnection_soc_estimate and arrival_soc_at < arrival_connected_at):
            return unavailable("recurring_stale_full_soc", end_session=False)
        if recovering_meter_stop:
            try:
                soc_clock = read(settings.get("soc_observed_at_entity"))
                soc_observed_at = _parse_entity_timestamp(soc_clock["state"], "soc_observed_at")
            except Exception:
                return unavailable("recurring_meter_stopped", end_session=False)
            soc_max_age = timedelta(seconds=measurements["soc_recent_seconds"])
            if measured <= 0 or soc_observed_at > now:
                return unavailable("recurring_meter_stopped", end_session=False)
            if plugged is not None:
                if not plugged <= soc_observed_at <= min(soc["last_updated"], soc_clock["last_updated"]):
                    return unavailable("recurring_meter_stopped", end_session=False)
                if standby_stop:
                    if not _now_arrival_evidence(base, settings, connection, soc, plug_clock, soc_clock, plugged, soc_observed_at, now, soc_max_age):
                        return unavailable("recurring_meter_stopped", end_session=False)
                elif max(reconnect_at, plug_clock["last_updated"]) > plugged + soc_max_age:
                    return unavailable("recurring_meter_stopped", end_session=False)
                reconnect_at = plugged
                soc_source_at = soc_observed_at
            elif standby_stop:
                return unavailable("recurring_meter_stopped", end_session=False)
            if not standby_stop and any(at < reconnect_at or now - at > soc_max_age for at in (soc["last_updated"], soc_clock["last_updated"], soc_observed_at)):
                return unavailable("recurring_meter_stopped", end_session=False)
            if silent and not _silent_breaker_idle(base, settings, config, relay, meter, power, reconnect_at, now, recovery_max_age):
                return unavailable("recurring_meter_stopped", end_session=False)
        # Give independently published arrival fields their configured recent
        # observation interval to settle before granting the first EV authority.
        if use_preconnection_soc_estimate:
            if arrival_soc_at < arrival_connected_at:
                max_age = measurements["meter_stall_seconds"]
                if not recovering_meter_stop and all(item["last_updated"] < arrival_connected_at for item in (relay, meter, power)):
                    activated = False if _silent_breaker_idle(base, settings, config, relay, meter, power, arrival_connected_at, now, max_age) else None
                else:
                    activated = _relay_activation_since(base, settings.get("relay_entity"), relay, arrival_connected_at, now, config["energy_entity"], meter, max_age)
                    if activated is None and not recovering_meter_stop and _restored_breaker_idle(base, settings, config, relay, meter, power, arrival_connected_at, now, max_age):
                        activated = False
                if activated is not False:
                    blocked = unavailable("recurring_arrival_soc_pending", end_session=False)
                    if activated is None and not recovering_meter_stop:
                        # The percentage and its field clock passed validation, but delivery
                        # since plug-in did not. This input belongs only to a demand scenario.
                        blocked["demand_assumption"] = {"vehicle_kwh": measured, "measured_at": arrival_soc_at.isoformat(), "ready_by": departure.isoformat()}
                    return blocked
            soc_observed_at = arrival_soc_at
            soc_source_at = arrival_soc_at
        elif measured > 0 and (settings.get("soc_observed_at_entity") or settings.get("connection_observed_at_entity")):
            try:
                measured_at, connected_at = arrival_clocks()
            except ValueError:
                return unavailable("recurring_arrival_soc_pending", end_session=False)
            if measured_at < connected_at and (relay["last_changed"] > min(connected_at, connection["value_last_changed"]) or (now - connection["value_last_changed"]).total_seconds() <= measurements["soc_recent_seconds"]):
                return unavailable("recurring_arrival_soc_pending", end_session=False)
        if reconnected_after_gap:
            record["previous_inactive_session"] = deepcopy(session)
        if recovering_meter_stop:
            if policy_migration:
                record["policy"] = policy
            archive_meter_stop()
            record["invalid"] = ""
        stamp = now.isoformat()
        session = {
            "identity": hashlib.sha256((policy + stamp).encode()).hexdigest(),
            "started_at": stamp,
            "home_transition": transition.isoformat(),
            "connection_checked_at": connection["last_updated"].isoformat(),
            "initial_kwh": measured,
            "meter_baseline": total,
            "soc_observed_at": soc_observed_at.isoformat(),
            "last_energy": total,
            "last_checked": stamp,
            "last_energy_progress_at": stamp,
            "departure": departure.isoformat(),
            "assessment": {},
            "anchor_kwh": measured,
            "anchor_energy": total,
            "anchor_soc_at": soc_source_at.isoformat(),
            "last_vehicle_value": measured,
        }
        record.update(active=True, session=session, meter_cycle={"identity": session["identity"], "last_reset": meter_epoch, "publication": publication})
    else:
        soc_observed_at = soc["last_updated"]
        soc_source_at = soc["last_changed"]
    initial = _number(session["initial_kwh"], "initial", 0, capacity)
    started = _parse_entity_timestamp(session["started_at"], "session_start")
    if use_preconnection_soc_estimate and not new_session:
        try:
            soc_clock = read(settings.get("soc_observed_at_entity"))
            soc_source_at = _parse_entity_timestamp(soc_clock["state"], "soc_observed_at")
            if soc_source_at > now:
                raise ValueError("recurring_arrival_soc_pending")
            soc_observed_at = soc_source_at
        except ValueError:
            soc_source_at = _parse_entity_timestamp(session["soc_observed_at"], "stored_soc_observed_at")
            soc_observed_at = soc_source_at
    stored_soc_at = _parse_entity_timestamp(session["soc_observed_at"], "stored_soc_observed_at")
    if use_preconnection_soc_estimate and soc_source_at > stored_soc_at:
        session["soc_observed_at"] = soc_source_at.isoformat()
    # Connection and SOC arrive independently. The first lower arrival value can
    # replace a pre-connection sample only before any possible local delivery.
    # Never reinterpret an already latched fault, a higher SOC, a relay cycle or
    # even a small metered increment as a harmless delayed arrival publication.
    if (
        measured < initial
        and _parse_entity_timestamp(session["anchor_soc_at"], "anchor_soc_at") < connection["value_last_changed"] <= started < soc["last_changed"]
        and (now - soc["last_changed"]).total_seconds() <= measurements["soc_recent_seconds"]
        and relay["state"] == "off"
        and relay["last_changed"] <= connection["value_last_changed"]
        and power_kw <= measurements["idle_power_kw"]
        and total == session["meter_baseline"] == session["last_energy"] == session["anchor_energy"]
    ):
        try:
            measured_at, connected_at = arrival_clocks()
        except ValueError:
            return unavailable("recurring_arrival_soc_pending", end_session=False)
        if relay["last_changed"] > connected_at or (now - measured_at).total_seconds() > measurements["soc_recent_seconds"]:
            return unavailable("recurring_arrival_soc_pending", end_session=False)
        soc_source_at = measured_at
        soc_observed_at = measured_at
        session.update(initial_kwh=measured, anchor_kwh=measured, anchor_soc_at=soc_source_at.isoformat(), last_vehicle_value=measured, soc_observed_at=soc_observed_at.isoformat())
        base.log("Info: EV delayed arrival SOC corrected before relay activation or AC delivery: {} to {} kWh".format(initial, measured))
        initial = measured
    elapsed = (now - started).total_seconds() / 3600
    delta = total - session["meter_baseline"]
    anchor_delta = total - session["anchor_energy"]
    progress_at = _parse_entity_timestamp(session["last_energy_progress_at"], "last_energy_progress_at")
    recent_hours = (meter["last_changed"] - progress_at).total_seconds() / 3600
    progressed = total > session["last_energy"]
    invalid = ""
    increment_tolerance = measurements["meter_energy_tolerance_kwh"]
    if (
        delta < 0
        or anchor_delta < 0
        or anchor_delta > capacity / efficiency + measurements["session_energy_tolerance_kwh"]
        or delta > rate * elapsed * power_factor + increment_tolerance
        or (progressed and (recent_hours <= 0 or total - session["last_energy"] > rate * recent_hours * power_factor + increment_tolerance))
    ):
        invalid = "recurring_meter_contradiction"
    estimate = min(capacity, session["anchor_kwh"] + max(0, anchor_delta) * efficiency)
    changed = soc_source_at > started and abs(measured - initial) > 0.001
    recent = changed and (now - soc_source_at).total_seconds() <= measurements["soc_recent_seconds"]
    tolerance = max(measurements["soc_tolerance_kwh"], capacity * measurements["soc_tolerance_percent"] / 100)
    if changed and (measured < initial - tolerance or measured > estimate + tolerance or (recent and abs(measured - estimate) > tolerance)):
        invalid = "recurring_soc_contradiction"
    completed_observation = changed and measured >= target
    value = measured if recent or completed_observation else estimate
    if not invalid and delay:
        # A pending batch keeps the last accepted assessment. Exclude both
        # measured standby before demand and the idle wait after switch-off.
        draw_at = _parse_entity_timestamp(session["assessment"].get("now_draw_at", delay["on"]), "draw_at")
        hours_on = (relay["last_changed"] - max(progress_at, draw_at, _parse_entity_timestamp(delay["on"], "relay_on"))).total_seconds() / 3600
        delivered = total - session["last_energy"]
        if delivered > rate * hours_on * power_factor + increment_tolerance:
            invalid = "recurring_meter_contradiction"
        elif delivered < _number(delay["kw"], "batch_kw", rate * 0.5, rate) * hours_on * 0.7:
            return unavailable("recurring_meter_batch_pending", end_session=False)
        else:
            record.pop("pending_meter_batch")
            record["batch_recovered"] = True
    # A new vehicle value can already include the energy in the next breaker
    # batch. Keep reporting it, but never pair it with an older AC counter.
    if not invalid and recent and measured != session["anchor_kwh"] and _parse_entity_timestamp(session["anchor_soc_at"], "anchor_soc_at") < soc_source_at <= meter["last_changed"]:
        session.update(anchor_kwh=measured, anchor_energy=total, anchor_soc_at=soc_source_at.isoformat(), soc_observed_at=soc_observed_at.isoformat())
    active_sample = relay["state"] == "on" and rate * 0.5 <= power_kw <= rate and (now - power["last_updated"]).total_seconds() <= 120 and power["last_updated"] >= relay["last_changed"]
    if not invalid and progressed:
        if active_sample and relay["last_changed"] <= progress_at and 240 <= recent_hours * 3600 <= 600 and abs((total - session["last_energy"]) / recent_hours - power_kw) <= power_kw * 0.1:
            record["forecast_ac_kw"] = power_kw
        progress_at = meter["last_changed"]
        session["last_energy_progress_at"] = progress_at.isoformat()
    # At full capacity the car may still be drawing power while balancing.
    # This can continue an existing charge only, never start or restart one.
    finishing_draw = (
        target == capacity
        and priority in ("now", "cost")
        and not acknowledged
        and relay["state"] == "on"
        and power_kw > measurements["idle_power_kw"]
        and relay["last_changed"] <= power["last_changed"] <= power["last_updated"]
        and (now - power["last_updated"]).total_seconds() <= 120
    )
    watch = {}
    watching = not invalid and (value < target or finishing_draw) and relay["state"] == "on"
    since = max(relay["last_changed"], progress_at)
    if watching and priority == "now" and not acknowledged:
        since, watch = _now_standby(session, power, measurements["idle_power_kw"], relay["last_changed"], progress_at)
    if watching and not watch.get("now_standby") and (now - since).total_seconds() > measurements["meter_stall_seconds"]:
        if priority == "now" and not acknowledged and not watch and power_kw <= measurements["idle_power_kw"]:
            return unavailable("recurring_power_unconfirmed", end_session=False)
        if active_sample and not progressed and not acknowledged and not record.get("batch_recovered") and previous_pub:
            record["pending_meter_batch"] = {"identity": session["identity"], "at": now.isoformat(), "on": relay["last_changed"].isoformat(), "kw": power_kw}
            return unavailable("recurring_meter_batch_pending", end_session=False)
        invalid = "recurring_meter_stopped"
    if invalid:
        if invalid == "recurring_meter_stopped":
            record["meter_stopped_at"] = now.isoformat()
        record["invalid"] = invalid
        return unavailable(invalid, end_session=False)
    if not rate * 0.5 <= record.get("forecast_ac_kw", rate) <= rate:
        record.pop("forecast_ac_kw", None)
    forecast_kw = _number(record.get("forecast_ac_kw", rate), "forecast_ac_kw", rate * 0.5, rate)
    grace_minutes = base.args.get("car_charging_deadline_grace_minutes", 0)
    if type(grace_minutes) is not int or not 0 <= grace_minutes <= 240:
        raise ValueError("recurring_deadline_grace_invalid")
    hard_end = departure
    # Reserve the current and following step at the normal rate for paired
    # replay. This planning margin neither changes the ledger nor extends a lease.
    planning_soc = min(value, max(0, target - 2 * PREDICT_STEP * forecast_kw * efficiency / 60)) if finishing_draw else value
    if priority in ("now", "cost") and not acknowledged and planning_soc < target - 0.002:
        # A missed ready time is not a departure while the same plug session continues.
        prior_due = _parse_entity_timestamp(session["departure"], "previous_departure")
        zone = ZoneInfo(base.args["timezone"])
        configured_time = datetime.strptime(base.car_charging_plan_time[0], "%H:%M:%S").time()
        configured_due = datetime.combine(prior_due.astimezone(zone).date(), configured_time, tzinfo=zone)
        if not new_session and prior_due <= now and prior_due == configured_due.astimezone(timezone.utc):
            departure = prior_due
        # Use the model's grid, not the wall clock at each lease check. Only
        # make room for the remaining energy and earliest eligible start.
        cycle = base.now_utc.astimezone(timezone.utc)
        earliest = started
        if relay["state"] == "off":
            eligible_at = relay["last_changed"] + timedelta(minutes=minimum_off_minutes(settings))
            # A delay already satisfied at observation time does not consume
            # a whole future step just because it elapsed after the grid tick.
            if eligible_at > now:
                earliest = max(earliest, eligible_at)
        wait_steps = max(0, math.ceil((earliest - cycle).total_seconds() / (60 * PREDICT_STEP)))
        charge_steps = math.ceil((target - planning_soc) * 60 / (forecast_kw * efficiency * PREDICT_STEP) - 1e-9)
        minutes = min((wait_steps + charge_steps) * PREDICT_STEP, base.forecast_minutes)
        hard_end = max(departure, cycle + timedelta(minutes=minutes))
    elif grace_minutes and priority == "asap" and not acknowledged:
        prior_due = _parse_entity_timestamp(session["departure"], "previous_departure")
        same_ready_time = prior_due.astimezone(ZoneInfo(base.args["timezone"])).strftime("%H:%M:%S") == base.car_charging_plan_time[0]
        extending = record.get("deadline_grace_session") == session["identity"] and same_ready_time
        minimum_minutes = max(0, target - value) * 60 / (forecast_kw * efficiency) + 5
        # An active relay still needs a freshly validated plan. Do not make
        # today's target disappear at midnight or at the target-time rollover.
        continuing = relay["state"] == "on" and same_ready_time and not new_session and now < prior_due + timedelta(minutes=grace_minutes)
        if extending:
            departure = prior_due
        elif value < target - 0.002 and continuing:
            departure = prior_due
            extending = True
        elif value < target - 0.002 and minimum_minutes > (departure - now).total_seconds() / 60:
            extending = True
        if extending:
            hard_end = departure + timedelta(minutes=grace_minutes)
            if now >= hard_end and value < target - 0.002:
                return unavailable("recurring_deadline_grace_expired", end_session=False)
            record["deadline_grace_session"] = session["identity"]
    if hard_end == departure or priority != "asap":
        record.pop("deadline_grace_session", None)
    session["departure"] = departure.isoformat()
    reported_soc_at = soc_observed_at if use_preconnection_soc_estimate else soc["last_updated"]
    if not changed and (record.get("previous_stopped_session") or {}).get("archived_at") == session["started_at"]:
        # A lease renewal must not replace the recovered measurement time
        # with the later time HA restored the unchanged percentage.
        reported_soc_at = _parse_entity_timestamp(session["soc_observed_at"], "soc_observed_at")
    if recent or completed_observation:
        soc_source = "changed_vehicle_value_under_standing_policy"
    elif use_preconnection_soc_estimate and soc_source_at < started:
        soc_source = "preconnection_vehicle_soc_estimate"
    else:
        soc_source = "standing_policy_meter_estimate"
    observation = {
        "ev_soc": value,
        "planning_soc_kwh": planning_soc,
        "vehicle_finishing": planning_soc < value,
        "ev_soc_source": soc_source,
        "soc_observed_at": reported_soc_at.isoformat(),
        "soc_observation_age_minutes": (now - reported_soc_at).total_seconds() / 60,
        "ev_soc_is_estimate": not (recent or completed_observation),
        "ev_metered_ac_kwh": delta,
        "forecast_ac_kw": forecast_kw,
        "vehicle_value_kwh": measured,
        "policy_authorised_at": config["policy_authorised_at"],
        "sensor_session_started_at": session["started_at"],
        "observed_target_met": bool(completed_observation),
        "connection_error_acknowledged": acknowledged,
        "connection_error_state": connection["state"] if acknowledged else None,
        "connection_error_observed_at": connection["last_updated"].isoformat() if acknowledged else None,
    }
    session.update(
        last_energy=total,
        last_checked=now.isoformat(),
        connection_checked_at=connection["last_updated"].isoformat(),
        last_vehicle_value=measured,
        assessment={"at": now.isoformat(), "soc_kwh": value, "shortfall_kwh": max(0, target - value), "is_estimate": observation["ev_soc_is_estimate"], "observed_target_met": observation["observed_target_met"], **watch},
    )
    record["meter_cycle"] = {"identity": session["identity"], "last_reset": meter_epoch, "publication": publication}
    if acknowledged:
        record["active"] = True
        session["home_transition"] = transition.isoformat()
    _save(storage, before, record)
    return {
        "status": "ready",
        "reason": None,
        "identity": session["identity"],
        "session": {"available_from": session["started_at"], "departure": hard_end.isoformat(), "soc_kwh": value, "soc_observed_at": reported_soc_at.isoformat()},
        "ready_at": departure.isoformat(),
        "observation": observation,
        "latest_deadline": record["latest_deadline"],
    }


def resolve_recurring_session(base, settings=None, now=None):
    """Resolve standing intent without mutating user configuration or writing to actuators."""
    from car_charging_plan import _observation_clock

    settings = read_car_charging_config(base) if settings is None else settings
    if not recurring_enabled(settings):
        return {"status": "disabled", "reason": None}
    clock = _observation_clock if now is None else None
    now = clock() if clock else now
    config = settings.get("recurring_session")
    try:
        if not isinstance(now, datetime) or now.utcoffset() is None:
            if isinstance(config, dict) and config.get("manual_metered") is True:
                from car_charging_consent import revoke_manual_consent

                revoke_manual_consent(base, temporary_only=True)
            raise ValueError("recurring_clock_invalid")
        with _LOCK:
            if isinstance(config, dict) and config.get("manual_metered") is True:
                from car_charging_manual_metered import resolve_manual_metered_session

                return resolve_manual_metered_session(base, settings, now, clock=clock)
            if isinstance(config, dict) and config.get("manual_metered") is False:
                settings = {**settings, "recurring_session": {key: value for key, value in config.items() if key != "manual_metered"}}
            return _resolve(base, settings, now.astimezone(timezone.utc))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("recurring_") else "recurring_evidence_invalid"
        return {"status": "blocked", "reason": reason}
