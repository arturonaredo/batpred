"""Consent-gated recurring EV sessions measured only by a dedicated AC counter."""

from copy import deepcopy
from datetime import timedelta, timezone
import hashlib
import json
import re

from car_charging_consent import current_manual_consent, revoke_manual_consent
from car_charging_config import measurement_policy
from car_charging_measurements import normalise_car_meter

STORAGE_MODULE = "car_charging"
STORAGE_FILE = "manual_metered_session"
START_SECONDS = 30
REPORT_SECONDS = 60
# Bound even low-power-factor standby to a small fraction of charging current.
MAX_STANDBY_AMPS = 0.2

# HA's state_changed stream omits identical readings. Read the actual report
# clocks together, without polling hardware or writing anything to HA.
BREAKER_REPORT = """
{% set ids = ENTITIES %}
{% set entry = config_entry_id(ids[0]) %}
{% set same = device_id(ids[0]) is not none and ids|map('device_id')|unique|list|length == 1
              and ids|map('config_entry_id')|unique|list|length == 1 %}
{% set load = LOAD_ENTITY %}
{% if load %}
  {% set same = same and device_id(load) is not none and device_id(load) != device_id(ids[0])
                and config_entry_id(load) is not none and config_entry_id(load) != entry
                and config_entry_attr(config_entry_id(load),'state')|string == 'loaded' %}
{% endif %}
{% set ns = namespace(rows=[]) %}
{% for e in ids %}
  {% set s = states[e] %}
  {% set ns.rows = ns.rows + [[s.state, s.last_changed.isoformat(), s.last_updated.isoformat(),
      s.last_reported.isoformat(), s.attributes.get('unit_of_measurement'), s.attributes.get('restored',false)]] %}
{% endfor %}
{{ [config_entry_attr(entry,'domain'), config_entry_attr(entry,'state')|string, same, ns.rows] | to_json }}
"""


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
    fields = {"version", "policy", "active", "invalid", "session", "meter_cycle", "notice_sent"}
    if not isinstance(record, dict) or type(record.get("version")) is not int:
        raise ValueError("recurring_storage_corrupt")
    if record["version"] == 1 and set(record) == fields:
        # A previous successful resolution says nothing about the relay or the lease.
        record = dict(record, version=2, idle_proof=None, start_grace=None)
    if record["version"] != 2 or set(record) != fields | {"idle_proof", "start_grace"}:
        raise ValueError("recurring_storage_corrupt")
    if type(record["active"]) is not bool or not isinstance(record["policy"], str) or not isinstance(record["invalid"], str) or type(record["notice_sent"]) is not bool:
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
    proof, grace = record["idle_proof"], record["start_grace"]
    checked = _parse_entity_timestamp(session["last_checked"], "last_checked")
    if proof is not None:
        if not isinstance(proof, dict) or set(proof) != {"at", "relay", "lease", "power", "current", "fault"}:
            raise ValueError("recurring_storage_corrupt")
        idle = _parse_entity_timestamp(proof["at"], "idle")
        if not _parse_entity_timestamp(session["started_at"], "session_start") <= idle <= checked or any(_parse_entity_timestamp(proof[key], key) > idle for key in proof):
            raise ValueError("recurring_storage_corrupt")
    if grace is not None:
        if not proof or not isinstance(grace, dict) or set(grace) != {"closed_at", "deadline"}:
            raise ValueError("recurring_storage_corrupt")
        closed = _parse_entity_timestamp(grace["closed_at"], "closed_at")
        deadline = _parse_entity_timestamp(grace["deadline"], "deadline")
        if not idle < closed <= checked or not closed < deadline <= idle + timedelta(seconds=START_SECONDS):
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
        after["invalid"] = after["invalid"] or reason
        reason = after["invalid"]
        notice = notice or reason == "recurring_meter_cycle_unproven"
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
            message = "EV manual metered session stopped: no AC energy delivery was observed."
            if reason == "recurring_meter_cycle_unproven":
                message = "EV charging stopped: AC meter continuity could not be verified. Check the meter and energy delivered before renewing manual consent."
            run_async(base.async_call_notify(message))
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


