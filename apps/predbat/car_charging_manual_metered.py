"""Consent-gated recurring EV sessions measured only by a dedicated AC counter."""

from copy import deepcopy
from datetime import timedelta, timezone
import hashlib
import json

from car_charging_consent import current_manual_consent, revoke_manual_consent
from car_charging_config import measurement_policy
from car_charging_measurements import normalise_car_meter

STORAGE_MODULE = "car_charging"
STORAGE_FILE = "manual_metered_session"


def _save(storage, before, after):
    """Require the Storage acknowledgement before treating a session as durable."""
    from ha import run_async

    if before != after and run_async(storage.save(STORAGE_MODULE, STORAGE_FILE, after, format="json", expiry=None)) is not True:
        raise ValueError("recurring_storage_write_failed")


def _policy(settings, target, rate, efficiency):
    """Bind the consented session to its sensors, guards, meter target and charge model."""
    payload = {
        "config": settings["recurring_session"],
        "home": settings.get("home_entity"),
        "connection": settings.get("connection_entity"),
        "connection_states": settings.get("connection_entity_states"),
        "connection_warnings": settings.get("connection_warning_states"),
        "vehicle_state_validity": settings.get("vehicle_state_validity"),
        "breaker_witness": settings.get("breaker_witness"),
        "relay": settings.get("relay_entity"),
        "permission": settings.get("permission_entity"),
        "energy_entity": settings["recurring_session"]["energy_entity"],
        "power_entity": settings["recurring_session"]["power_entity"],
        "target_ac_kwh": target,
        "rate_kw": rate,
        "efficiency": efficiency,
        "execution_authorised": settings.get("execution_authorised"),
        "household_fallback": settings.get("household_fallback"),
        "control_model": settings.get("control_model"),
        "grid_charge_support": settings.get("grid_charge_support"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _load_record(storage, now):
    """Load and validate only the AC-session ledger; no token authority is restored."""
    from ha import run_async
    from car_charging_plan import _number, _parse_entity_timestamp

    record = run_async(storage.load_checked(STORAGE_MODULE, STORAGE_FILE))
    if record is None:
        return None
    if not isinstance(record, dict) or set(record) != {"version", "policy", "active", "invalid", "session", "meter_cycle", "notice_sent"}:
        raise ValueError("recurring_storage_corrupt")
    if type(record["version"]) is not int or record["version"] != 1 or type(record["active"]) is not bool or not isinstance(record["policy"], str) or not isinstance(record["invalid"], str) or type(record["notice_sent"]) is not bool:
        raise ValueError("recurring_storage_corrupt")
    session = record["session"]
    required = {"identity", "consent_id", "started_at", "departure", "target_ac_kwh", "meter_baseline", "last_energy", "last_checked", "last_energy_progress_at"}
    if not isinstance(session, dict) or set(session) != required or not all(isinstance(session[name], str) and session[name] for name in ("identity", "consent_id")):
        raise ValueError("recurring_storage_corrupt")
    for name in ("started_at", "last_checked", "last_energy_progress_at"):
        if _parse_entity_timestamp(session[name], name) > now:
            raise ValueError("recurring_storage_future")
    if _parse_entity_timestamp(session["departure"], "departure") <= _parse_entity_timestamp(session["started_at"], "session_start"):
        raise ValueError("recurring_storage_corrupt")
    _number(session["target_ac_kwh"], "stored_target", 1, 22)
    _number(session["meter_baseline"], "stored_meter_baseline")
    _number(session["last_energy"], "stored_meter_energy")
    cycle = record["meter_cycle"]
    if not isinstance(cycle, dict) or set(cycle) != {"identity", "last_reset", "publication"} or cycle["identity"] != session["identity"]:
        raise ValueError("recurring_storage_corrupt")
    publication = cycle["publication"]
    if not isinstance(publication, list) or len(publication) != 2:
        raise ValueError("recurring_storage_corrupt")
    if not _parse_entity_timestamp(publication[0], "meter_changed") <= _parse_entity_timestamp(publication[1], "meter_updated") <= _parse_entity_timestamp(session["last_checked"], "last_checked"):
        raise ValueError("recurring_storage_corrupt")
    if cycle["last_reset"] is not None and _parse_entity_timestamp(cycle["last_reset"], "meter_reset") > _parse_entity_timestamp(session["started_at"], "session_start"):
        raise ValueError("recurring_storage_corrupt")
    return record


def _blocked(base, storage, before, record, reason, revoke=True, notice=False):
    """Withdraw authority first, then persist an auditable stopped session."""
    from ha import run_async

    if revoke:
        revoke_manual_consent(base, temporary_only=True)
    if record is not None:
        after = deepcopy(record)
        after["active"] = False
        after["invalid"] = reason
        if notice:
            should_notify = not after["notice_sent"]
            after["notice_sent"] = True
        else:
            should_notify = False
        _save(storage, before, after)
        record = after
    else:
        should_notify = False
    if should_notify:
        try:
            run_async(base.async_call_notify("EV manual metered session stopped: no AC energy delivery was observed."))
        except Exception as error:
            base.log("Warn: EV manual metered stop notification failed: {}".format(type(error).__name__))
    return {"status": "blocked", "reason": reason}


def _vehicle_stop(base, settings, consent, connection, now, max_age):
    """Only newer physical observations may retire the persistent preference."""
    from car_charging_plan import _parse_entity_timestamp, _parse_soc_raw, _read_entity_state
    from car_charging_observation import vehicle_state_valid

    def fresh(field):
        """Check field-specific measurement time rather than an HA refresh."""
        entity = settings.get(field + "_observed_at_entity")
        if not entity:
            return False
        stamp = _read_entity_state(base, entity)
        if not stamp or stamp["last_updated"] > now:
            return False
        measured = _parse_entity_timestamp(stamp["state"], field)
        return consent["granted_at"] < measured <= now and (now - measured).total_seconds() <= max_age

    if "granted_at" not in consent:
        return None
    if connection["state"] == settings["recurring_session"].get("unplugged_state") and fresh("connection"):
        return "connection_not_confirmed"
    if fresh("soc"):
        payload = _read_entity_state(base, settings.get("soc_entity"))
        if payload and payload["last_updated"] <= now and vehicle_state_valid(settings, payload, base.args):
            capacity = base.car_charging_battery_size[0]
            value = _parse_soc_raw(payload["state"], settings.get("soc_entity_unit", "%"), capacity)
            if value is not None and 0 < base.car_charging_limit[0] <= value <= capacity:
                return "recurring_target_met"
    return None


def _relay_just_closed(base, settings, relay, power_kw, now, limit):
    """Accept an unchanged idle zero from a change-only meter briefly after the relay closes."""
    from car_charging_plan import _read_entity_state

    if relay["state"] != "on" or power_kw != 0 or not 0 <= (now - relay["last_changed"]).total_seconds() <= limit:
        return False
    witness = settings.get("breaker_witness")
    if not isinstance(witness, dict) or set(witness) != {"voltage_entity", "current_entity", "fault_entity"}:
        return False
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
            if unit is None:
                if live["state"] != "off":
                    return False
                continue
            if live["attributes"]["unit_of_measurement"] != unit or isinstance(live["state"], bool):
                return False
            value = float(live["state"])
            if unit == "V":
                if not 100 <= value <= 260:
                    return False
            elif not 0 <= value < float("inf") or (value != 0 and live["last_updated"] < relay["last_changed"]):
                # Current may be published before power, but never before the closure.
                return False
        return True
    except Exception:
        return False


def _resolve(base, settings, now):
    """Use AC energy for planning and vehicle observations only to stop."""
    from car_charging_plan import _number, _parse_entity_timestamp, _read_entity_state
    from car_charging_observation import valid_connection_state, vehicle_policy, vehicle_state_valid, log_connection_warning
    from car_charging_recurring import (
        _legacy_meter_cycle,
        _live_meter_cycle,
        _meter_epoch,
        _recovery_breaker_witness,
        _silent_breaker_idle,
        next_departure,
    )

    consent = current_manual_consent(base, now)
    if consent is None:
        return {"status": "blocked", "reason": "recurring_consent_missing"}

    config = settings.get("recurring_session")
    required = {"enabled", "policy_authorised_at", "energy_entity", "power_entity", "manual_metered"}
    if isinstance(config, dict) and "unplugged_state" in config:
        allowed_config = required | {"unplugged_state"}
    else:
        allowed_config = required
    if not isinstance(config, dict) or set(config) != allowed_config or config.get("manual_metered") is not True or config.get("enabled") is not True:
        return _blocked(base, None, None, None, "recurring_config_invalid")

    authorised = _parse_entity_timestamp(config["policy_authorised_at"], "policy_authorised_at")
    if authorised > now or settings.get("mode") != "apply" or settings.get("control_model") != "deye_solarman" or not settings.get("grid_charge_support") or settings.get("execution_authorised") is not True or settings.get("household_fallback") is not True:
        return _blocked(base, None, None, None, "recurring_not_authorised")
    if any(not isinstance(config[name], str) or not config[name].startswith("sensor.") for name in ("energy_entity", "power_entity")):
        return _blocked(base, None, None, None, "recurring_meter_mapping_invalid")
    if "unplugged_state" in config and not valid_connection_state(config["unplugged_state"]):
        return _blocked(base, None, None, None, "recurring_unplugged_state_invalid")

    measurements = measurement_policy(base)
    target = _number(base.get_arg("car_charging_ac_energy_kwh", 22), "manual_ac_target", 1, 22)
    rate = _number(base.car_charging_rate[0], "ev_rate", 0.001)
    efficiency = _number(base.car_charging_loss, "ev_efficiency", 0.001, 1)
    _number(base.car_charging_battery_size[0], "ev_capacity", 0.001)

    components = getattr(base, "components", None)
    storage = components.get_component("storage") if components else None
    if storage is None:
        return _blocked(base, None, None, None, "recurring_storage_required")

    def read(entity):
        """Read a cached HA observation without refreshing or touching the device."""
        value = _read_entity_state(base, entity)
        if value is None or value["last_changed"] > now or value["last_updated"] > now:
            raise ValueError("recurring_entity_unavailable_or_future")
        return value

    try:
        connection = read(settings.get("connection_entity"))
        allowed, _, _ = vehicle_policy(settings, base.args)
    except (ValueError, TypeError):
        return _blocked(base, None, None, None, "recurring_connection_invalid")
    if not vehicle_state_valid(settings, connection, base.args):
        return _blocked(base, None, None, None, "recurring_connection_invalid")
    if not isinstance(allowed, (list, tuple)) or not allowed:
        return _blocked(base, None, None, None, "recurring_connection_invalid")
    if config.get("unplugged_state") in allowed:
        return _blocked(base, None, None, None, "recurring_unplugged_state_invalid")
    stop = _vehicle_stop(base, settings, consent, connection, now, measurements["soc_recent_seconds"])
    if stop:
        revoke_manual_consent(base)
        return {"status": "blocked", "reason": stop}
    connection_age = (now - connection["value_last_changed"]).total_seconds()
    if connection["state"] not in allowed and connection_age <= measurements["soc_recent_seconds"]:
        return _blocked(base, None, None, None, "connection_not_confirmed")
    log_connection_warning(base, settings, connection)

    try:
        permission = read(settings.get("permission_entity"))
        if permission["state"] != "on":
            return _blocked(base, None, None, None, "permission_not_granted")
        relay = read(settings.get("relay_entity"))
        if relay["state"] not in ("on", "off"):
            return _blocked(base, None, None, None, "recurring_relay_invalid")
        if settings.get("home_entity"):
            home = read(settings["home_entity"])
            if home["state"] != "home":
                return _blocked(base, None, None, None, "ev_not_home")
        raw_meter = read(config["energy_entity"])
        raw_power = read(config["power_entity"])
        meter = normalise_car_meter(base, raw_meter, "kWh")
        power = normalise_car_meter(base, raw_power, "kW")
        total = _number(float(meter["state"]), "ev_meter_total")
        power_kw = _number(float(power["state"]), "ev_power", 0, rate * (1 + measurements["meter_power_tolerance_percent"] / 100))
        waiting = []
        starting = False
        if (now - power["last_updated"]).total_seconds() > measurements["soc_recent_seconds"]:
            if _relay_just_closed(base, settings, relay, power_kw, now, measurements["soc_recent_seconds"]):
                # A change-only meter still shows its idle zero until the car draws power.
                starting = True
            else:
                idle_since = now - timedelta(minutes=20)
                max_age = measurements["meter_stall_seconds"]
                if not _silent_breaker_idle(base, settings, config, relay, meter, power, idle_since, now, max_age):
                    raise ValueError("recurring_power_stale")
                if not _recovery_breaker_witness(base, settings, idle_since, now, max_age, silent=True, waiting=waiting) and not waiting:
                    raise ValueError("recurring_power_stale")
        if meter["last_changed"] > meter["last_updated"]:
            raise ValueError("recurring_meter_cycle_unproven")
        meter_epoch = _meter_epoch(meter["attributes"], meter["last_updated"])
    except (ValueError, TypeError, KeyError):
        return _blocked(base, None, None, None, "recurring_measurement_invalid")

    try:
        before = _load_record(storage, now)
    except Exception:
        return _blocked(base, storage, None, None, "recurring_storage_corrupt")
    policy = _policy(settings, target, rate, efficiency)
    session = before.get("session") if before else None
    new_session = session is None or session.get("consent_id") != consent["id"]
    if before is not None and before["policy"] != policy:
        # A new grant can change the AC budget, never the meter or safety policy.
        if not new_session or not session or before["policy"] != _policy(settings, session["target_ac_kwh"], rate, efficiency):
            return _blocked(base, storage, before, None, "recurring_policy_changed_requires_reconsent")
    if starting:
        # Only the session that was verified idle just before this relay closure may start.
        verified = False
        if not new_session and before["active"] and not before["invalid"]:
            checked = _parse_entity_timestamp(session["last_checked"], "last_checked")
            verified = checked >= relay["last_changed"] - timedelta(seconds=measurements["meter_stall_seconds"])
        if not verified:
            return _blocked(base, None, None, None, "recurring_measurement_invalid")
    if waiting:
        if new_session and relay["state"] == "off" and power_kw == 0:
            return _blocked(base, None, None, None, waiting[0], revoke=False)
        return _blocked(base, None, None, None, "recurring_measurement_invalid")
    if new_session:
        if relay["state"] != "off" or power_kw > measurements["idle_power_kw"]:
            return _blocked(base, storage, before, before, "recurring_new_baseline_requires_off")
        started = now
        departure = next_departure(base, now)
        if started >= departure:
            return _blocked(base, storage, before, before, "recurring_deadline_invalid")
        identity = hashlib.sha256((consent["id"] + started.isoformat()).encode()).hexdigest()
        session = {
            "identity": identity,
            "consent_id": consent["id"],
            "started_at": started.isoformat(),
            "departure": departure.isoformat(),
            "target_ac_kwh": target,
            "meter_baseline": total,
            "last_energy": total,
            "last_checked": now.isoformat(),
            "last_energy_progress_at": now.isoformat(),
        }
        record = {
            "version": 1,
            "policy": policy,
            "active": True,
            "invalid": "",
            "session": session,
            "meter_cycle": {
                "identity": identity,
                "last_reset": meter_epoch,
                "publication": [meter["last_changed"].isoformat(), meter["last_updated"].isoformat()],
            },
            "notice_sent": False,
        }
    else:
        record = deepcopy(before)
        session = record["session"]
        if not record["active"] or record["invalid"]:
            return _blocked(base, storage, before, record, "recurring_session_stopped")
        if session["target_ac_kwh"] != target:
            return _blocked(base, storage, before, record, "recurring_policy_changed_requires_reconsent")
        if now >= _parse_entity_timestamp(session["departure"], "session_departure"):
            if consent["expires_at"] is not None:
                return _blocked(base, storage, before, record, "recurring_deadline_expired")
            session["departure"] = next_departure(base, now).isoformat()
        if meter_epoch != record["meter_cycle"]["last_reset"]:
            return _blocked(base, storage, before, record, "recurring_meter_contradiction")
        previous_publication = record["meter_cycle"]["publication"]
        publication = [meter["last_changed"].isoformat(), meter["last_updated"].isoformat()]
        previous_energy = _number(session["last_energy"], "last_meter_energy")
        if previous_publication != publication or total != previous_energy:
            if meter_epoch is not None:
                consistent = total >= previous_energy
            elif relay["state"] == "on":
                consistent = _live_meter_cycle(base, raw_meter, previous_publication, previous_energy, total)
            else:
                consistent = _legacy_meter_cycle(base, config["energy_entity"], session, meter, now, previous_publication, tolerate_gaps=True)
            if consistent is None:
                return _blocked(base, storage, before, record, "recurring_meter_cycle_unproven")
            if not consistent:
                return _blocked(base, storage, before, record, "recurring_meter_contradiction")

    started = _parse_entity_timestamp(session["started_at"], "session_start")
    baseline = _number(session["meter_baseline"], "meter_baseline")
    last_energy = _number(session["last_energy"], "last_meter_energy")
    delivered = total - baseline
    if delivered < 0 or total < last_energy:
        return _blocked(base, storage, before, record, "recurring_meter_contradiction")
    elapsed_hours = max(0, (now - started).total_seconds() / 3600)
    interval_hours = max(0, (now - _parse_entity_timestamp(session["last_checked"], "last_checked")).total_seconds() / 3600)
    tolerance = measurements["meter_energy_tolerance_kwh"]
    power_factor = 1 + measurements["meter_power_tolerance_percent"] / 100
    if delivered > rate * elapsed_hours * power_factor + tolerance or total - last_energy > rate * interval_hours * power_factor + tolerance:
        return _blocked(base, storage, before, record, "recurring_meter_contradiction")

    progressed = total > last_energy
    if progressed:
        session["last_energy_progress_at"] = meter["last_changed"].isoformat()
    estimate = min(target, delivered) * efficiency
    complete = delivered >= target
    if not complete and relay["state"] == "on":
        last_progress = _parse_entity_timestamp(session["last_energy_progress_at"], "last_energy_progress_at")
        stalled_since = max(relay["last_changed"], last_progress)
        if (now - stalled_since).total_seconds() > measurements["meter_stall_seconds"]:
            return _blocked(base, storage, before, record, "recurring_meter_stopped", notice=True)

    session.update(last_energy=total, last_checked=now.isoformat())
    record.update(active=not complete, invalid="recurring_target_met" if complete else "", policy=policy)
    record["meter_cycle"] = {
        "identity": session["identity"],
        "last_reset": meter_epoch,
        "publication": [meter["last_changed"].isoformat(), meter["last_updated"].isoformat()],
    }
    _save(storage, before, record)
    observation = {
        "ev_soc": estimate,
        "planning_soc_kwh": estimate,
        "ev_soc_source": "manual_metered_ac_estimate",
        "soc_observed_at": None,
        "soc_observation_age_minutes": None,
        "ev_soc_is_estimate": True,
        "ev_metered_ac_kwh": delivered,
        "ev_ac_target_kwh": target,
        "ev_power_kw": power_kw,
        "session_complete": complete,
        "policy_authorised_at": config["policy_authorised_at"],
        "sensor_session_started_at": session["started_at"],
        "manual_connection_override": connection["state"] not in allowed,
        "connection_state": connection["state"],
        "connection_last_changed": connection["last_changed"].isoformat(),
        "connection_last_updated": connection["last_updated"].isoformat(),
        "observed_target_met": None,
    }
    if complete:
        revoke_manual_consent(base, temporary_only=True)
    deadline = _parse_entity_timestamp(session["departure"], "session_departure")
    if consent["expires_at"] is None:
        # A persistent operator preference is not a departure-time lease. Keep
        # planning bounded to one native forecast horizon and renew it on each
        # reconciliation; the AC target, tariff and physical guards still stop
        # execution independently. Preserve the scheduled departure in Storage.
        forecast_end = base.now_utc.astimezone(timezone.utc) + timedelta(minutes=base.forecast_minutes)
        deadline = max(deadline, forecast_end)
    else:
        deadline = min(consent["expires_at"], deadline)
    return {
        "status": "ready",
        "reason": None,
        "identity": session["identity"],
        "session": {
            "available_from": session["started_at"],
            "departure": deadline.isoformat(),
            "soc_kwh": estimate,
            "soc_observed_at": None,
        },
        "ready_at": deadline.isoformat(),
        "observation": observation,
        "latest_deadline": None,
    }


def resolve_manual_metered_session(base, settings, now):
    """Fail closed without clearing a standing preference on evidence faults."""
    try:
        return _resolve(base, settings, now.astimezone(timezone.utc))
    except Exception as error:
        revoke_manual_consent(base, temporary_only=True)
        if isinstance(error, ValueError) and str(error).startswith("recurring_"):
            return {"status": "blocked", "reason": str(error)}
        return {"status": "blocked", "reason": "recurring_evidence_invalid"}