def _reported_until(base, settings, read, now, closed=None, load=None):
    """Corroborate the exact cached values against one recent Tuya Local device report."""
    from car_charging_plan import _parse_entity_timestamp

    witness = settings["breaker_witness"]
    config = settings["recurring_session"]
    entities = [config["power_entity"], witness["current_entity"], witness["voltage_entity"], settings["relay_entity"], config["energy_entity"], witness["fault_entity"]]
    if len(set(entities)) != len(entities) or not all(re.fullmatch(r"(?:sensor|switch|binary_sensor)\.[a-z0-9_]+", entity) for entity in entities):
        raise ValueError("recurring_measurement_invalid")
    if load is not None and (load in entities or not re.fullmatch(r"sensor\.[a-z0-9_]+", load)):
        return None
    template = BREAKER_REPORT.replace("ENTITIES", json.dumps(entities)).replace("LOAD_ENTITY", json.dumps(load or ""))
    try:
        result = base.ha_interface.api_call("/api/template", {"template": template}, post=True, silent=True, track_outage=False)
    except Exception:
        return None
    if not isinstance(result, list) or len(result) != 4 or result[:2] != ["tuya_local", "loaded"] or result[2] is not True:
        return None
    if not isinstance(result[3], list) or len(result[3]) != len(entities):
        return None
    reports = []
    for entity, row in zip(entities, result[3]):
        sample = read(entity)
        if not isinstance(row, list) or len(row) != 6:
            return None
        state, changed, updated, reported, unit, restored = row
        if restored is not False or state != sample["state"] or unit != sample["attributes"].get("unit_of_measurement"):
            return None
        if _parse_entity_timestamp(changed, "reported_change") != sample["last_changed"] or _parse_entity_timestamp(updated, "reported_update") != sample["last_updated"]:
            return None
        at = _parse_entity_timestamp(reported, "report_time")
        if not sample["last_updated"] <= at <= now or (closed is not None and at < closed):
            return None
        reports.append(at)
    if (max(reports) - min(reports)).total_seconds() > 1:
        return None
    expires = min(reports) + timedelta(seconds=REPORT_SECONDS)
    return expires if expires > now else None


def _breaker_sample(read, settings, now, reported_until=None):
    """Check all independent live breaker channels during the short start interval."""
    from car_charging_plan import _number

    witness = settings["breaker_witness"]
    voltage = read(witness["voltage_entity"])
    current = read(witness["current_entity"])
    fault = read(witness["fault_entity"])
    if fault["state"] != "off" or (not reported_until and (now - voltage["last_changed"]).total_seconds() > REPORT_SECONDS):
        raise ValueError("recurring_measurement_invalid")
    for sample, unit in ((voltage, "V"), (current, "A")):
        if sample["attributes"]["unit_of_measurement"] != unit or isinstance(sample["state"], bool):
            raise ValueError("recurring_measurement_invalid")
    _number(float(voltage["state"]), "breaker_voltage", 100, 260)
    return current, _number(float(current["state"]), "breaker_current", 0), fault


def _changed_from_zero(sample, anchor, closed):
    """Require a linked numeric transition, excluding cold reads and reformatted zeroes."""
    from car_charging_plan import _number, _parse_entity_timestamp

    previous = None
    for row in sample.get("value_history") or ():
        stamp = _parse_entity_timestamp(row["at"], "sample")
        if stamp < anchor:
            continue
        if isinstance(row["state"], bool):
            return False
        value = _number(float(row["state"]), "breaker_sample", 0)
        if previous is None:
            if stamp != anchor or value != 0:
                return False
        elif stamp <= max(closed, previous) or value == last_value:
            return False
        previous, last_value = stamp, value
    return previous == sample["last_changed"] and previous > closed


def _live_grant(base, lease, now):
    """Only our continuously live lease may use a same-value breaker report."""
    from car_charging_plan import _parse_entity_timestamp

    grant = getattr(base, "_car_metered_start", None)
    if not grant or lease["state"] != "on" or grant["on"] != lease["last_changed"]:
        raise ValueError("recurring_measurement_invalid")
    attrs = lease["attributes"]
    issued = _parse_entity_timestamp(attrs["valid_from"], "lease_start")
    expires = _parse_entity_timestamp(attrs["valid_until"], "lease_end")
    if attrs.get("source") != "predbat" or type(attrs.get("lease_version")) is not int or attrs["lease_version"] != 1:
        raise ValueError("recurring_measurement_invalid")
    if not grant["issued"] <= issued <= now < expires <= issued + timedelta(seconds=300):
        raise ValueError("recurring_measurement_invalid")
    return grant, expires


def _linked_closure(grant, relay, now, off=None):
    """Require the first adjacent OFF -> ON edge across our original grant."""
    from car_charging_plan import _parse_entity_timestamp

    edges = [(row["state"], _parse_entity_timestamp(row["at"], "relay_edge")) for row in (relay.get("value_history") or [])[-2:]]
    closed = relay["last_changed"]
    if relay["state"] != "on" or len(edges) != 2 or edges[0][0] != "off" or edges[1] != ("on", closed):
        raise ValueError("recurring_measurement_invalid")
    if edges[0][1] > grant["issued"] or (off is not None and edges[0][1] != off) or not grant["on"] < closed <= now or closed >= grant["deadline"]:
        raise ValueError("recurring_measurement_invalid")
    return closed


class _ConcurrentReading(Exception):
    """A measurement changed while the session was waiting for HA evidence."""


def _steady_deadline(base, settings, read, relay, lease, now, power, idle_kw):
    """Corroborate stable charging power with both the breaker and an independent inverter."""
    grant, _ = _live_grant(base, lease, now)
    closed = _linked_closure(grant, relay, now)
    power_kw = power["state"]
    load = None
    if power_kw > idle_kw:
        load = base.get_arg("load_power", None, indirect=False, index=0)
        if not load or base.get_arg("load_power_invert", False, index=0) or power["value_last_changed"] <= closed:
            raise ValueError("recurring_power_stale")
    reported = _reported_until(base, settings, read, now, closed, load)
    if not reported:
        raise ValueError("recurring_power_stale")
    current, amps, fault = _breaker_sample(read, settings, now, reported)
    if fault["last_changed"] > grant["on"] or (amps > 0) != (power_kw > 0):
        raise ValueError("recurring_measurement_invalid")
    if load is None:
        if amps > MAX_STANDBY_AMPS:
            raise ValueError("recurring_measurement_invalid")
        return reported
    voltage = float(read(settings["breaker_witness"]["voltage_entity"])["state"])
    apparent_kw = voltage * amps / 1000
    if current["value_last_changed"] <= closed or not 0.9 * apparent_kw <= power_kw <= 1.02 * apparent_kw:
        raise ValueError("recurring_measurement_invalid")
    demand = normalise_car_meter(base, read(load, retry_seconds=1), "kW")
    measured = demand["value_last_changed"]
    expires = measured + timedelta(seconds=REPORT_SECONDS)
    if demand["attributes"].get("restored") or demand["state"] < power_kw or measured <= power["last_changed"] or expires <= now:
        raise ValueError("recurring_power_stale")
    return min(reported, expires)


def _batch_authorised(base, entity, progress, opened):
    """Require continuous recorded ON renewals until the withdrawal that opened the relay."""
    from car_charging_plan import _parse_entity_timestamp

    start = progress.replace(microsecond=0)
    rows = base.ha_interface.get_history_window(entity, start, opened, significant_changes_only=False)
    if not isinstance(rows, list) or len(rows) != 1:
        return False
    previous = withdrawn = None
    for row in rows[0]:
        stamp = _parse_entity_timestamp(row["last_updated"], "lease_update")
        if row["entity_id"] != entity or stamp > opened or (previous is None and stamp != start) or (previous is not None and not 0 < (stamp - previous).total_seconds() <= REPORT_SECONDS):
            return False
        if row["state"] == "off":
            withdrawn = withdrawn or stamp
            if previous is None or (opened - withdrawn).total_seconds() > 5 or _parse_entity_timestamp(row["last_changed"], "withdrawal") != withdrawn:
                return False
        elif withdrawn or row["state"] != "on":
            return False
        previous = stamp
    return withdrawn is not None


def _batch_at_expiry(base, entity, live, progress, opened, checked, now, stall):
    """Prove one continuous grant followed by one withdrawal, including an expiry before OFF publication."""
    from car_charging_plan import _parse_entity_timestamp

    start = progress.replace(microsecond=0)
    withdrawn = live["last_changed"]
    if not opened <= withdrawn <= opened + timedelta(seconds=5) or withdrawn >= checked:
        return False
    history = base.ha_interface.get_history_window(entity, start, now, significant_changes_only=False)
    if not isinstance(history, list) or len(history) != 1:
        return False
    previous = grant = None
    off = False
    for row in history[0]:
        changed = _parse_entity_timestamp(row["last_changed"], "lease_change")
        updated = _parse_entity_timestamp(row["last_updated"], "lease_update")
        if row["entity_id"] != entity or row["attributes"].get("restored") or not changed <= updated <= now:
            return False
        if previous is None:
            if changed != start or updated != start or row["state"] != "on":
                return False
        elif not 0 < (updated - previous).total_seconds() <= (stall if off else REPORT_SECONDS):
            return False
        elif row["state"] == "on":
            # The first row is clipped. Subsequent renewals refer to the
            # actual grant time, which must precede that clipped anchor.
            if off or changed > start or updated > opened or (grant is not None and grant != changed):
                return False
            grant = changed
        elif row["state"] == "off" and changed == withdrawn and (off or updated == withdrawn):
            off = True
        else:
            return False
        previous = updated
    return grant is not None and off and previous == live["last_updated"] and (now - previous).total_seconds() <= stall


def _batch_before_restore(base, settings, relay, meter, power, published, now, stall, faults, amps, watts):
    """Separate one later idle restart from the measured delivery, without filling a gap with zero."""
    from car_charging_recurring import _restored_breaker_idle

    restored = relay["last_changed"]
    recovered = power["last_changed"]
    if len(faults) != 2 or abs((faults[-1][0] - restored).total_seconds()) > 1:
        return False
    for points in (amps, watts):
        if len(points) < 4:
            return False
        (lost, updated, missing), (back, last, live) = points[-2:]
        if lost != updated or back != last or abs((lost - restored).total_seconds()) > 1 or abs((back - recovered).total_seconds()) > 1:
            return False
        if missing["state"] != "unknown" or float(live["state"]) != 0 or now - back <= timedelta(minutes=20):
            return False
    # Allow for withdrawal of a final offer after the original relay opened.
    # From then on require the same total, OFF relay and renewed OFF leases
    # across the restart, including the independent 180-second recovery limit.
    since = published + timedelta(seconds=REPORT_SECONDS)
    return _restored_breaker_idle(base, settings, settings["recurring_session"], relay, meter, power, since, now, stall)


def _delayed_batch(base, settings, read, record, relay, power, meter, now, maximum_kw, tolerance, stall):
    """Return the original publication only for a proven increment after a witnessed switch-off."""
    from car_charging_plan import _parse_entity_timestamp
    from car_charging_recurring import _now_history

    session = record["session"]
    progress = _parse_entity_timestamp(session["last_energy_progress_at"], "progress")
    checked = _parse_entity_timestamp(session["last_checked"], "checked")
    increment = meter["state"] - session["last_energy"]
    if power["state"] != 0 or relay["state"] != "off" or now - progress > timedelta(days=1, seconds=stall):
        return False
    if record["meter_cycle"]["publication"] != [progress.isoformat()] * 2 or record["meter_cycle"]["last_reset"] is not None:
        return False
    config = settings["recurring_session"]
    witness = settings["breaker_witness"]
    switches = _now_history(base, settings["relay_entity"], relay, progress, now)
    restored = len(switches) == 3
    if [row["state"] for _, _, row in switches] != (["on", "off", "off"] if restored else ["on", "off"]):
        return False
    opened = switches[1][0]
    totals = _now_history(base, config["energy_entity"], meter, progress, now, "kWh")
    publications = [(changed, updated, row["state"]) for changed, updated, row in totals if updated >= progress]
    if len(publications) != (3 if restored else 2) or publications[0] != (progress, progress, session["last_energy"]):
        return False
    published = publications[1][0]
    if publications[1] != (published, published, meter["state"]) or not progress >= _parse_entity_timestamp(session["started_at"], "started"):
        return False
    if not progress < opened <= checked < published <= now or (published - progress).total_seconds() > stall:
        return False
    if (now - published).total_seconds() > 86400 or not 0 < increment <= maximum_kw * (opened - progress).total_seconds() / 3600 + tolerance:
        return False
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    live = read(lease)
    if live["state"] != "off":
        return False
    unproven = record["invalid"] == "recurring_meter_cycle_unproven"
    if unproven:
        # The previous successful check must already have seen the stop.
        # A lost link during delivery or an intervening restore is not a
        # delayed Recorder commit.
        if restored or not _batch_at_expiry(base, lease, live, progress, opened, checked, now, stall):
            return False
    else:
        if (published - opened).total_seconds() > REPORT_SECONDS or increment <= maximum_kw * (published - checked).total_seconds() / 3600 + tolerance:
            return False
        if not _batch_authorised(base, lease, progress, opened):
            return False
    fault = witness["fault_entity"]
    faults = _now_history(base, fault, read(fault), progress, now)
    if any(row["state"] != "off" for _, _, row in faults):
        return False
    current = witness["current_entity"]
    amps = _now_history(base, current, read(current), progress, now)
    watts = _now_history(base, config["power_entity"], read(config["power_entity"]), progress, now)
    if restored:
        if not _batch_before_restore(base, settings, relay, meter, power, published, now, stall, faults, amps, watts):
            return False
        amps, watts = amps[:-2], watts[:-2]
    watts = [(at, updated, normalise_car_meter(base, row, "kW")) for at, updated, row in watts]
    for points in (amps, watts):
        if len(points) < 2 or not opened <= points[-1][0] <= opened + timedelta(seconds=5) or float(points[-1][2]["state"]) != 0:
            return False
        if unproven and points[-1][1] >= checked:
            return False
    if unproven and any(row["attributes"].get("restored") for series in (switches, totals, faults, amps, watts) for _, _, row in series):
        return False
    if any(row["attributes"].get("unit_of_measurement") != "A" or isinstance(row["state"], bool) for _, _, row in amps):
        return False
    if any(not 0 < float(row["state"]) <= maximum_kw * 10 or at >= opened for at, _, row in amps[:-1]):
        return False
    amp_hours = sum(float(row["state"]) * (min(end, opened) - max(at, progress)).total_seconds() / 3600 for (at, _, row), (end, _, _) in zip(amps, amps[1:]))
    integral = 0
    for (at, _, row), (end, _, _) in zip(watts, watts[1:]):
        if not 0 < row["state"] <= maximum_kw or at >= opened:
            return False
        integral += row["state"] * (min(end, opened) - max(at, progress)).total_seconds() / 3600
    # Apply the same 100–260 V envelope and power factor bounds as the live checks.
    if 100 * 0.9 * amp_hours / 1000 <= integral <= 260 * 1.02 * amp_hours / 1000 and abs(increment - integral) <= min(0.02, tolerance):
        return published
    return False


def _archive_record(storage, before, kind, **facts):
    """Keep the old ledger and its corroborating evidence before committing a correction."""
    from ha import run_async

    evidence = {"before": before, **facts}
    name = "manual_metered_" + kind + "_" + hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()
    existing = run_async(storage.load_checked(STORAGE_MODULE, name))
    if existing is None:
        if run_async(storage.save(STORAGE_MODULE, name, evidence, format="json", expiry=None)) is not True:
            raise ValueError("recurring_storage_write_failed")
        existing = run_async(storage.load_checked(STORAGE_MODULE, name))
    if existing != evidence:
        raise ValueError("recurring_storage_corrupt")


def _empty_start(base, settings, record, read, lease, relay, meter, power, now, max_age):
    """Prove the expired attempt itself, including the interval before the new idle window."""
    from car_charging_plan import _parse_entity_timestamp
    from car_charging_recurring import _now_history

    proof = record["idle_proof"]
    grace = record["start_grace"]
    at = _parse_entity_timestamp(proof["at"], "idle")
    closed = _parse_entity_timestamp(grace["closed_at"], "closed_at")
    deadline = _parse_entity_timestamp(grace["deadline"], "deadline")
    checked = _parse_entity_timestamp(record["session"]["last_checked"], "last_checked")
    opened, withdrawn = relay["last_changed"], lease["last_changed"]
    if not closed <= checked < deadline <= opened <= withdrawn <= deadline + timedelta(seconds=START_SECONDS) or now - at > timedelta(hours=24):
        raise ValueError("recurring_measurement_invalid")

    # Include the second before the grant, even when all three edges are in one second.
    anchor = at.replace(microsecond=0) - timedelta(seconds=1)

    def history(entity, sample, unit=None):
        """Check the live endpoint and reject restored or missing Recorder evidence."""
        rows = _now_history(base, entity, sample, anchor, now, unit)
        if sample["attributes"].get("restored") or any(row["attributes"].get("restored") for _, _, row in rows):
            raise ValueError("recurring_measurement_invalid")
        return rows

    edges = history(settings["relay_entity"], relay)
    if [(changed, updated, row["state"]) for changed, updated, row in edges] != [(anchor, anchor, "off"), (closed, closed, "on"), (opened, opened, "off")]:
        raise ValueError("recurring_measurement_invalid")
    grants = history("binary_sensor." + base.prefix + "_car_charging_slot", lease)
    if len(grants) < 3 or grants[0][2]["state"] != "off" or not at < grants[1][0] == grants[1][1] < closed:
        raise ValueError("recurring_measurement_invalid")
    granted = grants[1][0]
    previous = anchor
    for changed, updated, row in grants[1:]:
        if updated < withdrawn:
            if row["state"] != "on" or changed != granted or updated >= deadline:
                raise ValueError("recurring_measurement_invalid")
        elif changed != withdrawn or row["state"] != "off" or (previous < withdrawn and updated != withdrawn):
            raise ValueError("recurring_measurement_invalid")
        if (updated - previous).total_seconds() > (REPORT_SECONDS if previous < withdrawn else max_age):
            raise ValueError("recurring_measurement_invalid")
        previous = updated

    config, witness = settings["recurring_session"], settings["breaker_witness"]
    current, fault = read(witness["current_entity"]), read(witness["fault_entity"])
    for name, sample in (("current", current), ("fault", fault), ("power", power)):
        if sample["last_changed"] != _parse_entity_timestamp(proof[name], name):
            raise ValueError("recurring_measurement_invalid")
    if [meter["last_changed"].isoformat(), meter["last_updated"].isoformat()] != record["meter_cycle"]["publication"] or meter["state"] != record["session"]["last_energy"]:
        raise ValueError("recurring_measurement_invalid")
    channels = ((config["energy_entity"], meter, "kWh"), (config["power_entity"], power, "kW"), (witness["current_entity"], current, None), (witness["fault_entity"], fault, None))
    for entity, sample, unit in channels:
        rows = history(entity, sample, unit)
        if len(rows) != 1 or sample["last_updated"] >= anchor or (sample is current and rows[0][2]["attributes"].get("unit_of_measurement") != "A"):
            raise ValueError("recurring_measurement_invalid")
    voltage = witness["voltage_entity"]
    for _, _, row in history(voltage, read(voltage)):
        if row["attributes"].get("unit_of_measurement") != "V" or not 100 <= float(row["state"]) <= 260:
            raise ValueError("recurring_measurement_invalid")
    return {"granted": granted.isoformat(), "opened": opened.isoformat(), "withdrawn": withdrawn.isoformat()}


def _start_deadline(base, record, read, settings, relay, power, lease, now, idle_kw):
    """Consume one proven OFF interval on the exact grant and linked relay edge."""
    from car_charging_plan import _parse_entity_timestamp

    proof, grace = record["idle_proof"], record["start_grace"]
    stamps = {key: _parse_entity_timestamp(value, key) for key, value in proof.items()}
    grant, expires = _live_grant(base, lease, now)
    if grant["off"] != stamps["lease"]:
        raise ValueError("recurring_measurement_invalid")
    deadline = grant["deadline"]
    # The final OFF check can follow the dispatch clock by milliseconds. It
    # must precede the actual HA edge, and cannot extend the original grant.
    if not stamps["at"] < grant["on"] <= now or not grant["on"] < deadline <= min(stamps["at"], grant["issued"]) + timedelta(seconds=START_SECONDS):
        raise ValueError("recurring_measurement_invalid")
    # Keep the original, non-renewable grace. Beyond it every check requires
    # a real report after closure, bounded by the oldest channel in that report.
    closed = relay["last_changed"] if relay["state"] == "on" else None
    reported = _reported_until(base, settings, read, now)
    # HA can stamp siblings from the relay packet on either side of the
    # edge. That packet can confirm voltage, but cannot extend the grant.
    if reported and (closed is None or reported - timedelta(seconds=REPORT_SECONDS) < closed):
        reported = min(deadline, reported)
    if expires > deadline and (not grace or not reported or expires > reported):
        raise ValueError("recurring_measurement_invalid")
    current, amps, fault = _breaker_sample(read, settings, now, reported)
    if fault["last_changed"] != stamps["fault"]:
        raise ValueError("recurring_measurement_invalid")
    if relay["state"] == "off":
        if grace or relay["last_changed"] != stamps["relay"] or amps or current["last_changed"] != stamps["current"] or power["state"] or power["last_changed"] != stamps["power"]:
            raise ValueError("recurring_measurement_invalid")
        return reported or deadline

    _linked_closure(grant, relay, now, stamps["relay"])
    consumed = {"closed_at": closed.isoformat(), "deadline": deadline.isoformat()}
    if grace is not None and grace != consumed:
        raise ValueError("recurring_measurement_invalid")
    record["start_grace"] = consumed
    if power["state"] <= idle_kw and (amps > MAX_STANDBY_AMPS or (power["state"] > 0) != (amps > 0)):
        raise ValueError("recurring_measurement_invalid")
    if amps or current["last_changed"] != stamps["current"]:
        if not _changed_from_zero(current, stamps["current"], closed):
            raise ValueError("recurring_measurement_invalid")
    if power["state"] == 0 and power["last_changed"] == stamps["power"]:
        return reported or deadline
    if not _changed_from_zero(power, stamps["power"], closed) or (power["state"] > 0) != (amps > 0):
        raise ValueError("recurring_measurement_invalid")
    record.update(idle_proof=None, start_grace=None)
    return None


def _resolve(base, settings, now, observed):
    """Use AC energy for planning and vehicle observations only to stop."""
    from car_charging_plan import _number, _parse_entity_timestamp, _read_entity_state
    from car_charging_observation import valid_connection_state, vehicle_policy, vehicle_state_valid, log_connection_warning
    from car_charging_recurring import (
        _legacy_meter_cycle,
        _live_meter_cycle,
        _meter_epoch,
        _now_history,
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

    def read(entity, *, retry_seconds=0):
        """Read a cached HA observation without refreshing or touching the device."""
        value = _read_entity_state(base, entity)
        if value is None or value["last_changed"] > value["last_updated"]:
            raise ValueError("recurring_entity_unavailable_or_future")
        if observed.setdefault(entity, value) != value:
            raise ValueError("recurring_measurement_invalid")
        if value["last_updated"] > now:
            if retry_seconds and value["last_changed"] > now:
                raise _ConcurrentReading(value["last_updated"], retry_seconds)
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
    reconcile = False
    if not new_session and not before["active"] and consent["expires_at"] is None:
        reconcile = (before["invalid"], before["notice_sent"]) in (("recurring_meter_contradiction", False), ("recurring_meter_cycle_unproven", True))
    if not new_session and (not before["active"] or before["invalid"]) and not reconcile:
        return _blocked(base, storage, before, before, "recurring_session_stopped")
    try:
        raw_meter = read(config["energy_entity"], retry_seconds=1 if relay["state"] == "off" else 0)
        meter = normalise_car_meter(base, raw_meter, "kWh")
        total = _number(float(meter["state"]), "ev_meter_total")
        meter_epoch = _meter_epoch(meter["attributes"], meter["last_updated"])
    except (ValueError, TypeError, KeyError):
        if not new_session:
            return _blocked(base, storage, before, before, "recurring_meter_cycle_unproven")
        return _blocked(base, None, None, None, "recurring_measurement_invalid")
    try:
        power = normalise_car_meter(base, read(config["power_entity"]), "kW")
        power_kw = _number(float(power["state"]), "ev_power", 0, rate * (1 + measurements["meter_power_tolerance_percent"] / 100))
    except (ValueError, TypeError, KeyError):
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
            "version": 2,
            "idle_proof": None,
            "start_grace": None,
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
        if total < previous_energy:
            return _blocked(base, storage, before, record, "recurring_meter_contradiction")
        if previous_publication != publication or total != previous_energy:
            if meter_epoch is not None:
                consistent = total >= previous_energy
            elif relay["state"] == "on":
                consistent = _live_meter_cycle(base, raw_meter, previous_publication, previous_energy, total, require_chain=True)
            else:
                pending = []
                consistent = _legacy_meter_cycle(base, config["energy_entity"], session, meter, now, previous_publication, pending=pending)
                if pending and before["active"] and consent["expires_at"] is None and 0 <= (now - pending[0]).total_seconds() <= 10:
                    return _blocked(base, None, None, None, "recurring_meter_cycle_unproven")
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
    progressed = total > last_energy
    tolerance = measurements["meter_energy_tolerance_kwh"]
    power_factor = 1 + measurements["meter_power_tolerance_percent"] / 100
    maximum_kw = rate * power_factor
    progress = _parse_entity_timestamp(session["last_energy_progress_at"], "last_energy_progress_at")
    # A check of an unchanged counter does not start a new meter interval.
    # Exclude time before closure, after opening and beyond the stall bound.
    begin = max(started, progress, relay["last_changed"]) if relay["state"] == "on" else max(started, progress)
    end = meter["last_changed"] if relay["state"] == "on" else min(meter["last_changed"], relay["last_changed"])
    published = meter["last_changed"]
    if reconcile:
        # The proof bounds energy by the original ON interval. A later idle
        # restart must never extend that interval or count as energy progress.
        try:
            published = not record["idle_proof"] and not record["start_grace"] and _delayed_batch(base, settings, read, record, relay, power, meter, now, maximum_kw, tolerance, measurements["meter_stall_seconds"])
        except Exception:
            published = None
        if not published:
            return _blocked(base, storage, before, before, before["invalid"])
    elif relay["state"] == "off" and total - last_energy > tolerance:
        # A late batch cannot borrow time from the idle interval before closing.
        since = max(begin, end - timedelta(seconds=measurements["meter_stall_seconds"]))
        try:
            edges = _now_history(base, settings["relay_entity"], relay, since, now)
        except Exception:
            return _blocked(base, None, None, None, "recurring_measurement_invalid")
        if [row["state"] for _, _, row in edges] not in (["on", "off"], ["off", "on", "off"]):
            return _blocked(base, storage, before, record, "recurring_meter_contradiction")
        begin = max(begin, edges[-2][0])
    seconds = min((end - begin).total_seconds(), measurements["meter_stall_seconds"])
    if delivered > maximum_kw * elapsed_hours + tolerance or (progressed and not reconcile and (seconds <= 0 or total - last_energy > maximum_kw * seconds / 3600 + tolerance)):
        return _blocked(base, storage, before, record, "recurring_meter_contradiction")

    start_deadline = None
    empty_start = None
    try:
        silent = (now - power["last_changed"]).total_seconds() > measurements["soc_recent_seconds"]
        if record["idle_proof"] or silent:
            lease = read("binary_sensor." + base.prefix + "_car_charging_slot")
            if lease["state"] != "off" or relay["state"] != "off":
                if record["idle_proof"]:
                    start_deadline = _start_deadline(base, record, read, settings, relay, power, lease, now, measurements["idle_power_kw"])
                else:
                    start_deadline = _steady_deadline(base, settings, read, relay, lease, now, power, measurements["idle_power_kw"])
            else:
                idle_since = now - timedelta(minutes=20)
                max_age = measurements["meter_stall_seconds"]
                # Recorder can take up to six seconds to commit a recent OFF
                # renewal. Detect a voltage transition during that wait only.
                voltage_entity = settings["breaker_witness"]["voltage_entity"]
                check_voltage = not new_session and not reconcile and 0 <= (now - lease["last_updated"]).total_seconds() <= 10
                if check_voltage:
                    prior = _read_entity_state(base, voltage_entity)
                    if not prior or not prior["last_changed"] <= prior["last_updated"] <= now:
                        raise ValueError("recurring_measurement_invalid")
                if not _silent_breaker_idle(base, settings, config, relay, meter, power, idle_since, now, max_age):
                    raise ValueError("recurring_power_stale")
                if check_voltage:
                    read(voltage_entity, retry_seconds=6)
                waiting = []
                reported = None
                if not _recovery_breaker_witness(base, settings, idle_since, now, max_age, silent=True, waiting=waiting):
                    if waiting == ["recurring_voltage_pending"]:
                        reported = _reported_until(base, settings, read, now)
                    if not reported and waiting and new_session:
                        return _blocked(base, None, None, None, waiting[0], revoke=False)
                    if not reported:
                        raise ValueError("recurring_power_stale")
                current, amps, fault = _breaker_sample(read, settings, now, reported)
                if amps:
                    raise ValueError("recurring_measurement_invalid")
                if record["start_grace"]:
                    if consent["expires_at"] is not None or not record["active"] or record["notice_sent"] or progressed:
                        raise ValueError("recurring_measurement_invalid")
                    empty_start = _empty_start(base, settings, record, read, lease, relay, meter, power, now, max_age)
                    record["start_grace"] = None
                samples = {"relay": relay, "lease": lease, "power": power, "current": current, "fault": fault}
                record["idle_proof"] = {"at": now.isoformat(), **{key: sample["last_changed"].isoformat() for key, sample in samples.items()}}
                start_deadline = now + timedelta(seconds=min(START_SECONDS, measurements["soc_recent_seconds"]))
                if reported:
                    start_deadline = min(start_deadline, reported)
    except (ValueError, TypeError, KeyError):
        return _blocked(base, None, None, None, "recurring_measurement_invalid")

    if progressed:
        session["last_energy_progress_at"] = published.isoformat()
    estimate = min(target, delivered) * efficiency
    complete = delivered >= target
    if not complete and relay["state"] == "on":
        last_progress = _parse_entity_timestamp(session["last_energy_progress_at"], "last_energy_progress_at")
        stalled_since = max(relay["last_changed"], last_progress)
        if (now - stalled_since).total_seconds() > measurements["meter_stall_seconds"]:
            return _blocked(base, storage, before, record, "recurring_meter_stopped", notice=True)
        if start_deadline:
            start_deadline = min(start_deadline, stalled_since + timedelta(seconds=measurements["meter_stall_seconds"]))

    if reconcile:
        if not record["idle_proof"] or not start_deadline or read(settings["relay_entity"]) != relay:
            return _blocked(base, storage, before, before, before["invalid"])
        if current_manual_consent(base, now) != consent or read(settings["permission_entity"]) != permission or read(config["energy_entity"]) != raw_meter:
            return _blocked(base, None, None, None, "recurring_measurement_invalid")
        _archive_record(storage, before, "batch", published=published.isoformat(), total=total)
        record["notice_sent"] = False
    if empty_start:
        if current_manual_consent(base, now) != consent or any(read(entity) != sample for entity, sample in observed.items()):
            return _blocked(base, None, None, None, "recurring_measurement_invalid")
        _archive_record(storage, before, "start", **empty_start)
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
        "start_deadline": start_deadline.isoformat() if start_deadline else None,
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


def resolve_manual_metered_session(base, settings, now, *, clock=None):
    """Fail closed without clearing a standing preference on evidence faults."""
    try:
        observed = {}
        now = now.astimezone(timezone.utc)
        try:
            return _resolve(base, settings, now, observed)
        except _ConcurrentReading as update:
            # Repeat the entire check once under the session lock, before any
            # write. All observations, including the new sample, must still
            # match. Never advance an explicit observation time.
            updated, limit = update.args
            checked = clock() if clock else now
            if not now < updated <= checked <= now + timedelta(seconds=limit):
                return _blocked(base, None, None, None, "recurring_measurement_invalid")
            return _resolve(base, settings, checked.astimezone(timezone.utc), observed)
    except Exception as error:
        revoke_manual_consent(base, temporary_only=True)
        if isinstance(error, ValueError) and str(error).startswith("recurring_"):
            return {"status": "blocked", "reason": str(error)}
        return {"status": "blocked", "reason": "recurring_evidence_invalid"}
