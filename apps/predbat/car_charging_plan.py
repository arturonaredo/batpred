"""Native EV/battery scheduling with isolated preview and separately gated execution.

The solver makes coupled EV/battery decisions, then a fresh native Prediction
replays them. Shadow never changes executable controls. Explicit apply stages a
candidate for the native executor; staging alone cannot energise an EV or inverter.
"""

from car_charging_config import minimum_off_minutes, read_car_charging_config

from copy import copy, deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from types import SimpleNamespace

from const import PREDICT_STEP, PREDBAT_MAX_CARS
from prediction import Prediction

GENERATED_REFERENCE_MAX_SCHEDULES = 4
GENERATED_REFERENCE_CONTINUOUS_SCHEDULES = 2
JOINT_COST_SEARCH_SCOPE = "best_accepted_among_configured_beam_512_and_bounded_continuous_candidates_" "generated_reference_schedule_cap_{}_not_global_optimum".format(GENERATED_REFERENCE_MAX_SCHEDULES)


class UnsupportedCarPlanning(ValueError):
    """A native configuration cannot be represented by this single-EV prototype."""


def _number(value, name, minimum=0, maximum=None):
    """Reject coercion, booleans and non-finite configuration/forecast values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):
        raise ValueError("Invalid EV/battery numeric field: " + name)
    return float(value)


def _aware(value, name):
    """Require an offset-aware timestamp and reject anything naive; never guess a timezone."""
    if not isinstance(value, datetime):
        raise ValueError("EV-site timestamp required: " + name)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("EV-site timestamp needs an offset: " + name)
    return value.astimezone(timezone.utc)


def _parse_entity_timestamp(value, name):
    """Parse an offset-aware ISO 8601 timestamp from HA; never guess a timezone or next day."""
    if not isinstance(value, str):
        raise ValueError("EV-site entity timestamp required: " + name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Invalid EV/battery entity timestamp: " + name) from None
    return _aware(parsed, name)


def _read_entity_state(base, entity_id):
    """Return the raw HA state payload via get_state_wrapper with no refresh.

    Uses the standard HA shape ``{state, attributes, last_changed, last_updated}``
    with ``refresh=False`` so no HA service is ever called. Returns ``None`` when
    the interface, the entity or the cache is unavailable. Never invokes a
    hardware poll or a cache writer.
    """
    if not entity_id or not isinstance(entity_id, str):
        return None
    try:
        payload = base.get_state_wrapper(entity_id=entity_id, raw=True, refresh=False)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    state = payload.get("state")
    last_changed = payload.get("last_changed")
    last_updated = payload.get("last_updated")
    if state is None or last_changed is None or last_updated is None:
        return None
    try:
        last_changed_aware = _parse_entity_timestamp(last_changed, "last_changed") if isinstance(last_changed, str) else _aware(last_changed, "last_changed")
        last_updated_aware = _parse_entity_timestamp(last_updated, "last_updated") if isinstance(last_updated, str) else _aware(last_updated, "last_updated")
    except ValueError:
        return None
    transition = payload.get("value_last_changed")
    try:
        transition = _parse_entity_timestamp(transition, "value_last_changed") if isinstance(transition, str) else _aware(transition, "value_last_changed")
        if transition > last_changed_aware:
            transition = last_changed_aware
    except ValueError:
        transition = last_changed_aware
    return {
        "state": state,
        "last_changed": last_changed_aware,
        "last_updated": last_updated_aware,
        "value_last_changed": transition,
        "value_history": deepcopy(payload.get("value_history")),
        "attributes": deepcopy(payload.get("attributes", {})),
    }


def _parse_soc_raw(state, unit, capacity_kwh):
    """Parse an EV SoC raw value honouring the explicit unit and capacity.

    Returns ``None`` when the value is invalid (bool, non-finite, unknown string,
    NaN). When the unit is ``%``, the value is multiplied by the capacity.
    Numeric strings are parsed exactly once; anything else is rejected so an
    invalid reading is never clamped into an apparently valid kWh.
    """
    if unit not in ("kWh", "%"):
        raise ValueError("soc_entity_unit must be 'kWh' or '%'")
    if isinstance(state, bool):
        return None
    if isinstance(state, (int, float)):
        value = float(state)
    elif isinstance(state, str):
        try:
            value = float(state)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(value):
        return None
    if unit == "%":
        return value * capacity_kwh / 100.0
    return value


def _observation_clock():
    """Read wall time, never replace an entity's actual observation timestamp."""
    return datetime.now(timezone.utc)


def _ev_charging_priority(base):
    """Resolve a literal priority or a cached HA dropdown without refreshing devices."""
    settings = read_car_charging_config(base)
    priority = settings.get("ev_charging_priority", "cost") if isinstance(settings, dict) else None
    if isinstance(priority, str) and priority.startswith(("input_select.", "select.")):
        observed = _read_entity_state(base, priority)
        return observed["state"] if observed else None
    return priority


def _options(base):
    """Read a dated expected session and entity-driven evidence without treating them as permission to switch."""
    settings = read_car_charging_config(base)
    if settings is None or settings == {}:
        return None
    if not isinstance(settings, dict):
        raise ValueError("Car planning inputs must be a mapping")
    allowed = {
        "mode",
        "session",
        "load_port_limit_w",
        "ev_pause_percent",
        "ev_restart_percent",
        "min_off_minutes",
        "beam_width",
        "terminal_min_percent",
        "soc_max_age_minutes",
        "relay_entity",
        "connection_entity",
        "permission_entity",
        "soc_entity",
        "soc_entity_unit",
        "connection_entity_states",
        "connection_warning_states",
        "vehicle_state_validity",
        "import_limit_w",
        "control_model",
        "allow_stale_shadow_soc",
        "apply_verified",
        "ev_executor_lease_verified",
        "connection_observed_at_entity",
        "soc_observed_at_entity",
        "grid_charge_support",
        "confirmed_session",
        "execution_authorised",
        "connection_error_acknowledgement",
        "ev_charging_priority",
        "battery_min_window_minutes",
        "self_consumption_first",
        "household_fallback",
        "household_economic_fallback",
        "power_readiness",
        "home_entity",
        "ev_partial_target_authorised",
        "recurring_session",
        "breaker_witness",
    }
    if set(settings) - allowed:
        raise ValueError("Unknown car planning input")
    mode = settings.get("mode", "off")
    if mode == "off":
        return None
    if mode not in ("shadow", "apply"):
        raise ValueError("car_charging_plan_mode must be off, shadow or apply")
    from car_charging_config import measurement_policy

    measurement_policy(base)
    control_model = settings.get("control_model", "native")
    if control_model not in ("native", "deye_tou", "deye_solarman"):
        raise ValueError("Unsupported EV/battery control model")
    ev_priority = _ev_charging_priority(base)
    if ev_priority not in ("cost", "asap", "now", "solar"):
        raise ValueError("EV charging priority must be cost, asap, now or solar")
    from battery_window import selected_window_minutes, planning_window

    battery_min_window = selected_window_minutes(base)
    if ev_priority in ("asap", "now", "solar") and (control_model != "deye_solarman" or not settings.get("grid_charge_support")):
        raise ValueError("ASAP, NOW and SOLAR charging require shared grid-support controls")
    self_consumption_first = settings.get("self_consumption_first", False)
    if type(self_consumption_first) is not bool:
        raise ValueError("self_consumption_first must be boolean")
    if self_consumption_first and (control_model != "deye_solarman" or not settings.get("grid_charge_support")):
        raise ValueError("Self-consumption preference requires shared grid-support controls")
    if type(settings.get("allow_stale_shadow_soc", False)) is not bool:
        raise ValueError("allow_stale_shadow_soc must be boolean")
    if type(settings.get("apply_verified", False)) is not bool:
        raise ValueError("apply_verified must be boolean")
    if type(settings.get("ev_executor_lease_verified", False)) is not bool:
        raise ValueError("ev_executor_lease_verified must be boolean")
    if type(settings.get("execution_authorised", False)) is not bool:
        raise ValueError("execution_authorised must be boolean")
    for name in ("household_fallback", "household_economic_fallback", "ev_partial_target_authorised"):
        if type(settings.get(name, False)) is not bool:
            raise ValueError("EV routing and partial authorisation must be boolean")
    if settings.get("household_economic_fallback") and not settings.get("household_fallback"):
        raise ValueError("Household economic fallback requires household handback opt-in")
    if settings.get("home_entity") is not None and (not isinstance(settings["home_entity"], str) or not settings["home_entity"].startswith("device_tracker.")):
        raise ValueError("home_entity must be a vehicle device tracker")
    if mode == "apply" and (control_model not in ("deye_tou", "deye_solarman") or settings.get("allow_stale_shadow_soc", False)):
        raise ValueError("Apply requires supported real controls and cannot use stale SOC assumptions")
    for name in ("connection_observed_at_entity", "soc_observed_at_entity"):
        if settings.get(name) is not None and (not isinstance(settings[name], str) or not settings[name]):
            raise ValueError("Observation timestamp entities must be non-empty strings")
    _number(base.soc_max, "soc_max", 0.001)
    _number(base.reserve, "reserve", 0, base.soc_max)
    from car_charging_recurring import recurring_enabled, resolve_recurring_session

    recurring = None
    recurring_config = settings.get("recurring_session")
    manual_metered = isinstance(recurring_config, dict) and recurring_config.get("manual_metered") is True
    if recurring_enabled(settings):
        if "session" in settings or "confirmed_session" in settings:
            raise ValueError("Recurring and dated sessions are mutually exclusive")
        recurring = resolve_recurring_session(base, settings)
        if recurring["status"] != "ready":
            raise ValueError("Recurring session is unavailable: " + recurring["reason"])
        settings = {**settings, "session": recurring["session"]}
    session = settings.get("session")
    if not isinstance(session, dict) or set(session) != {"available_from", "departure", "soc_kwh", "soc_observed_at"}:
        raise ValueError("A complete dated car_charging_session is required")
    now = base.now_utc.astimezone(timezone.utc)
    relay_entity = settings.get("relay_entity")
    soc_entity = settings.get("soc_entity")
    soc_entity_unit = settings.get("soc_entity_unit", "kWh")
    connection_entity = settings.get("connection_entity")
    permission_entity = settings.get("permission_entity")
    from car_charging_observation import vehicle_policy

    connection_entity_states, _, _ = vehicle_policy(settings, base.args)
    if relay_entity is not None and (not isinstance(relay_entity, str) or not relay_entity):
        raise ValueError("relay_entity must be a non-empty string")
    if soc_entity is not None and (not isinstance(soc_entity, str) or not soc_entity):
        raise ValueError("soc_entity must be a non-empty string")
    if connection_entity is not None and (not isinstance(connection_entity, str) or not connection_entity):
        raise ValueError("connection_entity must be a non-empty string")
    if permission_entity is not None and (not isinstance(permission_entity, str) or not permission_entity):
        raise ValueError("permission_entity must be a non-empty string")
    if connection_entity_states is not None:
        if not isinstance(connection_entity_states, (list, tuple)) or not connection_entity_states or not all(isinstance(item, str) for item in connection_entity_states):
            raise ValueError("connection_entity_states must be a non-empty list of strings")
    if not isinstance(soc_entity_unit, str) or soc_entity_unit not in ("kWh", "%"):
        raise ValueError("soc_entity_unit must be 'kWh' or '%'")
    # Live EV SoC retrieval: a configured soc_entity MUST be honoured. A fresh
    # entity observation replaces the dated session value before the dated
    # observation's age check, so a live reading is never invalidated by a
    # stale dated session. A configured but unavailable/invalid entity is a
    # blocker, not a fallback. The explicit per-car manual SoC target
    # (car_charging_manual_soc_kwh) overrides the live entity so a deliberate
    # user setting is never silently replaced.
    relay_payload = _read_entity_state(base, relay_entity) if relay_entity else None
    # The explicitly opted-in AC-counter route must not read vehicle SoC at all.
    # Its session-relative estimate is supplied by the recurring resolver below.
    soc_payload = _read_entity_state(base, soc_entity) if soc_entity and not manual_metered else None
    connection_payload = _read_entity_state(base, connection_entity) if connection_entity else None
    permission_payload = _read_entity_state(base, permission_entity) if permission_entity else None
    # Predbat's forecast reference is floored to five minutes. A real observation
    # later in that block is NOT future-dated. Read the observation clock after
    # the cached states so a concurrent HA update is compared with current time.
    observed_now = _aware(_observation_clock(), "observation_clock")
    requested_priority = ev_priority
    if control_model == "deye_solarman" and settings.get("grid_charge_support"):
        from power_readiness import readiness_ev_priority

        ev_priority = readiness_ev_priority(base, requested_priority, mode, observed_now)
    initial_window_mode, initial_window_remaining = planning_window(base, now, observed_now, battery_min_window)
    manual_target_active = bool(getattr(base, "car_charging_manual_soc", None) and base.car_charging_manual_soc and base.car_charging_manual_soc[0])
    manual_target_kwh = None
    if manual_target_active:
        try:
            manual_target_kwh = float(base.car_charging_soc[0])
        except (TypeError, ValueError, IndexError):
            manual_target_kwh = None
    ev_soc = None
    ev_soc_source = None
    stale_soc = None
    soc_observed_at = None
    soc_age_minutes = None
    entity_blockers = []
    support_w = 0.0
    support = settings.get("grid_charge_support")
    if support is not None:
        if control_model != "deye_solarman" or not isinstance(support, dict) or set(support) != {"enabled_entity", "limit_entity"}:
            raise ValueError("Grid charge support requires explicit cached entities and shared controls")
        if any(not isinstance(value, str) or not value for value in support.values()):
            raise ValueError("Grid charge support entities must be non-empty strings")
        enabled = _read_entity_state(base, support["enabled_entity"])
        limit = _read_entity_state(base, support["limit_entity"])
        try:
            if enabled is None or enabled["state"] != "on" or limit is None or isinstance(limit["state"], bool):
                raise ValueError("Grid support unavailable")
            support_w = _number(float(limit["state"]), "grid_charge_support_w", 1, _number(settings.get("import_limit_w", getattr(base, "import_limit", 0)), "import_limit_w", 1))
            if enabled["last_updated"] > observed_now or limit["last_updated"] > observed_now:
                raise ValueError("Future grid support observation")
        except (TypeError, ValueError):
            support_w = 0.0
            entity_blockers.append("grid_charge_support_unavailable")
    confirmed_observation = recurring["observation"] if recurring else None
    if settings.get("confirmed_session") is not None:
        from car_charging_observation import confirmed_session_observation

        if control_model != "deye_solarman" or manual_target_active:
            raise ValueError("Confirmed session cannot override a manual SOC target")
        confirmed_observation = confirmed_session_observation(base, settings, observed_now)
    if mode == "apply" and not confirmed_observation and (manual_target_active or soc_entity is None):
        # The native manual SOC can advance from prediction; it is not a fresh
        # vehicle observation, even when another vehicle timestamp is recent.
        entity_blockers.append("measured_ev_soc_required")
    if confirmed_observation:
        ev_soc = confirmed_observation.get("planning_soc_kwh", confirmed_observation["ev_soc"])
        ev_soc_source = confirmed_observation["ev_soc_source"]
        soc_observed_at = confirmed_observation["soc_observed_at"]
        soc_age_minutes = confirmed_observation["soc_observation_age_minutes"]
    elif manual_target_kwh is not None:
        ev_soc = _number(manual_target_kwh, "manual_ev_soc", 0, base.car_charging_battery_size[0])
        ev_soc_source = "manual_soc_target"
    elif soc_entity is None:
        # No live entity configured: dated session is the only source.
        observed = _aware(session["soc_observed_at"], "soc_observed_at") if isinstance(session["soc_observed_at"], datetime) else _parse_entity_timestamp(session["soc_observed_at"], "soc_observed_at")
        max_age = _number(settings.get("soc_max_age_minutes", 60), "soc_max_age_minutes", 1, 1440)
        age = (observed_now - observed).total_seconds() / 60
        if age < 0 or age > max_age:
            raise ValueError("EV SoC observation is stale or future-dated")
        ev_soc = _number(session["soc_kwh"], "soc_kwh", 0, base.car_charging_battery_size[0])
        ev_soc_source = "dated_session"
    else:
        # Live entity configured: a fresh observation is the only valid source.
        # The dated session is NOT a fallback; absence, invalid value or stale
        # timestamp all become structured blockers.
        if soc_payload is None:
            entity_blockers.append("soc_entity_unavailable")
        else:
            ev_soc_kwh = _parse_soc_raw(soc_payload["state"], soc_entity_unit, base.car_charging_battery_size[0])
            if ev_soc_kwh is None:
                entity_blockers.append("soc_entity_invalid_value")
            elif ev_soc_kwh < 0 or ev_soc_kwh > base.car_charging_battery_size[0]:
                entity_blockers.append("soc_entity_out_of_bounds")
            else:
                soc_max_age = _number(settings.get("soc_max_age_minutes", 60), "soc_max_age_minutes", 1, 1440)
                observed = soc_payload["last_updated"]
                if mode == "apply":
                    # Unchanged values need not change HA last_updated. Apply
                    # requires the independent field-specific observation time.
                    stamp_payload = _read_entity_state(base, settings.get("soc_observed_at_entity"))
                    if stamp_payload is None:
                        raise ValueError("Apply requires a physical SOC observation timestamp")
                    observed = _parse_entity_timestamp(stamp_payload["state"], "physical_soc_observation")
                    soc_max_age = min(soc_max_age, 3)
                    if soc_payload["last_updated"] > observed_now:
                        entity_blockers.append("soc_entity_timestamp_future")
                soc_age_minutes = (observed_now - observed).total_seconds() / 60
                soc_observed_at = observed.isoformat()
                if soc_age_minutes < 0 or soc_age_minutes > soc_max_age:
                    entity_blockers.append("soc_entity_stale_or_future")
                    if soc_age_minutes > soc_max_age:
                        stale_soc = ev_soc_kwh
                else:
                    ev_soc = ev_soc_kwh
                    ev_soc_source = "entity_cache"
    ev_target_kwh = base.car_charging_limit[0]
    ev_ac_target_kwh = None
    if manual_metered:
        if not confirmed_observation or confirmed_observation.get("ev_soc_is_estimate") is not True or confirmed_observation.get("soc_observed_at") is not None:
            raise ValueError("Manual metered EV planning requires a non-observed AC-derived estimate")
        ev_ac_target_kwh = _number(base.get_arg("car_charging_ac_energy_kwh", 22), "manual_ac_target", 1, 22)
        efficiency = _number(base.car_charging_loss, "ev_efficiency", 0.001, 1)
        ev_target_kwh = ev_ac_target_kwh * efficiency
        if confirmed_observation.get("session_complete") is True:
            ev_target_kwh = ev_soc
        if ev_soc is None or ev_target_kwh < ev_soc - 0.002:
            raise ValueError("Manual metered EV target is behind its AC-derived estimate")
    arrival = _aware(session["available_from"], "available_from") if isinstance(session["available_from"], datetime) else _parse_entity_timestamp(session["available_from"], "available_from")
    departure = _aware(session["departure"], "departure") if isinstance(session["departure"], datetime) else _parse_entity_timestamp(session["departure"], "departure")
    if arrival >= departure or (departure - now).total_seconds() > base.forecast_minutes * 60:
        raise ValueError("Expected EV session is outside the forecast/departure window")
    start_offset = max(math.ceil((arrival - now).total_seconds() / (60 * PREDICT_STEP)) * PREDICT_STEP, 0)
    end_offset = max(0, math.floor((departure - now).total_seconds() / (60 * PREDICT_STEP)) * PREDICT_STEP)
    pause = _number(settings.get("ev_pause_percent", 15), "ev_pause_percent", 0, 100)
    restart = _number(settings.get("ev_restart_percent", 25), "ev_restart_percent", pause, 100)
    off_minutes = minimum_off_minutes(settings)
    beam = _number(settings.get("beam_width", 128), "beam_width", 8, 512)
    if beam != int(beam):
        raise ValueError("Beam width must be an integer")
    # Relay-driven initial state: only the relay entity defines the physical
    # switch state. The state value ('on'/'off') is read explicitly so an 'off'
    # can never masquerade as 'on'. The relay's last_changed defines the
    # elapsed off time; rounding DOWN means the cooldown remaining is never
    # shortened below the configured value.
    relay_state = relay_payload["state"] if relay_payload else None
    if relay_state not in (None, "on", "off"):
        raise ValueError("relay_entity state must be 'on' or 'off'")
    relay_last_changed = relay_payload["last_changed"] if relay_payload else None
    if relay_last_changed is not None:
        elapsed_seconds = (observed_now - relay_last_changed).total_seconds()
        if elapsed_seconds < 0:
            entity_blockers.append("relay_timestamp_future")
            elapsed_minutes_floor = 0
        else:
            elapsed_minutes_floor = int(elapsed_seconds // 60)
    else:
        elapsed_minutes_floor = None
    if relay_entity and relay_payload is None:
        entity_blockers.append("relay_entity_unavailable")
    initially_on = relay_state == "on"
    # The solver wants elapsed OFF time, NOT remaining cooldown. A currently ON
    # relay stays initially ON regardless of how recently it was energised.
    initial_off_minutes = 0 if initially_on else min(elapsed_minutes_floor, int(off_minutes)) if elapsed_minutes_floor is not None else int(off_minutes)
    # Connection entity is informational only. It carries the raw physical
    # plug-state string, interpreted through configuration, with freshness
    # uncertain; we surface the observation in the report but never gate
    # the relay-driven model on it.
    connection_state_observed = connection_payload["state"] if connection_payload else None
    connection_in_allowlist = None
    if connection_state_observed is not None and connection_entity_states is not None:
        connection_in_allowlist = connection_state_observed in connection_entity_states
    # Permission entity: exact 'on' means the user has explicitly permitted
    # the schedule. Missing observation is reported as not_permitted rather
    # than assumed ready.
    permission_state = permission_payload["state"] if permission_payload else None
    permission_granted = permission_state == "on"
    permission_observed = permission_state is not None
    return {
        "mode": mode,
        "settings": deepcopy(settings) if mode == "apply" else None,
        "arrival": start_offset,
        "control_model": control_model,
        "grid_charge_support_w": support_w,
        "ev_charging_priority": ev_priority,
        "requested_ev_charging_priority": requested_priority,
        "readiness_now_override": ev_priority != requested_priority,
        "battery_min_window_minutes": battery_min_window,
        "initial_window_mode": initial_window_mode,
        "initial_window_remaining_minutes": initial_window_remaining,
        "self_consumption_first": self_consumption_first,
        "deadline": end_offset,
        "departure_passed": departure <= observed_now,
        "ready_at": recurring.get("ready_at") if recurring else None,
        "deadline_grace_active": bool(recurring and recurring.get("ready_at") and recurring["ready_at"] != session["departure"]),
        "house_only": mode == "apply" and departure <= observed_now,
        "planning_reference_at": now.isoformat(),
        "observations_checked_at": observed_now.isoformat(),
        "planning_alignment_seconds": (observed_now - now).total_seconds(),
        "ev_soc": ev_soc,
        "ev_soc_source": ev_soc_source,
        "ev_target_kwh": ev_target_kwh,
        "ev_ac_target_kwh": ev_ac_target_kwh,
        "manual_metered": manual_metered,
        "stale_soc": stale_soc,
        "allow_stale_shadow_soc": settings.get("allow_stale_shadow_soc", False),
        "soc_observed_at": soc_observed_at,
        "soc_observation_age_minutes": soc_age_minutes,
        "confirmed_observation": confirmed_observation,
        "recurring_evidence": {key: recurring[key] for key in ("identity", "session", "latest_deadline")} if recurring else None,
        "load_cap": _number(settings.get("load_port_limit_w"), "load_port_limit_w", 1) / 1000,
        "import_limit_w": _number(settings.get("import_limit_w", getattr(base, "import_limit", 0)), "import_limit_w", 1),
        "pause": pause,
        "restart": restart,
        "off_minutes": int(off_minutes),
        "beam": int(beam),
        "terminal_min": _number(settings.get("terminal_min_percent", base.reserve / base.soc_max * 100), "terminal_min_percent", 0, 100) * base.soc_max / 100,
        "initially_on": initially_on,
        "initial_off_minutes": initial_off_minutes,
        "entity_config": {
            "relay_entity": relay_entity,
            "soc_entity": soc_entity,
            "soc_entity_unit": soc_entity_unit,
            "connection_entity": connection_entity,
            "connection_entity_states": connection_entity_states,
            "permission_entity": permission_entity,
        },
        "entity_observations": {
            "relay_state": relay_state,
            "connection_state_observed": connection_state_observed,
            "connection_in_allowlist": connection_in_allowlist,
            "permission_observed": permission_observed,
            "permission_granted": permission_granted,
        },
        "elapsed_minutes_since_relay_change": elapsed_minutes_floor,
        "entity_blockers": entity_blockers,
    }


def _collect_blockers(base, options):
    """Collect every independent reason the shadow planner cannot run, never first-reason stop."""
    blockers = []
    if options and options["mode"] == "apply":
        from car_charging_execute import native_charger_control_conflict

        if native_charger_control_conflict(base):
            blockers.append("native_charger_control_unsupported")
    if base.num_cars != 1 or base.num_inverters != 1:
        blockers.append("multi_topology")
    if base.iboost_enable:
        blockers.append("iboost_unsupported")
    if not base.car_energy_reported_load:
        blockers.append("load_not_reported")
    template_model = options and options["control_model"] == "deye_solarman"
    if not base.set_charge_window or (not template_model and not base.set_charge_freeze) or base.set_charge_freeze_only or base.set_charge_low_power:
        blockers.append("freeze_required")
    if template_model:
        from inverter_service_control import validate_template

        inverters = getattr(base, "inverters", None)
        if not isinstance(inverters, list) or len(inverters) != 1:
            blockers.append("single_template_inverter_required")
        else:
            try:
                validate_template(inverters[0])
            except (ValueError, TypeError, KeyError, AttributeError):
                blockers.append("template_contract_invalid")
        if base.export_limit != 0 or not base.set_discharge_during_charge:
            blockers.append("template_dispatch_model_mismatch")
        if base.args.get("charge_freeze_service") not in (None, "", []):
            # The native target-equals-current branch can call this even without
            # an explicit freeze. The narrow template must not acquire that writer.
            blockers.append("template_freeze_service_unsupported")
    if not base.car_charging_from_battery:
        blockers.append("ev_from_battery_required")
    if getattr(base, "manual_charge_times", None):
        blockers.append("manual_charge_times")
    if getattr(base, "manual_demand_times", None):
        blockers.append("manual_demand_times")
    if getattr(base, "manual_export_times", None):
        blockers.append("manual_export_times")
    if getattr(base, "manual_freeze_charge_times", None):
        blockers.append("manual_freeze_charge_times")
    if getattr(base, "manual_freeze_export_times", None):
        blockers.append("manual_freeze_export_times")
    if getattr(base, "all_active_keep_max", None):
        blockers.append("active_keep_ceiling")
    if getattr(base, "io_adjusted", None):
        blockers.append("io_adjusted")
    if type(base.forecast_minutes) is not int or not 0 < base.forecast_minutes <= 2880 or base.forecast_minutes % PREDICT_STEP:
        blockers.append("forecast_window")
    # Entity evidence blockers from the live observation stage. Manual event
    # overrides, missing freeze gates, and stale or absent entity observations
    # all share the same first-class blocker treatment.
    blockers.extend(options.get("entity_blockers", []) if options else [])
    return blockers


def _forecast_inputs(base, options):
    """Require a complete series; never fill missing load/PV with zero."""
    _number(options["import_limit_w"], "import_limit_w", 1)
    _number(base.soc_max, "soc_max", 0.001)
    _number(base.soc_kw, "soc_kw", base.reserve, base.soc_max)
    _number(base.car_charging_limit[0], "car_charging_limit", 0, base.car_charging_battery_size[0])
    _number(base.car_charging_rate[0], "car_charging_rate", 0.001)
    for name in ("inverter_loss", "battery_loss", "battery_loss_discharge", "car_charging_loss"):
        _number(getattr(base, name), name, 0.001, 1)
    for name in ("inverter_limit", "battery_rate_max_charge", "battery_rate_max_charge_dc", "battery_rate_max_discharge", "export_limit", "battery_rate_max_scaling", "battery_rate_max_scaling_discharge"):
        _number(getattr(base, name), name)
    if options["pause"] < base.reserve / base.soc_max * 100:
        raise ValueError("EV pause threshold must not be below the domestic reserve")
    for offset in range(0, base.forecast_minutes, PREDICT_STEP):
        for name in ("load_minutes_step", "load_minutes_step10", "pv_forecast_minute_step", "pv_forecast_minute10_step"):
            _number(getattr(base, name).get(offset), name)
        for minute in range(base.minutes_now + offset, base.minutes_now + offset + PREDICT_STEP):
            for name in ("rate_import", "rate_export"):
                _number(getattr(base, name).get(minute), name, -1000000, 1000000)
            _number(base.all_active_keep.get(minute, 0), "domestic_manual_floor", 0, 100)


def build_native_slots(base, options):
    """Build complete native forecast slots without asking the solver for a feasible plan."""
    from car_charging_solver import Slot

    slots = []
    conservative = options.get("forecast_basis") == "envelope"
    for index, minute in enumerate(range(0, base.forecast_minutes, PREDICT_STEP)):
        absolute = base.minutes_now + minute
        import_rate = sum(base.rate_import[m] for m in range(absolute, absolute + PREDICT_STEP)) / PREDICT_STEP
        export_rate = sum(base.rate_export[m] for m in range(absolute, absolute + PREDICT_STEP)) / PREDICT_STEP
        pv_step = min(base.pv_forecast_minute_step[minute], base.pv_forecast_minute10_step[minute]) if conservative else base.pv_forecast_minute_step[minute]
        load_step = max(base.load_minutes_step[minute], base.load_minutes_step10[minute]) if conservative else base.load_minutes_step[minute]
        pv_ac = pv_step * (base.inverter_loss if base.inverter_hybrid else 1)
        if not base.inverter_hybrid and base.pv_ac_limit > 0:
            pv_ac = min(pv_ac, base.pv_ac_limit * PREDICT_STEP)
        floor_percent = max(base.all_active_keep.get(m, 0) for m in range(absolute, absolute + PREDICT_STEP))
        slots.append(Slot(index, minute, PREDICT_STEP, load_step, pv_ac, import_rate, export_rate, floor_percent * base.soc_max / 100))
    return slots


def _forecast_efficiency(base, options):
    """Scale useful EV gain only; reserve nominal AC in every grid and battery check."""
    nominal = base.car_charging_rate[0]
    forecast = (options.get("confirmed_observation") or {}).get("forecast_ac_kw", nominal)
    return base.car_charging_loss if forecast == nominal else base.car_charging_loss * forecast / nominal


def needs_now_start_window(base, options):
    """Keep a full step for a new metered NOW start unless the request fits in one step."""
    if not options.get("manual_metered") or options.get("house_only") or options["initially_on"]:
        return False
    if options["ev_charging_priority"] != "now" or options["requested_ev_charging_priority"] != "now":
        return False
    # A partial search lowers the model limit. Only the original metered
    # request can establish that this really is the last fraction of a step.
    step_kwh = base.car_charging_rate[0] * _forecast_efficiency(base, options) * PREDICT_STEP / 60
    return options["ev_target_kwh"] - options["ev_soc"] > step_kwh + 1e-9


def manual_price_stop(base, options, start, end):
    """Return the first unavailable or over-budget minute of a manual COST request."""
    if not options.get("manual_metered") or options.get("requested_ev_charging_priority", options.get("ev_charging_priority")) != "cost":
        return end
    prices = getattr(base, "car_charging_plan_max_price", [0])
    limit = _number(prices[0], "manual_max_price", 0)
    if not limit:
        return end
    for minute in range(start, end):
        rate = base.rate_import.get(minute)
        if isinstance(rate, bool) or not isinstance(rate, (float, int)) or not math.isfinite(rate) or rate > limit:
            return minute
    return end


def build_candidate(base, options):
    """Search coupled fixed-rate EV and battery decisions using native forecast inputs."""
    from car_charging_solver import BatteryConfig, EVConfig, PlannerConfig, SiteConfig, plan

    slots = build_native_slots(base, options)
    conservative = options.get("forecast_basis") == "envelope"
    battery = BatteryConfig(
        capacity_kwh=base.soc_max,
        initial_kwh=base.soc_kw,
        reserve_kwh=base.reserve,
        max_charge_kw=min(base.battery_rate_max_charge, base.inverter_limit) * 60 * base.battery_rate_max_scaling / base.inverter_loss * (min(base.charge_scaling10, 1) if conservative else 1),
        max_discharge_kw=min(base.battery_rate_max_discharge, base.inverter_limit) * 60 * base.battery_rate_max_scaling_discharge * base.inverter_loss,
        charge_efficiency=base.battery_loss * base.inverter_loss,
        discharge_efficiency=base.battery_loss_discharge * base.inverter_loss,
        end_min_kwh=max(options["terminal_min"], base.reserve),
        cycle_cost_per_kwh=_number(base.metric_battery_cycle, "metric_battery_cycle"),
        terminal_value_per_kwh=_number(base.battery_value_rate(base.minutes_now + base.forecast_minutes) * base.metric_battery_value_scaling, "terminal_value"),
    )
    # The current step is already partly spent when the inverter settles.
    # Require the following ON step too, subject to all ordinary solver limits.
    start_window = needs_now_start_window(base, options)
    window_fits = min(base.forecast_minutes, options["deadline"]) >= 2 * PREDICT_STEP
    ev = EVConfig(
        battery_kwh=base.car_charging_battery_size[0],
        start_soc_kwh=options["ev_soc"],
        stop_soc_kwh=options["ev_soc"] if options.get("house_only") else base.car_charging_limit[0],
        rate_kw=base.car_charging_rate[0],
        efficiency=_forecast_efficiency(base, options),
        deadline_min=options["deadline"],
        availability=tuple(
            s.index
            for s in slots
            if (not start_window or window_fits)
            and options["arrival"] <= s.start_min
            and s.start_min + s.duration_min <= options["deadline"]
            and manual_price_stop(base, options, base.minutes_now + s.start_min, base.minutes_now + s.start_min + s.duration_min) == base.minutes_now + s.start_min + s.duration_min
            and (options.get("ev_charging_priority") != "solar" or _solar_surplus_kwh(base, s.start_min) >= base.car_charging_rate[0] * PREDICT_STEP / 60 - 1e-9)
        ),
        pause_battery_percent=options["pause"],
        restart_battery_percent=options["restart"],
        min_off_minutes=options["off_minutes"],
        initially_on=options["initially_on"],
        initial_off_minutes=options["initial_off_minutes"],
    )
    support_w = _number(options.get("grid_charge_support_w", 0), "grid_charge_support_w", 0, options["import_limit_w"])
    if support_w and (options.get("mode") not in ("shadow", "apply") or options["control_model"] != "deye_solarman"):
        raise ValueError("Grid charge support requires the shared control model")
    initial_run = options.get("ev_initial_run_minutes", 0)
    initial_priority = options.get("ev_charging_priority")
    initial_run_allowed = initial_priority == "now" or (initial_priority == "asap" and options.get("initially_on"))
    if initial_run and (not support_w or not initial_run_allowed or options.get("house_only")):
        raise ValueError("An immediate EV prefix requires NOW priority or an active ASAP session with shared grid support")
    if start_window and window_fits and type(initial_run) is int and initial_run in (0, PREDICT_STEP):
        initial_run = 2 * PREDICT_STEP
    block = options.get("ev_continuous_block")
    if block is not None:
        from dataclasses import replace

        if not support_w or len(block) != 2 or any(type(value) is not int or value % PREDICT_STEP for value in block) or not options["arrival"] <= block[0] < block[1] <= options["deadline"]:
            raise ValueError("Invalid shadow continuous EV block")
        ev = replace(ev, availability=tuple(index for index in ev.availability if block[0] <= slots[index].start_min < block[1]))
    site = SiteConfig(options["import_limit_w"] / 1000, base.export_limit * 60, options["load_cap"], support_w / 1000 if support_w else None)
    modes = ("demand",) if options.get("domestic_demand_baseline") else ("demand", "charge") if options["control_model"] == "deye_solarman" else ("demand", "hold", "charge")
    result = plan(
        slots,
        ev,
        battery,
        site,
        PlannerConfig(
            beam_width=options["beam"],
            allow_limited_discharge=options["control_model"] == "deye_tou",
            allowed_battery_modes=modes,
            economic_diversity=options.get("mode") == "shadow" and options["control_model"] == "deye_solarman" and options.get("economic_diversity", True),
            initial_battery_mode="demand" if options.get("initial_demand_only") else None,
            require_ev_start=options.get("ev_charging_priority") == "now" and not options.get("house_only") and options["ev_soc"] < base.car_charging_limit[0] - 0.002,
            solar_ev_only=options.get("ev_charging_priority") == "solar",
            battery_min_window_minutes=options.get("battery_min_window_minutes", 5),
            initial_window_mode=options.get("initial_window_mode"),
            initial_window_remaining_minutes=options.get("initial_window_remaining_minutes", 0),
            ev_initial_run_minutes=initial_run,
        ),
    )
    if result.actions:
        from power_readiness import prepare_candidate

        result = prepare_candidate(base, options, result, slots)
    return result, slots


def _validate_candidate_modes(options, result):
    """Reject unsupported solver actions before replay/staging, never reinterpret a hold as demand."""
    if options["control_model"] == "deye_solarman":
        if any(action.battery_mode not in ("demand", "charge") or getattr(action, "discharge_limit_kw", None) is not None for action in result.actions):
            raise UnsupportedCarPlanning("unsupported_template_candidate_controls")


def _native_windows(base, result, slots):
    """Translate modes to native charge/freeze windows without altering executable lists."""
    if len(result.actions) != len(slots) or any(action.slot_index != slot.index for action, slot in zip(result.actions, slots)):
        raise ValueError("EV candidate must contain one action for every native forecast step")
    ev_windows = []
    charge_windows = []
    limits = []
    for action, slot in zip(result.actions, slots):
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        if action.ev_action == "on":
            energy = base.car_charging_rate[0] * slot.duration_min / 60
            ev_windows.append({"start": start, "end": end, "kwh": energy, "average": slot.import_price, "cost": energy * slot.import_price, "octopus": False})
        if action.battery_mode in ("charge", "hold"):
            target = base.soc_max if action.battery_mode == "charge" else base.reserve
            # A combined display window must never inherit the first slot's tariff
            # label when later slots cross into a different import-price band.
            # Adjacent equal-mode segments remain continuous native control; this
            # boundary is for local intent/economics, not an OFF/ON transition.
            if charge_windows and charge_windows[-1]["end"] == start and limits[-1] == target and charge_windows[-1]["average"] == slot.import_price:
                charge_windows[-1]["end"] = end
            else:
                charge_windows.append({"start": start, "end": end, "average": slot.import_price})
                limits.append(target)
    return ev_windows, charge_windows, limits


def _solver_charge_run_limits(base, result, slots):
    """Map each native charge segment to a guarded integer ceiling from its solver SOC trace."""
    actions = getattr(result, "actions", None)
    trace = getattr(result, "battery_soc_trace", None)
    if not isinstance(actions, (tuple, list)) or not actions:
        return []
    charge_indices = [index for index, action in enumerate(actions) if getattr(action, "battery_mode", None) == "charge"]
    if not charge_indices:
        return []
    if not isinstance(trace, (tuple, list)) or len(trace) != len(actions) + 1 or len(slots) != len(actions):
        raise ValueError("Invalid solver battery SOC trajectory for charge ceiling")
    capacity = _number(base.soc_max, "charge_ceiling_capacity", 0.001)
    soc_trace = [_number(value, "solver_charge_soc", 0, capacity) for value in trace]
    native_windows = _native_windows(base, result, slots)[1]
    limits = []
    for window in native_windows:
        covered = []
        for index, (action, slot) in enumerate(zip(actions, slots)):
            start = base.minutes_now + slot.start_min
            end = start + slot.duration_min
            overlaps = window["start"] < end and window["end"] > start
            if overlaps and not (window["start"] <= start and end <= window["end"]):
                raise ValueError("Native charge ceiling segment is not aligned to solver slots")
            if overlaps:
                covered.append(index)
        if not covered or covered != list(range(covered[0], covered[-1] + 1)):
            raise ValueError("Native charge ceiling segment has an incomplete solver trace")
        modes = {getattr(actions[index], "battery_mode", None) for index in covered}
        if len(modes) != 1 or next(iter(modes)) not in ("charge", "hold"):
            raise ValueError("Native charge ceiling segment mixes unsupported battery modes")
        mode = next(iter(modes))
        if mode == "hold":
            # Hold remains pinned to the existing native reserve target.
            limits.append(_number(base.reserve, "charge_ceiling_hold_target", 0, capacity))
            continue
        for left, right in zip(covered, covered[1:]):
            previous = slots[left]
            current = slots[right]
            if previous.start_min + previous.duration_min != current.start_min:
                raise ValueError("Non-contiguous solver charge SOC segment")
        peak = max(soc_trace[covered[0] : covered[-1] + 2])
        # Keep one percentage point for native rounding/model drift, then
        # round the requested ceiling up. The final target stays tied to this
        # solver trajectory (at most <2 points above it) and remains capped.
        percent = min(100, math.ceil(peak * 100 / capacity + 1.0 - 1e-9))
        limits.append(capacity * percent / 100)
    if len(limits) != len(native_windows):
        raise ValueError("Solver charge ceilings do not match native control segments")
    return limits


def _replay(base, options, result, slots, windows, scenario, *, import_trace=None):
    """Independently check raw native import, reserve and EV hysteresis using a new Prediction."""
    ev_windows, charge_windows, limits = windows
    model = copy(base)
    model.car_charging_soc = [options["ev_soc"]] * PREDBAT_MAX_CARS
    model.car_charging_loss = _forecast_efficiency(base, options)
    model.car_charging_soc_next = [None] * PREDBAT_MAX_CARS
    full_slot_target = options["ev_soc"] + sum(w["kwh"] for w in ev_windows) * base.car_charging_loss + 1
    model.car_charging_limit_model = [full_slot_target] * PREDBAT_MAX_CARS
    model.car_charging_slots = [ev_windows] + [[] for _ in range(PREDBAT_MAX_CARS - 1)]
    model.prediction_kernel_enable = False
    support_w = _number(options.get("grid_charge_support_w", 0), "grid_charge_support_w", 0, options["import_limit_w"])
    if support_w and (options.get("mode") not in ("shadow", "apply") or options["control_model"] != "deye_solarman"):
        raise ValueError("Grid charge support replay requires shared controls")
    model.plan_grid_charge_support_w = support_w
    model.debug_enable = False
    model.metric_standing_charge = 0
    model.import_limit = options["import_limit_w"]
    model.plan_preview_charge_limits = {minute: limit * 100 / base.soc_max for window, limit in zip(charge_windows, limits) for minute in range(window["start"], window["end"], PREDICT_STEP)}
    limited = any(getattr(action, "discharge_limit_kw", None) is not None for action in result.actions)
    if limited:
        from car_charging_replay import replay_discharge_limits

        pred = replay_discharge_limits(model, result, slots, scenario)
    else:
        pred = Prediction(model, base.pv_forecast_minute_step, base.pv_forecast_minute10_step, base.load_minutes_step, base.load_minutes_step10)
        pred.run_prediction(limits, charge_windows, [], [], scenario, end_record=base.forecast_minutes, save="test")
    diagnostic = getattr(pred, "import_limit_diagnostics", None)
    if support_w:
        evidence = getattr(pred, "plan_grid_support_import", None)
        if not isinstance(evidence, dict) or set(evidence) != set(range(0, base.forecast_minutes, PREDICT_STEP)):
            raise ValueError("Incomplete grid support replay evidence")
        peaks = [_number(row[1], "grid_support_peak") for row in evidence.values()]
        if import_trace is not None:
            import_trace.update(evidence)
        diagnostic = {"checked_minutes": len(peaks) * PREDICT_STEP, "peak_w": max(peaks, default=0), "minutes_over": sum(value - options["import_limit_w"] > 1e-6 for value in peaks) * PREDICT_STEP}
    elif not diagnostic or getattr(base, "import_limit", None) != options["import_limit_w"]:
        # Native saved grid
        # power is rounded to 0.001 kW: use its upper rounding bound, not a false
        # exact measurement. When available, the companion raw diagnostic wins.
        powers = list(pred.predict_grid_power.values())
        peak = max((max(0, value * 1000 + 0.5) for value in powers), default=0)
        diagnostic = {"checked_minutes": len(powers) * PREDICT_STEP, "peak_w": peak, "minutes_over": sum(value * 1000 + 0.5 > options["import_limit_w"] for value in powers) * PREDICT_STEP}
    reasons = []
    if not diagnostic or diagnostic["checked_minutes"] != base.forecast_minutes:
        reasons.append("incomplete_native_prediction")
    elif diagnostic["minutes_over"]:
        reasons.append("site_import_exceeded")
    trace = pred.predict_soc
    rounding = getattr(pred, "rounding_bound_kwh", 0)
    reserve_min = min(list(trace.values()) + [pred.final_soc])
    if reserve_min < base.reserve - 0.002:
        reasons.append("domestic_reserve")
    terminal_rounding = rounding if options["terminal_min"] > base.reserve + 0.002 else 0
    if pred.final_soc - terminal_rounding < max(options["terminal_min"], base.reserve) - 0.002:
        reasons.append("terminal_reserve")
    readiness_target_shortfall = 0.0
    readiness_target_checked = False
    readiness_target_achieved = True
    readiness = getattr(result, "power_readiness", {})
    if readiness.get("daily_energy_margin_kwh", 0) > 0:
        for period in readiness.get("periods", []):
            if period.get("daily_energy_margin_status") not in ("published", "published_prefix", "published_horizon"):
                continue
            readiness_target_checked = True
            end_offset = period["end"] - base.minutes_now
            end_soc = pred.final_soc if end_offset == base.forecast_minutes else trace.get(end_offset)
            if end_soc is None:
                reasons.append("readiness_target_replay_incomplete")
                readiness_target_shortfall = max(readiness_target_shortfall, base.soc_max)
                readiness_target_achieved = False
                continue
            # Service shortfall is diagnostic: only the independent electrical,
            # reserve, and EV checks below decide whether a replay is safe.
            target_kwh = max(
                period.get("required_soc_kwh", base.soc_max * period["target_soc_percent"] / 100),
                base.soc_max * period["target_soc_percent"] / 100,
            )
            shortfall = max(0.0, target_kwh - end_soc)
            readiness_target_shortfall = max(readiness_target_shortfall, shortfall)
            if shortfall > max(0.02, rounding):
                readiness_target_achieved = False
    previous_on = options["initially_on"]
    previous_off_minutes = options["initial_off_minutes"]
    off_minutes = previous_off_minutes
    for slot_index, (action, slot) in enumerate(zip(result.actions, slots)):
        on = action.ev_action == "on"
        start_soc = trace[slot.start_min] - (slot_index * 0.00005 if limited else 0)
        end_soc = trace.get(slot.start_min + slot.duration_min, pred.final_soc) - ((slot_index + 1) * 0.00005 if limited else 0)
        if min(start_soc, end_soc) < getattr(slot, "battery_min_kwh", 0) - 0.002:
            reasons.append("domestic_manual_floor")
        if on and min(start_soc, end_soc) <= options["pause"] * base.soc_max / 100 + 0.002:
            reasons.append("ev_pause_threshold")
        if on and not previous_on and start_soc < options["restart"] * base.soc_max / 100 + 0.002:
            reasons.append("ev_restart_threshold")
        if on and (slot.start_min < options["arrival"] or slot.start_min + slot.duration_min > options["deadline"]):
            reasons.append("ev_availability_or_deadline")
        if on and not previous_on and off_minutes < options["off_minutes"]:
            reasons.append("ev_cooldown")
        scenario_load = base.load_minutes_step10 if scenario == 1 else base.load_minutes_step
        load_kw = scenario_load[slot.start_min] * 60 / slot.duration_min + (base.car_charging_rate[0] if on else 0)
        if options.get("load_cap") is not None and load_kw > options["load_cap"] + 1e-9:
            reasons.append("load_port_exceeded")
        if on and options.get("ev_charging_priority") == "solar":
            # PV must cover the full house/EV reservation and the battery cannot
            # discharge. Native domestic PV-charging conversion losses remain in
            # the raw grid/cost trace; solar-only EV is not a whole-site zero-import claim.
            if action.battery_mode != "demand" or end_soc < start_soc - 0.002:
                reasons.append("solar_only_native_supply")
            if _solar_surplus_kwh(base, slot.start_min) < base.car_charging_rate[0] * slot.duration_min / 60 - 1e-9:
                reasons.append("solar_surplus_forecast_insufficient")
        off_minutes = 0 if on else (0 if previous_on else off_minutes) + slot.duration_min
        previous_on = on
    ev_target = options["ev_soc"] if options.get("house_only") else base.car_charging_limit[0]
    if pred.final_car_soc[0] < ev_target - 0.002:
        reasons.append("ev_target_not_met")
    check = {
        "passed": not reasons,
        "reasons": sorted(set(reasons)),
        "checked_minutes": diagnostic["checked_minutes"] if diagnostic else 0,
        "peak_import_w": diagnostic["peak_w"] if diagnostic else None,
        "final_battery_kwh": pred.final_soc,
        "battery_cycle_kwh": pred.final_battery_cycle,
        "final_ev_kwh": pred.final_car_soc[0],
        "validated_ev_target_kwh": ev_target,
        "minimum_battery_kwh": reserve_min,
        "readiness_target_achieved": not readiness_target_checked or readiness_target_achieved,
        "readiness_target_shortfall_kwh": readiness_target_shortfall,
        "horizon_energy_cost": pred.final_metric - base.cost_today_sofar,
        "model": "native_python_grid_charge_support" if support_w else "native_python_segmented_rate_replay" if limited else "native_python_full_power_ev_envelope",
        "soc_rounding_bound_kwh": rounding,
        "_charge_peak_kwh": [
            max(_number(pred.final_soc if minute == base.forecast_minutes else trace[minute], "charge_window_soc") for minute in range(window["start"] - base.minutes_now, window["end"] - base.minutes_now + PREDICT_STEP, PREDICT_STEP))
            for window in charge_windows
        ],
    }
    # Presentation consumes this exact independent replay, not the native best
    # plan or the solver's simpler battery model. A preview failure must never
    # change acceptance or interrupt the control cycle.
    try:
        from car_charging_view import build_replay_preview

        model.plan_preview_row_minutes = options.get("battery_min_window_minutes", 30)
        check["_preview_rows"] = build_replay_preview(model, pred, result, slots, scenario)
    except Exception as exc:
        check["preview_unavailable"] = True
        _log_failure(base, "preview", exc)
    return check


def _replay_candidate(base, options, result, slots):
    """Replay commands capped by solver-derived charge-run trajectories in both scenarios."""
    windows = getattr(result, "native_policy_windows", None) or _native_windows(base, result, slots)
    charge_limits = [] if getattr(result, "native_policy_windows", None) else _solver_charge_run_limits(base, result, slots)
    if charge_limits:
        if len(charge_limits) != len(windows[1]):
            raise ValueError("Solver charge SOC runs do not match native charge windows")
        windows = (windows[0], windows[1], charge_limits)
    checks = {name: _replay(base, options, result, slots, windows, scenario) for name, scenario in (("nominal", 0), ("pv10", 1))}
    for check in checks.values():
        check.pop("_charge_peak_kwh", None)
    if options.get("ev_charging_priority") != "cost" and getattr(result, "power_readiness", {}).get("active"):
        from car_charging_household import _native_adjusted_cost

        costs = _native_adjusted_cost(base, checks)
        selected = {
            "result": result,
            "slots": slots,
            "windows": windows,
            "checks": checks,
            "options": options,
            "sort_costs": costs,
            "economic_comparison": {"status": "native_reference_alternative", "reference_costs": costs, "battery_plan_improvement": False},
        }
        chosen, proof = _continuous_charge_alternative(base, selected)
        if proof["accepted"]:
            windows, checks = chosen["windows"], chosen["checks"]
            for check in checks.values():
                check["charge_continuity"] = proof
    return windows, checks


def _best_effort_shadow(base, options):
    """Find a new paired-safe partial EV schedule without changing the requested target.

    At most eight bounded searches prefer more EV delivery before cost. A search miss is
    not infeasibility: the result is the best validated alternative found, never
    a claim of maximum reachability. Apply requires separate explicit partial
    authorisation and shared support; closed sessions cannot use it.
    """
    attempts = []
    authorised = options.get("mode") == "apply" and read_car_charging_config(base).get("ev_partial_target_authorised") is True and options.get("grid_charge_support_w")
    if (options.get("mode") != "shadow" and not authorised) or options.get("control_model") != "deye_solarman" or options.get("house_only") or options.get("deadline", 0) <= 0:
        return None, attempts
    requested = base.car_charging_limit[0]
    low, high = options["ev_soc"], requested
    if requested <= low + 0.002:
        return None, attempts
    best = None
    for _ in range(8):
        # Native SOC values are rounded and EV reservations are full five-minute
        # steps. One-percent target probes avoid chasing meaningless fractions;
        # the actual delivered energy is still taken from both native replays.
        step = base.car_charging_battery_size[0] / 100
        target = step * math.floor((low + high) / (2 * step))
        if target <= low + 0.002:
            break
        model = copy(base)
        model.car_charging_limit = list(base.car_charging_limit)
        model.car_charging_limit[0] = target
        trial = {**options, "forecast_basis": "envelope"}
        result, slots = build_candidate(model, trial)
        _validate_candidate_modes(options, result)
        passed = False
        if result.actions:
            windows, checks = _replay_candidate(model, trial, result, slots)
            passed = all(check["passed"] and _number(check["final_ev_kwh"], "partial_ev_delivery") >= target - 0.002 for check in checks.values())
            if passed:
                delivered = min(check["final_ev_kwh"] for check in checks.values())
                # Whole steps can meet the original target even on a reduced
                # probe. That evidence cannot authorise a partial dispatch.
                if authorised and options.get("ev_charging_priority") == "now" and delivered >= requested - 0.002:
                    passed = False
                elif best is None or delivered > best[5] + 0.002 or (abs(delivered - best[5]) <= 0.002 and result.total_cost < best[0].total_cost):
                    best = (result, slots, windows, checks, target, delivered)
        attempts.append({"forecast_basis": "envelope", "beam_width": trial["beam"], "planning_ev_target_kwh": target, "solver_status": result.status, "native_passed": passed})
        if passed:
            low = target
        else:
            high = target
    return best, attempts


def _solar_surplus_kwh(base, minute):
    """Reserve conservative household demand before converting available PV to AC energy."""
    pv = min(base.pv_forecast_minute_step[minute], base.pv_forecast_minute10_step[minute])
    pv *= base.inverter_loss if base.inverter_hybrid else 1
    if not base.inverter_hybrid and base.pv_ac_limit > 0:
        pv = min(pv, base.pv_ac_limit * PREDICT_STEP)
    pv = min(pv, base.inverter_limit * PREDICT_STEP)
    return pv - max(base.load_minutes_step[minute], base.load_minutes_step10[minute])


def _priority_block_starts(base, options, first, last, duration):
    """Rank bounded opportunities, with explicit deadline fallback rather than a silent delay."""
    shortlist_limit = 12
    tied_shortlist_limit = 24
    priority = options.get("ev_charging_priority", "cost")
    if options["initially_on"]:
        return [(0, "active_continuation")]
    if priority == "now":
        return [(0, "immediate")] if first == 0 else []
    starts = list(range(first, last + 1, PREDICT_STEP))
    ev_step = base.car_charging_rate[0] * PREDICT_STEP / 60
    if priority == "solar":
        return [(start, "solar_surplus_only") for start in starts if all(_solar_surplus_kwh(base, minute) >= ev_step - 1e-9 for minute in range(start, start + duration, PREDICT_STEP))][:12]
    if priority == "asap":
        if options.get("deadline_grace_active"):
            return [(start, "earliest_safe_after_target_risk") for start in starts[:12]]
        solar = [start for start in starts if start <= 30 and all(_solar_surplus_kwh(base, minute) >= ev_step - 1e-9 for minute in range(start, start + min(15, duration), PREDICT_STEP))]
        current_rate = base.rate_import[base.minutes_now]
        previous = base.minutes_now - 1
        while previous >= 0 and base.rate_import.get(previous) == current_rate:
            previous -= 1
        current_discount = base.rate_import.get(previous, current_rate) > current_rate + 1e-9
        cheaper = [start for start in starts if start not in solar and (base.rate_import[base.minutes_now + start] < current_rate - 1e-9 or (current_discount and base.rate_import[base.minutes_now + start] == current_rate))]
        preferred = [(start, "near_term_solar") for start in solar] + [(start, "next_cheaper_band") for start in cheaper]
        # Failed preferred blocks never erase an earlier feasible deadline path.
        preferred = preferred[:12]
        tried = {start for start, _ in preferred}
        return preferred + [(start, "deadline_or_no_opportunity") for start in starts if start not in tried][:12]
    # Include PV opportunity cost when selecting the bounded coupled-search shortlist.
    # The final ranking still uses the whole-house solver objective and both replays.
    ranked = []
    for start in starts:
        estimate = 0
        for minute in range(start, start + duration, PREDICT_STEP):
            solar = min(ev_step, max(0, _solar_surplus_kwh(base, minute)))
            absolute = base.minutes_now + minute
            estimate += (ev_step - solar) * base.rate_import[absolute] + solar * base.rate_export[absolute]
        ranked.append((estimate, start))
    ranked.sort()
    if len(ranked) <= shortlist_limit:
        selected = ranked
    else:
        selected = ranked[:shortlist_limit]
        cutoff = selected[-1][0]
        selected_starts = {start for _, start in selected}
        cutoff_ties = [entry for entry in ranked if abs(entry[0] - cutoff) <= 1e-9]
        if len(cutoff_ties) <= tied_shortlist_limit:
            sampled_ties = cutoff_ties
        else:
            # Start with the previous 24-way spread, then preserve the old twelve
            # and stratify only the sampled ties that add new coverage.
            indices = [round(index * (len(cutoff_ties) - 1) / (tied_shortlist_limit - 1)) for index in range(tied_shortlist_limit)]
            sampled_ties = [cutoff_ties[index] for index in indices]
        extras = [entry for entry in sampled_ties if entry[1] not in selected_starts]
        if len(extras) > shortlist_limit:
            indices = [math.floor(index * (len(extras) - 1) / (shortlist_limit - 1)) for index in range(shortlist_limit)]
            extras = [extras[index] for index in indices]
        selected.extend(extras)
    return [(start, "coupled_cost") for _, start in sorted(selected)]


def _now_initial_run_shadow(base, options, duration):
    """Prefer a bounded long NOW or active-ASAP prefix while retaining the full target and every guard.

    A full-target single block may fail although an immediate initial run followed
    by a safe pause/restart is valid. ASAP uses this only when the relay is already
    on; it cannot start a new session early. Sample at most 24 descending
    whole-step prefixes; this is not a maximum-reachability or global optimality
    claim. Both native forecasts must validate the complete, unchanged EV target.
    """
    minimum = 2 * PREDICT_STEP if needs_now_start_window(base, options) else PREDICT_STEP
    prefixes = list(range(duration - PREDICT_STEP, minimum - 1, -PREDICT_STEP))
    if len(prefixes) > 24:
        prefixes = [prefixes[round(index * (len(prefixes) - 1) / 23)] for index in range(24)]
    attempts = []
    for minutes in prefixes:
        for initial_demand in (True, False) if options.get("self_consumption_first") else (False,):
            trial = {**options, "forecast_basis": "envelope", "ev_initial_run_minutes": minutes, "initial_demand_only": initial_demand}
            result, slots = build_candidate(base, trial)
            passed = False
            reasons = {"nominal": ["solver_no_plan"], "pv10": ["solver_no_plan"]}
            if result.actions:
                _validate_candidate_modes(options, result)
                windows, checks = _replay_candidate(base, trial, result, slots)
                passed = all(check["passed"] and check["final_ev_kwh"] >= base.car_charging_limit[0] - 0.002 for check in checks.values())
                reasons = _check_reasons(checks)
            attempt = {
                "start_offset": 0,
                "end_offset": minutes,
                "initial_run_minutes": minutes,
                "beam_width": trial["beam"],
                "solver_status": result.status,
                "solver_objective": result.total_cost,
                "native_passed": passed,
                "native_reasons": reasons,
                "initial_demand_only": initial_demand,
                "priority_reason": "immediate_prefix_full_target",
            }
            attempts.append(attempt)
            if passed:
                attempt["selected"] = True
                return (result, slots, windows, checks), attempts
    return None, attempts


def _now_observed_schedule(base, options, pending):
    """Get a proposal, never permission, from the last observed explicit NOW dispatch."""
    from car_charging_execute import PLAN_REVALIDATION_MAX_AGE_SECONDS, RECEIPT_TTL_SECONDS, _control_fingerprint, _stamp, command_fingerprint, execution_fingerprint

    receipt = getattr(base, "car_charging_execution", None)
    if not isinstance(pending, dict) or not isinstance(receipt, dict) or pending.get("domestic_only") or receipt.get("domestic_only"):
        return None
    if options["mode"] != "apply" or options["control_model"] != "deye_solarman" or not options["grid_charge_support_w"] or options["requested_ev_charging_priority"] != "now":
        return None
    if not options["initially_on"] or not options["confirmed_observation"] or options["arrival"] or options["house_only"] or options["ev_soc"] >= base.car_charging_limit[0] - 0.002:
        return None
    if not options["entity_observations"]["permission_granted"] or not options["entity_observations"]["connection_in_allowlist"]:
        return None
    try:
        report = pending["report"]
        if receipt["observations_match"] is not True or report["status"] != "candidate" or report["generated_at"] != receipt["plan_generated_at"]:
            return None
        if report["ev_charging_priority"] != "now" or report["grid_charge_support_w"] != options["grid_charge_support_w"] or report.get("requested_ev_target_met") is not True:
            return None
        now = _stamp(options["observations_checked_at"])
        plan_time = _stamp(report["generated_at"])
        receipt_time = _stamp(receipt["generated_at"])
        if not plan_time <= receipt_time <= now < _stamp(receipt["expires_at"]) or (now - receipt_time).total_seconds() >= RECEIPT_TTL_SECONDS:
            return None
        if (now - plan_time).total_seconds() >= PLAN_REVALIDATION_MAX_AGE_SECONDS or _stamp(receipt["dispatch_midnight"]) != base.midnight_utc:
            return None
        commands = pending["commands"]
        old_slots = pending["replay_inputs"][1]
        if len(commands) != base.forecast_minutes // PREDICT_STEP or len(old_slots) != len(commands) or pending["command_fingerprint"] != command_fingerprint(commands):
            return None
        # A renewal may cover the adjacent interval, never a later start or
        # an EV handoff across an unobserved inverter command change.
        advance = base.minutes_now - commands[0]["start"]
        if advance not in (0, PREDICT_STEP):
            return None
        offset = advance // PREDICT_STEP
        first = commands[offset]
        run = receipt["command"]
        if first["ev_on"] is not True or first["start"] != base.minutes_now or not first["start"] <= (now - base.midnight_utc).total_seconds() / 60 < first["end"]:
            return None
        if run["start"] != commands[0]["start"] or run["end"] < first["end"] or any(run[key] != first[key] for key in ("target_soc", "freeze", "power_w", "ev_on")):
            return None
        if not pending["fingerprint"] == receipt["fingerprint"] == execution_fingerprint(base) or receipt["control_fingerprint"] != _control_fingerprint(base.inverters[0]):
            return None
        slots = build_native_slots(base, {**options, "forecast_basis": "envelope"})
        if any(old.import_price != new.import_price for old, new in zip(old_slots[offset:], slots)):
            return None
        return commands[offset:], slots
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        # A missing or malformed hint cannot displace the ordinary planner.
        return None


def _now_revalidate_commands(base, options, previous, slots, replacement):
    """Rebase on metered progress, or take the new solver's EV timing with the observed battery programme."""
    commands = deepcopy(previous)
    if len(commands) < len(slots):
        # The new horizon tail is not covered by the old proposal. Default to
        # demand with the EV OFF; only current readiness policy can add charge.
        start = commands[-1]["end"]
        commands.append({"start": start, "end": start + PREDICT_STEP, "target_soc": 0, "freeze": False, "power_w": None, "ev_on": False})
    step_kwh = base.car_charging_rate[0] * PREDICT_STEP / 60 * _forecast_efficiency(base, options)
    required = math.ceil((base.car_charging_limit[0] - options["ev_soc"]) / step_kwh - 1e-9)
    active = [index for index, command in enumerate(commands) if command["ev_on"]]
    if required <= len(active):
        for index in active[required:]:
            commands[index]["ev_on"] = False
    elif required == len(active) + 1 and active[-1] + 1 < len(previous):
        # A delayed meter batch can leave one more step outstanding.
        commands[active[-1] + 1]["ev_on"] = True
    if replacement is not None:
        timing = [action.ev_action == "on" for action in replacement.actions]
        if len(timing) != len(commands) or timing == [command["ev_on"] for command in commands]:
            return None
        for on, command in zip(timing, commands):
            command["ev_on"] = on
    if not commands[0]["ev_on"] or sum(command["ev_on"] for command in commands) != required:
        return None
    return commands


def _now_replay_schedule(base, options, observed, replacement=None):
    """Test a new full NOW proposal using the observed battery controls, never an old replay result."""
    if observed is None:
        return None
    previous, slots = observed
    commands = _now_revalidate_commands(base, options, previous, slots, replacement)
    if not commands:
        return None
    # A pause that was needed for a forecast peak must not become permanent
    # simply because it is still feasible. Try a single uninterrupted run first.
    steps = sum(command["ev_on"] for command in commands)
    if replacement is None and not all(command["ev_on"] for command in commands[:steps]):
        uninterrupted = [{**command, "ev_on": index < steps} for index, command in enumerate(commands)]
        continuous = _now_trial_schedule(base, options, slots, uninterrupted, len(previous))
        if continuous is not None:
            return continuous
    return _now_trial_schedule(base, options, slots, commands, len(previous))


def _now_trial_schedule(base, options, slots, commands, overlap):
    """Require the same battery programme over the overlap and validate the entire new horizon."""
    from battery_window import commands_respect_windows
    from car_charging_household import _paired_passed
    from power_readiness import prepare_candidate

    actions, charge_windows, limits = [], [], []
    for slot, command in zip(slots, commands):
        target = command["target_soc"]
        actions.append(SimpleNamespace(slot_index=slot.index, ev_action="on" if command["ev_on"] else "off", battery_mode="charge" if target else "demand", discharge_limit_kw=None))
        if target:
            limit = base.soc_max * target / 100
            if charge_windows and charge_windows[-1]["end"] == command["start"] and charge_windows[-1]["average"] == slot.import_price and limits[-1] == limit:
                charge_windows[-1]["end"] = command["end"]
            else:
                charge_windows.append({"start": command["start"], "end": command["end"], "average": slot.import_price})
                limits.append(limit)
    result = SimpleNamespace(status="revalidated", actions=tuple(actions), total_cost=None)
    windows = (_native_windows(base, result, slots)[0], charge_windows, limits)
    try:
        result = prepare_candidate(base, options, result, slots, windows=windows)
        windows = getattr(result, "native_policy_windows", windows)
        rendered = _candidate_commands(base, result, slots, windows)
        if rendered[:overlap] != commands[:overlap] or not commands_respect_windows(rendered, options["battery_min_window_minutes"], options["initial_window_mode"], options["initial_window_remaining_minutes"]):
            return None
        checks = {name: _replay(base, options, result, slots, windows, scenario) for name, scenario in (("nominal", 0), ("pv10", 1))}
    except ValueError as exc:
        # A previous ceiling can conflict with new readiness or forecast
        # inputs. Discard this proposal; the normal path must pass independently.
        _log_failure(base, "now_revalidation", exc)
        return None
    if not _paired_passed(checks, base.forecast_minutes):
        return None
    for check in checks.values():
        check.pop("_charge_peak_kwh", None)
    return result, slots, windows, checks


def _continuous_grid_support_shadow(base, options):
    """Prefer one paired-safe fixed-rate block within the finite departure horizon.

    This is an explicit continuity preference, not a calibrated restart penalty or
    global cost optimum. Rank valid blocks by the existing conservative solver
    objective (including cycle cost and terminal energy). COST compares both the
    preferred current Demand step and the ordinary candidate, then an unrestricted
    envelope schedule, so neither preference can hide a cheaper validated plan.
    An active relay tries continuation without inventing a new OFF interval.
    ASAP tries nearby solar, then the next cheaper band, then an earlier safe
    deadline path. SOLAR reserves conservative surplus and never falls back to grid.
    Only paired-safe schedules can become the selected result. COST apply also
    retains complete failed battery traces privately so the later economic gate
    can validate their EV reservation against the native battery plan.
    NOW checks only the current interval; every other search also requires the
    initial EV action, so no retry or partial alternative can silently defer it.
    The search remains bounded; failure is not proof an earlier start is impossible.
    Closed sessions cannot use this preference.
    """
    if not options.get("grid_charge_support_w") or options.get("mode") not in ("shadow", "apply") or options.get("control_model") != "deye_solarman" or options.get("house_only"):
        return None, []
    required = max(base.car_charging_limit[0] - options["ev_soc"], 0)
    duration = math.ceil(required / (base.car_charging_rate[0] * _forecast_efficiency(base, options)) * 60 / PREDICT_STEP - 1e-9) * PREDICT_STEP
    first = 0 if options["initially_on"] else max(options["arrival"], math.ceil(max(options["off_minutes"] - options["initial_off_minutes"], 0) / PREDICT_STEP) * PREDICT_STEP)
    last = options["deadline"] - duration
    if duration <= 0 or last < first or (options["initially_on"] and options["arrival"] > 0):
        return None, []
    priority = options.get("ev_charging_priority", "cost")
    ranked = _priority_block_starts(base, options, first, last, duration)
    best, attempts = None, []
    selected = None
    configured_beam = options.get("beam", 128)
    searches = [(configured_beam, ranked)]
    if priority == "cost" and options["mode"] == "apply" and not options["initially_on"] and configured_beam < 512 and ranked:
        # Feasible does not mean economical: a narrow beam can lose the path
        # that prepares for a later cheap EV start. Refine four representative
        # starts at the existing retry cap without discarding the baseline.
        count = min(4, len(ranked))
        indices = [math.floor(index * (len(ranked) - 1) / (count - 1)) for index in range(count)] if count > 1 else [0]
        searches.append((512, [ranked[index] for index in indices]))
    for search_beam, starts in searches:
        for start, reason in starts:
            for initial_demand in (True, False) if options.get("self_consumption_first") else (False,):
                trial = {**options, "beam": search_beam, "forecast_basis": "envelope", "ev_continuous_block": (start, start + duration), "initial_demand_only": initial_demand}
                result, slots = build_candidate(base, trial)
                passed = False
                native_reasons = {"nominal": ["solver_no_plan"], "pv10": ["solver_no_plan"]}
                if result.actions:
                    _validate_candidate_modes(options, result)
                    windows, checks = _replay_candidate(base, trial, result, slots)
                    passed = all(check["passed"] for check in checks.values())
                    native_reasons = _check_reasons(checks)
                    if passed and (best is None or result.total_cost < best[0].total_cost - 1e-9):
                        best = result, slots, windows, checks
                        selected = len(attempts)
                attempt = {
                    "start_offset": start,
                    "end_offset": start + duration,
                    "beam_width": search_beam,
                    "quality_refinement": search_beam != configured_beam,
                    "solver_status": result.status,
                    "solver_objective": result.total_cost,
                    "native_passed": passed,
                    "native_reasons": native_reasons,
                    "initial_demand_only": initial_demand,
                    "priority_reason": reason,
                }
                retain_for_native_reference = False
                if not passed and options.get("mode") == "apply" and priority == "cost" and bool(result.actions) and len(result.actions) == len(slots):
                    forecast_minutes = getattr(base, "forecast_minutes", None)
                    retain_for_native_reference = isinstance(checks, dict) and set(checks) == {"nominal", "pv10"} and all(isinstance(check, dict) and check.get("checked_minutes") == forecast_minutes for check in checks.values())
                if passed or retain_for_native_reference:
                    attempt["_candidate"] = (result, slots, windows, checks, trial, "continuous_block")
                attempts.append(attempt)
                # Demand-first is a tie preference for COST, not permission to defer
                # economically useful charging again on every five-minute replan.
                if passed and (priority != "cost" or not initial_demand):
                    break
            if priority != "cost" and passed:
                break
    if priority == "cost" and not options["initially_on"]:
        trial = {**options, "forecast_basis": "envelope"}
        result, slots = build_candidate(base, trial)
        passed = False
        if result.actions:
            _validate_candidate_modes(options, result)
            windows, checks = _replay_candidate(base, trial, result, slots)
            passed = all(check["passed"] for check in checks.values())
            if passed and (best is None or result.total_cost < best[0].total_cost - 1e-9):
                best = result, slots, windows, checks
                selected = len(attempts)
        attempts.append({"beam_width": configured_beam, "solver_status": result.status, "solver_objective": result.total_cost, "native_passed": passed, "priority_reason": "coupled_cost_flexible_schedule"})
    if selected is not None:
        attempts[selected]["selected"] = True
    if best is None and first == 0 and ranked and (priority == "now" or (priority == "asap" and options["initially_on"])):
        best, prefix_attempts = _now_initial_run_shadow(base, options, duration)
        attempts.extend(prefix_attempts)
    return best, attempts


def _deferred_ev_soc_recovery_retry(base, options, previous_report):
    """Allow opted-in NOW readiness or one same-session retry after home SOC recovery."""
    settings = options.get("settings") or {}
    session = settings.get("session") or {}
    requested = options.get("requested_ev_charging_priority")
    if requested == "now" and options.get("ev_charging_priority") == "now" and options.get("mode") == "apply" and not options.get("readiness_now_override") and _current_household_readiness(base, settings):
        return True
    previous_soc = previous_report.get("initial_battery_soc_kwh") if isinstance(previous_report, dict) else None
    departure = session.get("departure")
    if (
        not isinstance(previous_report, dict)
        or options.get("mode") != "apply"
        or options.get("control_model") != "deye_solarman"
        or not options.get("grid_charge_support_w")
        or options.get("readiness_now_override")
        or options.get("house_only")
        or options.get("departure_passed")
        or options.get("ev_soc") >= base.car_charging_limit[0] - 0.002
        or previous_report.get("status") not in ("no_plan_found", "native_rejected")
        or previous_report.get("deferred_ev_fallback_attempted") is True
        or previous_report.get("requested_mode") != options.get("mode")
        or previous_report.get("control_model") != options.get("control_model")
        or previous_report.get("ev_charging_priority") != requested
        or previous_report.get("ev_departure_at") != departure
        or previous_report.get("requested_ev_target_kwh") != base.car_charging_limit[0]
        or requested not in ("now", "asap")
        or type(previous_soc) not in (int, float)
        or not math.isfinite(previous_soc)
    ):
        return False
    return base.soc_kw > previous_soc + 0.002


def _deferred_ev_fallback_candidate(base, options, *, recovery_retry=False):
    """Try one bounded, full-target future schedule after a NOW/ASAP candidate fails."""
    requested = options.get("requested_ev_charging_priority")
    if (
        not recovery_retry
        or options.get("mode") != "apply"
        or options.get("control_model") != "deye_solarman"
        or not options.get("grid_charge_support_w")
        or requested not in ("now", "asap")
        or options.get("ev_charging_priority") != requested
        or options.get("readiness_now_override")
        or options.get("house_only")
        or options.get("departure_passed")
        or options.get("ev_soc") >= base.car_charging_limit[0] - 0.002
    ):
        return None

    # This alternative is never allowed to energise the EV in the current
    # command interval. Keep the dated target and departure unchanged.
    fallback_options = {
        **options,
        "ev_charging_priority": "asap",
        "arrival": max(options["arrival"], PREDICT_STEP),
        "ev_initial_run_minutes": 0,
    }
    if fallback_options["arrival"] >= fallback_options["deadline"]:
        return None

    continuous, attempts = _continuous_grid_support_shadow(base, fallback_options)
    if continuous is not None:
        result, slots, windows, checks = continuous
        if _deferred_ev_candidate_passed(base, fallback_options, result, slots, windows, checks):
            return _deferred_ev_fallback_result(base, options, fallback_options, result, slots, windows, checks, attempts)
        for attempt in attempts:
            attempt.pop("selected", None)

    search_options = {**fallback_options, "forecast_basis": "envelope"}
    result, slots = build_candidate(base, search_options)
    if not result.actions and search_options["beam"] < 512:
        search_options = {**search_options, "beam": 512}
        result, slots = build_candidate(base, search_options)
    checks = {}
    windows = ([], [], [])
    if result.actions:
        _validate_candidate_modes(fallback_options, result)
        windows, checks = _replay_candidate(base, search_options, result, slots)
    passed = _deferred_ev_candidate_passed(base, fallback_options, result, slots, windows, checks)
    attempts.append(
        {
            "priority_reason": "deferred_full_target_fallback",
            "beam_width": search_options["beam"],
            "solver_status": result.status,
            "native_passed": passed,
            "native_reasons": _check_reasons(checks) if checks else {"nominal": ["solver_no_plan"], "pv10": ["solver_no_plan"]},
        }
    )
    if not passed:
        return None
    attempts[-1]["selected"] = True
    return _deferred_ev_fallback_result(base, options, fallback_options, result, slots, windows, checks, attempts)


def _deferred_ev_candidate_passed(base, options, result, slots, windows, checks):
    """Require a later, complete EV target with paired native evidence before staging."""
    ev_windows = windows[0] if isinstance(windows, (tuple, list)) and windows else []
    target = base.car_charging_limit[0]
    return (
        bool(result.actions)
        and len(result.actions) == len(slots)
        and bool(ev_windows)
        and ev_windows[0]["start"] >= base.minutes_now + PREDICT_STEP
        and max(window["end"] for window in ev_windows) <= base.minutes_now + options["deadline"]
        and set(checks) == {"nominal", "pv10"}
        and all(
            check.get("passed") is True and check.get("checked_minutes") == base.forecast_minutes and type(check.get("final_ev_kwh")) in (int, float) and math.isfinite(check["final_ev_kwh"]) and check["final_ev_kwh"] >= target - 0.002
            for check in checks.values()
        )
    )


def _deferred_ev_fallback_result(base, original_options, fallback_options, result, slots, windows, checks, attempts):
    """Bundle one deferred full-target fallback with report evidence, never authority."""
    first_start = windows[0][0]["start"]
    selected_reason = next((attempt.get("priority_reason") for attempt in attempts if attempt.get("selected")), "deferred_full_target_fallback")
    report = {
        "ev_run_strategy": "deferred_overnight_fallback",
        "priority_selection_reason": selected_reason,
        "effective_ev_charging_priority": fallback_options["ev_charging_priority"],
        "deferred_ev_fallback": {
            "requested_priority": original_options["requested_ev_charging_priority"],
            "effective_priority": fallback_options["ev_charging_priority"],
            "first_start_offset_minutes": first_start - base.minutes_now,
            "current_interval_ev_on": False,
            "full_target_by_departure_required": True,
            "bounded_search": True,
        },
        "deferred_ev_fallback_attempts": [{key: value for key, value in attempt.items() if key != "_candidate"} for attempt in attempts],
    }
    return result, slots, windows, checks, fallback_options, report


def _battery_mode_switches(result):
    """Count battery-mode transitions in a complete slot sequence."""
    modes = [getattr(action, "battery_mode", None) for action in getattr(result, "actions", ())]
    return sum(left != right for left, right in zip(modes, modes[1:]))


def _candidate_commands(base, result, slots, windows):
    """Render exact five-minute native commands from the independently replayed windows."""
    from car_charging_replay import discharge_limit_w

    commands = []
    for action, slot in zip(result.actions, slots):
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        target = next((round(limit * 100 / base.soc_max) for window, limit in zip(windows[1], windows[2]) if window["start"] <= start < window["end"]), 0)
        commands.append(
            {
                "start": start,
                "end": end,
                "target_soc": target if action.battery_mode == "charge" else 0,
                "freeze": action.battery_mode == "hold",
                "power_w": discharge_limit_w(base, action),
                "ev_on": action.ev_action == "on",
            }
        )
    return commands


def _check_reasons(checks):
    """Keep bounded exact replay rejection codes without publishing solver objects."""
    return {name: list(check.get("reasons", [])) if isinstance(check, dict) and isinstance(check.get("reasons", []), list) else ["replay_evidence_invalid"] for name, check in checks.items()}


def _digest(value):
    """Hash deterministic JSON evidence without permitting NaN or private repr fallbacks."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _continuous_charge_alternative(base, selected):
    """Prefer stable readiness targets only after paired native and monetary non-regression checks."""
    from power_readiness import continuous_charge_windows
    from car_charging_household import _native_adjusted_cost, _paired_passed, _joint_cost_improvement

    result, slots, original = selected["result"], selected["slots"], selected["windows"]
    rejected = {"accepted": False}
    try:
        windows, proposal = continuous_charge_windows(base, selected["options"], result, slots, original)
        if not proposal["changed"]:
            return selected, {**rejected, **proposal}
        if not _paired_passed(selected["checks"], base.forecast_minutes):
            return selected, {**rejected, "reason": "original_replay_incomplete"}
        original_costs = _native_adjusted_cost(base, selected["checks"])
        if original_costs is None:
            return selected, {**rejected, "reason": "original_costs_unavailable"}
        trial = SimpleNamespace(**vars(result))
        trial.native_policy_windows = deepcopy(windows)
        checks = {name: _replay(base, selected["options"], trial, slots, windows, scenario) for name, scenario in (("nominal", 0), ("pv10", 1))}
        for check in checks.values():
            check.pop("_charge_peak_kwh", None)
        if not _paired_passed(checks, base.forecast_minutes):
            return selected, {**rejected, "reason": "continuity_replay_unsafe_or_incomplete", "native_reasons": _check_reasons(checks)}
        if windows[0] != original[0] or any(abs(checks[name]["final_ev_kwh"] - selected["checks"][name]["final_ev_kwh"]) > 0.002 for name in ("nominal", "pv10")):
            return selected, {**rejected, "reason": "continuity_ev_delivery_changed"}
        costs = _native_adjusted_cost(base, checks)
        if costs is None or any(costs[name] > original_costs[name] + 0.002 for name in ("nominal", "pv10")):
            return selected, {**rejected, "reason": "continuity_cost_regression"}
        comparison = deepcopy(selected["economic_comparison"])
        reference = comparison["reference_costs"]
        deltas = {name: costs[name] - reference[name] for name in ("nominal", "pv10")}
        if any(delta > 0.002 for delta in deltas.values()):
            return selected, {**rejected, "reason": "continuity_reference_cost_regression"}
        if comparison.get("status") == "componentwise_improvement" and not _joint_cost_improvement(costs, reference, _battery_mode_switches(trial), comparison["reference_battery_mode_switches"]):
            return selected, {**rejected, "reason": "continuity_material_improvement_lost"}
        proof = {**proposal, "accepted": True, "original_costs": original_costs, "candidate_costs": costs, "original_windows_sha256": _digest(original), "candidate_windows_sha256": _digest(windows), "paired_replay_passed": True}
        comparison.update(candidate_costs=costs, candidate_minus_reference=deltas, componentwise_non_regression=True, charge_continuity=proof)
        chosen = {**selected, "result": trial, "windows": windows, "checks": checks, "sort_costs": costs, "commands": _candidate_commands(base, trial, slots, windows), "economic_comparison": comparison}
        return chosen, proof
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return selected, {**rejected, "reason": "continuity_evidence_invalid"}


def _select_joint_cost_candidate(accepted, options):
    """Avoid interrupting an active supported EV on a flat tariff when a validated continuation exists."""
    deadline = options.get("deadline", 0)
    if options.get("initially_on") and options.get("grid_charge_support_w") and not options.get("house_only") and deadline > 0:
        # All candidates use the same import tariff. Ignore prices after departure:
        # they affect the household objective but cannot offer a cheaper EV start.
        prices = {slot.import_price for slot in accepted[0]["slots"] if slot.start_min < deadline}
        if len(prices) == 1:
            continuing = [item for item in accepted if item["commands"] and item["commands"][0]["ev_on"]]
            if continuing:
                accepted = continuing
    return min(accepted, key=lambda item: (max(item["sort_costs"].values()), sum(item["sort_costs"].values()), item["source"] != "native_reference_alternative"))


def _search_joint_cost_candidates(base, options, native_snapshot, configured_candidate, continuous_attempts):
    """Compare all bounded COST candidates with a paired replay of the current native battery plan."""
    from car_charging_household import (
        JOINT_COST_EXTRA_SWITCH_FLOOR,
        JOINT_COST_IMPROVEMENT_FLOOR,
        _joint_cost_improvement,
        _native_adjusted_cost,
        _paired_passed,
        _fixed_ev_action_schedule,
        _generate_low_rates_native_reference,
        _replay_native_joint_plan,
    )

    if options.get("ev_charging_priority") != "cost":
        return None, [{"source": "joint_cost_search", "economic_rejection": "priority_mode_preserved"}]

    attempts = []
    accepted = []
    sources = []
    generated_reference_cache = {}
    if configured_candidate and len(configured_candidate) == 2 and configured_candidate[0] is not None:
        sources.append((configured_candidate[0], configured_candidate[1], options, "configured_beam", options["beam"], None, None, {}))
    for attempt in continuous_attempts:
        internal = attempt.get("_candidate") if isinstance(attempt, dict) else None
        if isinstance(internal, tuple) and len(internal) == 6:
            result, slots, windows, checks, trial, source = internal
            metadata = {key: value for key, value in attempt.items() if key != "_candidate"}
            sources.append((result, slots, trial, source, trial.get("beam", attempt.get("beam_width")), windows, checks, metadata))

    configured_beam = options["beam"]
    if configured_beam < 512:
        refinement_options = {key: value for key, value in options.items() if key not in ("ev_continuous_block", "initial_demand_only")}
        refinement_options.update(beam=512, forecast_basis="envelope")
        refined_result, refined_slots = build_candidate(base, refinement_options)
        sources.append((refined_result, refined_slots, refinement_options, "unrestricted_beam_512", 512, None, None, {}))

    mandatory_reference_sources = {index for index, source_info in enumerate(sources) if source_info[3] in ("configured_beam", "unrestricted_beam_512")}
    generated_reference_source_indexes = set(mandatory_reference_sources)
    selected_ev_schedules = set()
    for index in mandatory_reference_sources:
        result, slots = sources[index][0], sources[index][1]
        try:
            selected_ev_schedules.add(_fixed_ev_action_schedule(result, slots))
        except (ValueError, TypeError, AttributeError):
            pass

    continuous_reference_sources = []
    for index, source_info in enumerate(sources):
        result, slots, _trial, source, _beam, _saved_windows, saved_checks, _metadata = source_info
        if source != "continuous_block":
            continue
        try:
            fixed_ev_schedule = _fixed_ev_action_schedule(result, slots)
        except (ValueError, TypeError, AttributeError):
            continue
        costs = _native_adjusted_cost(base, saved_checks) if _paired_passed(saved_checks, base.forecast_minutes) else None
        if costs is None:
            rank = (1, 0.0, 0.0, index)
        else:
            rank = (0, max(costs.values()), sum(costs.values()), index)
        continuous_reference_sources.append((rank, index, fixed_ev_schedule))

    selected_continuous_sources = 0
    continuous_schedule_limit = min(
        GENERATED_REFERENCE_CONTINUOUS_SCHEDULES,
        max(0, GENERATED_REFERENCE_MAX_SCHEDULES - len(mandatory_reference_sources)),
    )
    for _rank, index, fixed_ev_schedule in sorted(continuous_reference_sources):
        if fixed_ev_schedule in selected_ev_schedules:
            continue
        generated_reference_source_indexes.add(index)
        selected_ev_schedules.add(fixed_ev_schedule)
        selected_continuous_sources += 1
        if selected_continuous_sources >= continuous_schedule_limit:
            break

    for source_index, (result, slots, trial, source, beam, saved_windows, saved_checks, metadata) in enumerate(sources):
        attempt_record = {**metadata, "source": source, "beam_width": beam, "solver_status": getattr(result, "status", "unknown")}
        if not getattr(result, "actions", None):
            attempt_record.update(native_passed=False, native_reasons={"nominal": ["solver_no_plan"], "pv10": ["solver_no_plan"]})
            attempts.append(attempt_record)
            continue
        _validate_candidate_modes(trial, result)
        # The two-step allowance represents a draw already in progress, not
        # energy the car could be asked to take later at a cheaper price.
        if (options.get("confirmed_observation") or {}).get("vehicle_finishing") and any(action.ev_action != "on" for action in result.actions[:2]):
            attempt_record["economic_rejection"] = "ev_finish_cannot_be_deferred"
            attempts.append(attempt_record)
            continue
        if saved_windows is None or saved_checks is None:
            candidate_windows, candidate_checks = _replay_candidate(base, trial, result, slots)
        else:
            candidate_windows, candidate_checks = saved_windows, saved_checks
        candidate_passed = _paired_passed(candidate_checks, base.forecast_minutes)
        attempt_record.update(native_passed=candidate_passed, native_reasons=_check_reasons(candidate_checks))
        candidate_costs = _native_adjusted_cost(base, candidate_checks) if candidate_passed else None
        if candidate_costs is None:
            attempt_record["economic_rejection"] = "candidate_native_replay_unsafe_or_incomplete"
        if native_snapshot is None:
            attempt_record["reference_reasons"] = {"nominal": ["current_native_plan_unavailable"], "pv10": ["current_native_plan_unavailable"]}
            if candidate_costs is None:
                attempts.append(attempt_record)
                continue
            attempt_record["economic_rejection"] = "native_reference_unavailable"
            attempts.append(attempt_record)
            continue

        ordinary_reference_reasons = {"nominal": ["native_reference_replay_failed"], "pv10": ["native_reference_replay_failed"]}
        ordinary_reference_checks = {}
        ordinary_reference_passed = False
        ordinary_reference_costs = None
        ordinary_reference_target_met = False
        ordinary_same_ev_delivery = None
        try:
            ordinary_result, ordinary_windows, ordinary_checks = _replay_native_joint_plan(base, trial, native_snapshot, result, slots, candidate_windows[0])
            ordinary_reference_checks = ordinary_checks if isinstance(ordinary_checks, dict) else {}
            ordinary_reference_passed = _paired_passed(ordinary_checks, base.forecast_minutes)
            ordinary_reference_reasons = _check_reasons(ordinary_reference_checks)
            ordinary_reference_costs = _native_adjusted_cost(base, ordinary_checks) if ordinary_reference_passed else None
            if ordinary_reference_costs is not None:
                try:
                    ordinary_reference_target_met = all(_number(check.get("final_ev_kwh"), "native_reference_final_ev") >= _number(check.get("validated_ev_target_kwh"), "native_reference_ev_target") - 0.002 for check in ordinary_reference_checks.values())
                except (ValueError, TypeError, AttributeError):
                    ordinary_reference_target_met = False
                if candidate_costs is not None:
                    ordinary_same_ev_delivery = all(
                        isinstance(candidate_checks[name].get("final_ev_kwh"), (int, float))
                        and isinstance(ordinary_reference_checks[name].get("final_ev_kwh"), (int, float))
                        and abs(candidate_checks[name]["final_ev_kwh"] - ordinary_reference_checks[name]["final_ev_kwh"]) <= 0.002
                        for name in ("nominal", "pv10")
                    )
        except (ValueError, TypeError, KeyError, AttributeError):
            ordinary_reference_reasons = {"nominal": ["native_reference_replay_failed"], "pv10": ["native_reference_replay_failed"]}
        if ordinary_reference_costs is None:
            ordinary_reference_status = "unsafe_or_incomplete"
        elif not ordinary_reference_target_met:
            ordinary_reference_status = "ev_target_not_met"
        elif candidate_costs is not None and ordinary_same_ev_delivery is not True:
            ordinary_reference_status = "ev_delivery_mismatch"
        else:
            ordinary_reference_status = "paired_safe"
        attempt_record.update(
            reference_passed=ordinary_reference_passed,
            reference_reasons=ordinary_reference_reasons,
            reference_ev_target_met=ordinary_reference_target_met,
            ordinary_native_reference_status=ordinary_reference_status,
        )

        ordinary_reference_eligible = ordinary_reference_status == "paired_safe" and (candidate_costs is None or ordinary_same_ev_delivery is True)
        reference_kind = "current_cycle_native_battery_plan_paired_with_identical_ev_windows"
        reference_result = ordinary_result if ordinary_reference_eligible else None
        reference_windows = ordinary_windows if ordinary_reference_eligible else None
        reference_checks = ordinary_reference_checks if ordinary_reference_eligible else None
        reference_costs = ordinary_reference_costs if ordinary_reference_eligible else None
        same_ev_delivery = ordinary_same_ev_delivery if ordinary_reference_eligible else None
        generated_reference_provenance = None

        if not ordinary_reference_eligible:
            try:
                fixed_ev_schedule = _fixed_ev_action_schedule(result, slots)
            except (ValueError, TypeError, AttributeError):
                attempt_record.update(generated_reference_passed=False, generated_reference_status="unavailable", generated_reference_reason="fixed_ev_schedule_invalid")
                attempts.append(attempt_record)
                continue
            from car_charging_execute import economic_input_fingerprint

            cache_key = _digest(
                {
                    "input_fingerprint": economic_input_fingerprint(base, trial, native_snapshot),
                    "fixed_ev_schedule": fixed_ev_schedule,
                    "candidate_ev_evidence": {
                        name: {key: candidate_checks[name].get(key) for key in ("checked_minutes", "final_ev_kwh", "validated_ev_target_kwh")}
                        for name in ("nominal", "pv10")
                        if isinstance(candidate_checks, dict) and isinstance(candidate_checks.get(name), dict)
                    },
                    "native_slots": [(slot.index, slot.start_min, slot.duration_min, slot.ac_load_kwh, slot.pv_kwh, slot.import_price, slot.export_price, slot.battery_min_kwh) for slot in slots],
                    "reference_options": {
                        name: trial.get(name)
                        for name in (
                            "mode",
                            "control_model",
                            "ev_charging_priority",
                            "ev_soc",
                            "arrival",
                            "deadline",
                            "pause",
                            "restart",
                            "off_minutes",
                            "initially_on",
                            "initial_off_minutes",
                            "import_limit_w",
                            "grid_charge_support_w",
                            "terminal_min",
                            "load_cap",
                            "forecast_basis",
                            "battery_min_window_minutes",
                            "initial_window_mode",
                            "initial_window_remaining_minutes",
                        )
                    },
                }
            )
            generated_reference = generated_reference_cache.get(cache_key)
            if generated_reference is None and source_index not in generated_reference_source_indexes:
                reason = "bounded_generated_reference_schedule_budget"
                attempt_record.update(
                    generated_reference_passed=False,
                    generated_reference_status=reason,
                    generated_reference_reason=reason,
                )
                attempt_record["economic_rejection"] = reason
                attempts.append(attempt_record)
                continue
            if generated_reference is None:
                generated_reference = _generate_low_rates_native_reference(base, trial, fixed_ev_schedule, candidate_checks, slots)
                generated_reference_cache[cache_key] = deepcopy(generated_reference)
            generated_passed = generated_reference.get("status") == "paired_safe"
            attempt_record.update(
                generated_reference_passed=generated_passed,
                generated_reference_status=generated_reference.get("status"),
                generated_reference_reason=generated_reference.get("reason"),
                generated_reference_provenance=deepcopy(generated_reference.get("provenance", {})),
            )
            generated_windows = generated_reference.get("windows")
            if not generated_passed or not isinstance(generated_windows, (tuple, list)) or len(generated_windows) != 3 or generated_windows[0] != candidate_windows[0]:
                attempt_record["economic_rejection"] = "native_reference_unsafe_or_incomplete" if not generated_passed else "generated_reference_ev_schedule_mismatch"
                attempts.append(attempt_record)
                continue
            reference_result = generated_reference["result"]
            reference_windows = generated_reference["windows"]
            reference_checks = generated_reference["checks"]
            reference_costs = generated_reference["costs"]
            same_ev_delivery = True
            reference_kind = "generated_fixed_ev_low_rates_native_window_reference"
            generated_reference_provenance = deepcopy(generated_reference["provenance"])
            attempt_record["generated_reference_ev_target_met"] = True
        else:
            attempt_record["ordinary_native_reference_ev_delivery"] = ordinary_same_ev_delivery

        if reference_costs is None:
            attempt_record["economic_rejection"] = "native_reference_unsafe_or_incomplete"
            attempts.append(attempt_record)
            continue

        candidate_switches = _battery_mode_switches(result) if candidate_costs is not None else None
        reference_switches = _battery_mode_switches(reference_result)
        improved = candidate_costs is not None and _joint_cost_improvement(candidate_costs, reference_costs, candidate_switches, reference_switches)
        compared_costs = candidate_costs if candidate_costs is not None else reference_costs
        deltas = {name: compared_costs[name] - reference_costs[name] for name in ("nominal", "pv10")}
        ordinary_native_reference = {
            "status": ordinary_reference_status,
            "passed": ordinary_reference_passed,
            "eligible": ordinary_reference_eligible,
            "reasons": deepcopy(ordinary_reference_reasons),
            "ev_target_met": ordinary_reference_target_met,
            "same_ev_delivery": ordinary_same_ev_delivery,
            "checks": {
                name: {key: check.get(key) for key in ("passed", "checked_minutes", "reasons", "peak_import_w", "minimum_battery_kwh", "final_battery_kwh", "final_ev_kwh", "validated_ev_target_kwh")}
                for name, check in ordinary_reference_checks.items()
                if isinstance(check, dict)
            },
        }
        reference_fingerprint = _digest(
            {
                "native_snapshot": native_snapshot,
                "reference_kind": reference_kind,
                "generated_reference_provenance": generated_reference_provenance,
                "ev_windows": reference_windows[0],
                "reference_charge_windows": reference_windows[1],
                "reference_charge_limits": reference_windows[2],
                "ordinary_native_reference": ordinary_native_reference,
                "reference_costs": reference_costs,
                "reference_checks": {
                    name: {key: check.get(key) for key in ("passed", "checked_minutes", "reasons", "horizon_energy_cost", "battery_cycle_kwh", "final_battery_kwh", "final_ev_kwh", "validated_ev_target_kwh")} for name, check in reference_checks.items()
                },
            }
        )
        comparison = {
            "status": "componentwise_improvement" if improved else "native_reference_alternative",
            "reference_kind": reference_kind,
            "reference_fingerprint": reference_fingerprint,
            "reference_charge_windows": deepcopy(reference_windows[1]),
            "reference_charge_limits": deepcopy(reference_windows[2]),
            "ordinary_native_reference": ordinary_native_reference,
            "generated_reference_provenance": deepcopy(generated_reference_provenance),
            "reference_costs": deepcopy(reference_costs),
            "reference_checks": {
                name: {key: check.get(key) for key in ("passed", "checked_minutes", "reasons", "horizon_energy_cost", "battery_cycle_kwh", "final_battery_kwh", "final_ev_kwh", "validated_ev_target_kwh")} for name, check in reference_checks.items()
            },
            "candidate_costs": deepcopy(compared_costs),
            "candidate_minus_reference": deltas,
            "componentwise_non_regression": all(deltas[name] <= 0.002 for name in ("nominal", "pv10")),
            "positive_improvement": improved,
            "battery_plan_improvement": improved,
            "improvement_floor": JOINT_COST_IMPROVEMENT_FLOOR,
            "extra_mode_switch_floor": JOINT_COST_EXTRA_SWITCH_FLOOR,
            "candidate_battery_mode_switches": candidate_switches,
            "reference_battery_mode_switches": reference_switches,
            "same_ev_delivery": same_ev_delivery,
            "same_ev_schedule": True,
            "native_reference_ev_target_met": True,
            "proposed_candidate_native_passed": candidate_passed,
            "comparison_basis": "raw_paired_native_horizon_cost_plus_cycle_cost_minus_terminal_soc_value",
            "search_scope": JOINT_COST_SEARCH_SCOPE,
        }
        if improved:
            accepted.append(
                {
                    "source": source,
                    "result": result,
                    "slots": slots,
                    "windows": candidate_windows,
                    "checks": candidate_checks,
                    "options": trial,
                    "commands": _candidate_commands(base, result, slots, candidate_windows),
                    "economic_comparison": comparison,
                    "sort_costs": candidate_costs,
                    "reference_result": reference_result,
                    "reference_windows": reference_windows,
                    "reference_checks": reference_checks,
                    "native_reference_snapshot": deepcopy(native_snapshot),
                    "generated_reference_provenance": deepcopy(generated_reference_provenance),
                }
            )
            attempt_record.update(economic_accepted=True, economic_comparison=deepcopy(comparison))
        else:
            if candidate_costs is None:
                attempt_record["native_reference_alternative"] = True
            else:
                attempt_record["economic_rejection"] = "no_material_battery_improvement"
            # Safe ordinary battery commands remain a first-class alternative for this exact EV schedule.
            alternative_comparison = deepcopy(comparison)
            alternative_comparison.update(
                status="native_reference_alternative",
                proposed_candidate_costs=deepcopy(candidate_costs),
                proposed_candidate_same_ev_delivery=same_ev_delivery,
                proposed_candidate_battery_mode_switches=candidate_switches,
                candidate_battery_mode_switches=reference_switches,
                candidate_costs=deepcopy(reference_costs),
                candidate_minus_reference={"nominal": 0.0, "pv10": 0.0},
                same_ev_delivery=True,
                same_ev_delivery_basis="selected_native_reference_versus_its_identical_ev_schedule",
                componentwise_non_regression=True,
                positive_improvement=False,
                battery_plan_improvement=False,
            )
            accepted.append(
                {
                    "source": "native_reference_alternative",
                    "result": reference_result,
                    "slots": slots,
                    "windows": reference_windows,
                    "checks": reference_checks,
                    "options": trial,
                    "commands": _candidate_commands(base, reference_result, slots, reference_windows),
                    "economic_comparison": alternative_comparison,
                    "sort_costs": reference_costs,
                    "reference_result": reference_result,
                    "reference_windows": reference_windows,
                    "reference_checks": reference_checks,
                    "native_reference_snapshot": deepcopy(native_snapshot),
                    "generated_reference_provenance": deepcopy(generated_reference_provenance),
                }
            )
        attempts.append(attempt_record)

    if not accepted:
        return None, attempts
    selected = _select_joint_cost_candidate(accepted, options)
    selected, continuity = _continuous_charge_alternative(base, selected)
    selected = {**selected, "economic_comparison": {**selected["economic_comparison"], "charge_continuity_attempt": continuity}}
    return selected, attempts


def _empty_report(status):
    """Build fresh, deliberately non-executable output; no stale schedule survives a failed run."""
    return {
        "status": status,
        "generated_at": _observation_clock().isoformat(),
        "ready_to_activate": False,
        "execution_enabled": False,
        "enforced": False,
        "actuator_signals_modified": False,
        "proposed_ev_windows": [],
        "proposed_charge_windows": [],
        "proposed_charge_limits": [],
        "proposed_discharge_power_limits": [],
        "native_checks": {},
    }


def _planner_failure_site(error):
    """Report only the deepest local planner frame, never paths, locals or exception text."""
    site = None
    frame = error.__traceback__
    while frame:
        module = frame.tb_frame.f_globals.get("__name__")
        if module in ("car_charging_plan", "car_charging_solver", "car_charging_replay", "power_readiness", "prediction"):
            site = "{}:{}:{}".format(module, frame.tb_frame.f_code.co_name, frame.tb_lineno)
        frame = frame.tb_next
    return site


def _log_failure(base, stage, error):
    """Identify programmer/transport failures without echoing private exception values."""
    try:
        base.log("Warn: EV shadow planner failed during {} ({} at {}); executable plan was not modified".format(stage, type(error).__name__, _planner_failure_site(error) or "unknown"))
    except Exception:
        pass


def _publish_report(base, report, publish):
    """A diagnostic publication or logger failure must not abort the native control cycle."""
    # The new per-run report owns its preview. Failed/disabled calculations
    # cannot inherit an earlier trajectory, and checks retain their original
    # validation schema rather than mixing presentation with acceptance.
    preview = {}
    for scenario, check in report.get("native_checks", {}).items():
        rows = check.pop("_preview_rows", None)
        if rows:
            preview[scenario] = rows
    if set(preview) == {"nominal", "pv10"}:
        report["preview"] = preview
    base.car_charging_report = report
    # Report one selected adjustment or terminal conflict, not every search trial.
    readiness = report.get("power_readiness")
    adjustment = readiness.get("window_adjustment") if isinstance(readiness, dict) else None
    conflict = report.get("readiness_window_conflict")
    if adjustment or conflict:
        try:
            base.log("Info: EV readiness window {} {}".format("conflict" if conflict else "adjusted", conflict or adjustment))
        except Exception:
            pass
    if publish:
        try:
            # Keep the full replay in memory for the read-only web page, not
            # duplicated into HA's recorder on every calculation.
            from car_charging_publish import publish_car_charging_report

            publish_car_charging_report(base, report)
        except Exception as exc:
            report["publication_failed"] = True
            _log_failure(base, "publication", exc)


def _current_household_readiness(base, settings):
    """Keep an opted-in domestic buffer eligible for any current or upcoming cheap band."""
    from power_readiness import cheap_readiness_periods, readiness_enabled

    if settings.get("household_fallback") is not True or not readiness_enabled(base):
        return False
    slots = [SimpleNamespace(start_min=minute, duration_min=5) for minute in range(0, base.forecast_minutes, 5)]
    periods = cheap_readiness_periods(base, slots)
    observed_minute = (_observation_clock() - base.midnight_utc).total_seconds() / 60
    return any(period["end"] > observed_minute for period in periods)


def evaluate_car_charging(base, publish=True, *, retry_observed=False):
    """Evaluate a candidate; only explicit apply may stage it for later native execution."""
    from power_readiness import ReadinessWindowConflict

    settings = read_car_charging_config(base)
    previous_report = getattr(base, "car_charging_report", None)
    previous = getattr(base, "car_charging_pending", None)
    if retry_observed and isinstance(previous, dict):
        # A staged plan is not the observed inverter schedule.
        # Check the original proposal against the live receipt and both forecasts again.
        previous = previous.get("observed_proposal", previous)
    if (isinstance(settings, dict) and settings.get("mode") == "apply") or previous is not None:
        # A previous successful candidate cannot survive a failed calculation.
        base.car_charging_pending = None
    report = _empty_report("invalid_input")
    stage = "configuration"
    try:
        if settings is not None and type(settings.get("household_economic_fallback", False)) is not bool:
            raise ValueError("Household economic fallback must be boolean")
        if settings is not None and settings.get("household_economic_fallback") and settings.get("household_fallback") is not True:
            raise ValueError("Household economic fallback requires household handback opt-in")
        from car_charging_policy import household_reason

        planning_evidence = {}
        reason = household_reason(base, planning_evidence=planning_evidence)
        if reason:
            from power_readiness import readiness_enabled

            if settings.get("household_fallback") is True and (settings.get("household_economic_fallback") is True or readiness_enabled(base)):
                from car_charging_household import evaluate_household_fallback

                report = evaluate_household_fallback(base, settings, reason)
            else:
                report = _empty_report("household_fallback")
                report.update(execution_reason=reason, requested_mode="apply", ev_available=False, household_executor="native", ev_soc_not_required=True)
                if planning_evidence:
                    report["recurring_evidence"] = {"status": planning_evidence["status"], "latest_deadline": planning_evidence.get("latest_deadline")}
                    from car_charging_arrival import arrival_evidence

                    report["arrival_forecast"] = arrival_evidence(base)
            from car_charging_arrival import conditional_ev_demand

            report["ev_withdrawal_reason"] = reason
            forecast = conditional_ev_demand(base, planning_evidence, _observation_clock())
            if forecast and isinstance(report, dict):
                report["conditional_ev_demand"] = forecast
                # Domestic replay may republish its detached report; do not touch any commands or slots.
                pending = getattr(base, "car_charging_pending", None)
                if isinstance(pending, dict) and pending.get("domestic_only") is True and isinstance(pending.get("report"), dict):
                    pending["report"]["conditional_ev_demand"] = deepcopy(forecast)
            _publish_report(base, report, publish)
            return report
        options = _options(base)
        if options is None:
            if getattr(base, "car_charging_report", None):
                report = _empty_report("disabled")
                _publish_report(base, report, publish)
            return None
        stage = "evidence"
        model_base = base
        execution_requirements = []
        if options.get("manual_metered") or (options["control_model"] == "deye_tou" and options["mode"] == "shadow"):
            model_base = copy(base)
        if options.get("manual_metered"):
            # Only the solver copy represents AC-session progress, not the physical pack.
            model_base.car_charging_battery_size = list(base.car_charging_battery_size)
            model_base.car_charging_battery_size[0] = max(base.car_charging_battery_size[0], options["ev_target_kwh"])
            model_base.car_charging_limit = list(base.car_charging_limit)
            model_base.car_charging_limit[0] = options["ev_target_kwh"]
        if options["control_model"] == "deye_tou" and options["mode"] == "shadow":
            # A counterfactual MODEL, never a capability override on the actual
            # inverter. The separate DEYE adapter defines these ToU actions;
            # its commissioning and native command equivalence remain gates.
            model_base.set_charge_freeze = True
            model_base.set_discharge_during_charge = True
            model_base.set_charge_low_power = False
            model_base.export_limit = 0
            execution_requirements = ["deye_hardware_commissioning", "standing_hardware_current_limits", "native_executor_equivalence", "connection_and_session_permission", "tou_table_validation"]
        observed_soc = (options["confirmed_observation"] or {}).get("ev_soc", options["ev_soc"])
        evidence = {
            "vehicle_finishing": (options["confirmed_observation"] or {}).get("vehicle_finishing", False),
            "ev_initial_state": {
                "initially_on": options["initially_on"],
                "initial_off_minutes": options["initial_off_minutes"],
                "ev_soc_kwh": observed_soc,
                "ev_soc_source": options["ev_soc_source"],
                **options["entity_observations"],
            },
            "ready_to_activate": False,
            "control_model": options["control_model"],
            "grid_charge_support_w": options["grid_charge_support_w"],
            "ev_charging_priority": options.get("requested_ev_charging_priority", options["ev_charging_priority"]),
            "effective_ev_charging_priority": options["ev_charging_priority"],
            "ev_ready_at": options.get("ready_at"),
            "ev_deadline_grace_active": options.get("deadline_grace_active", False),
            "readiness_now_override": options.get("readiness_now_override", False),
            "battery_min_window_minutes": options["battery_min_window_minutes"],
            "forecast_plan_hours": getattr(base, "forecast_plan_hours", 48),
            "battery_window_initial_mode": options["initial_window_mode"],
            "battery_window_remaining_minutes": options["initial_window_remaining_minutes"],
            "battery_window_policy": "minimum_mode_duration_no_silent_relaxation_safety_gates_take_precedence",
            "self_consumption_first": options["self_consumption_first"],
            "grid_charge_support_convention": "charge_request_with_load_priority_and_bounded_battery_support" if options["grid_charge_support_w"] else "disabled",
            "confirmed_observation": options["confirmed_observation"],
            "recurring_evidence": options["recurring_evidence"],
            "counterfactual_controls": options["control_model"] == "deye_tou" and options["mode"] == "shadow",
            "requested_mode": options["mode"],
            "activation_requirements": execution_requirements,
            "manual_domestic_floor_slots": len(base.all_active_keep),
            "model_export_limit_w": model_base.export_limit * 60000,
            "planning_reference_at": options["planning_reference_at"],
            "observations_checked_at": options["observations_checked_at"],
            "soc_observed_at": options["soc_observed_at"],
            "soc_observation_age_minutes": options["soc_observation_age_minutes"],
            "planning_alignment_seconds": options["planning_alignment_seconds"],
            "initial_battery_soc_kwh": base.soc_kw,
            "requested_ev_target_kwh": options["ev_target_kwh"],
            "requested_ev_ac_target_kwh": options.get("ev_ac_target_kwh"),
            "ev_metered_ac_kwh": (options.get("confirmed_observation") or {}).get("ev_metered_ac_kwh"),
            "ev_departure_at": (options["settings"] or {}).get("session", {}).get("departure"),
            "session_closed": options["departure_passed"],
            "ev_session_renewed": False,
        }
        if options["departure_passed"]:
            # A house-only continuation is not evidence of an EV deadline met.
            # Keep the actual measured SOC; never invent a full/zero EV value.
            evidence["observed_ev_target_met"] = None if options["ev_soc"] is None or options["ev_soc_source"] in ("closed_session_baseline", "manual_metered_ac_estimate") else options["ev_soc"] >= options["ev_target_kwh"]
            evidence["target_met_by_departure"] = None
        blockers = _collect_blockers(model_base, options)
        stale_hypothesis = options["mode"] == "shadow" and options["allow_stale_shadow_soc"] and options["stale_soc"] is not None and blockers == ["soc_entity_stale_or_future"] and not options["departure_passed"]
        if stale_hypothesis:
            # Preserve the freshness failure. This is a separately labelled
            # mathematical scenario, not a replacement live observation.
            options = {**options, "ev_soc": options["stale_soc"], "ev_soc_source": "stale_entity_assumption"}
            evidence["uses_stale_soc_assumption"] = True
            evidence["input_blockers"] = list(blockers)
            evidence["activation_requirements"] = [*evidence["activation_requirements"], "fresh_ev_soc_observation"]
            evidence["ev_initial_state"] = {**evidence["ev_initial_state"], "ev_soc_kwh": options["ev_soc"], "ev_soc_source": options["ev_soc_source"]}
        # Always surface the entity observations even when topology blockers
        # gate the solver. Missing optional entities are reported explicitly
        # instead of being silently assumed away.
        entity_observations = options.get("entity_observations", {})
        if options["departure_passed"] and not options["house_only"]:
            report = _empty_report("departure_passed")
            report.update(evidence)
            report["observed_ev_target_met"] = None if options["ev_soc"] is None or options["manual_metered"] else options["ev_soc"] >= options["ev_target_kwh"]
            report["target_met_by_departure"] = None
            report["reason"] = "Dated session closed; a later SOC reading cannot prove the departure target was met on time"
            _publish_report(base, report, publish)
            return report
        if blockers and not stale_hypothesis:
            report = _empty_report("unsupported")
            report["execution_blockers"] = list(blockers)
            report["reason"] = "Shadow planner is not configured for the current evidence set"
            report.update(evidence)
            report["entity_observations"] = entity_observations
            _publish_report(base, report, publish)
            return report
        stage = "forecast"
        report.update(evidence)
        _forecast_inputs(model_base, options)
        stage = "solver"
        joint_cost_mode = options["mode"] == "apply" and options["ev_charging_priority"] == "cost"
        native_snapshot = None
        if joint_cost_mode:
            from car_charging_household import _snapshot_native_plan

            native_snapshot = _snapshot_native_plan(base)
        observed = _now_observed_schedule(model_base, options, previous) if options["ev_charging_priority"] == "now" else None
        continuous = _now_replay_schedule(model_base, options, observed)
        result, slots = continuous[:2] if continuous is not None else build_candidate(model_base, options)
        configured_candidate = (result, slots)
        continuous_attempts = []
        if continuous is not None:
            report["ev_run_strategy"] = "immediate_revalidated_schedule"
            report["priority_selection_reason"] = "observed_commands_passed_fresh_paired_replay"
        elif options["grid_charge_support_w"]:
            continuous, continuous_attempts = _continuous_grid_support_shadow(model_base, options)
            report["continuous_block_attempts"] = [{key: value for key, value in attempt.items() if key != "_candidate"} for attempt in continuous_attempts]
            if continuous is not None:
                result, slots = continuous[:2]
            report["ev_run_strategy"] = "single_continuous_block_preferred_no_restart_calibration" if continuous is not None else "ordinary_bounded_search"
            if options["ev_charging_priority"] == "asap":
                report["ev_run_strategy"] = "next_solar_or_cheaper_opportunity" if continuous is not None else "asap_deadline_fallback_bounded_search"
            elif options["ev_charging_priority"] == "now":
                report["ev_run_strategy"] = "immediate_paired_continuous_block" if continuous is not None else "immediate_start_required_bounded_search"
                if any(attempt.get("selected") and attempt.get("initial_run_minutes") for attempt in continuous_attempts):
                    report["ev_run_strategy"] = "immediate_paired_prefix_with_safe_restarts"
            elif options["ev_charging_priority"] == "solar":
                report["ev_run_strategy"] = "solar_surplus_only"
            elif continuous is not None:
                report["ev_run_strategy"] = "lowest_validated_coupled_cost_found"
            report["priority_selection_reason"] = next((attempt["priority_reason"] for attempt in report["continuous_block_attempts"] if attempt.get("selected")), "bounded_search_fallback")
        if options["control_model"] == "deye_solarman":
            report["supported_battery_modes"] = ["demand", "charge"]
            selected_search = next((attempt for attempt in report.get("continuous_block_attempts", []) if attempt.get("selected")), {})
            report["configured_search_beam_width"] = options["beam"]
            report["search_beam_attempts"] = [] if result.status == "revalidated" else [{"beam_width": selected_search.get("beam_width", options["beam"]), "solver_status": result.status}]
            if not result.actions and options["beam"] < 512 and not joint_cost_mode:
                # A bounded search miss is not infeasibility. One explicit, reported
                # retry retains the exact capabilities/inputs and stays within the cap.
                retry_options = {**options, "beam": 512}
                result, slots = build_candidate(model_base, retry_options)
                report["search_beam_attempts"].append({"beam_width": 512, "solver_status": result.status})
            _validate_candidate_modes(options, result)
            if observed is not None and result.actions and result.status != "revalidated":
                # The old EV schedule may now overlap a future peak. Try the
                # newly selected EV pauses before changing live inverter rows.
                stable = _now_replay_schedule(model_base, options, observed, replacement=result)
                if stable is not None:
                    continuous = stable
                    result, slots = stable[:2]
                    report["priority_selection_reason"] = "new_ev_schedule_with_revalidated_battery_controls"
        economic_selected = None
        economic_attempts = []
        cost_partial_target = None
        if joint_cost_mode:
            stage = "paired_economics"
            economic_selected, economic_attempts = _search_joint_cost_candidates(model_base, options, native_snapshot, configured_candidate, continuous_attempts)
            if economic_selected is None and options.get("manual_metered") and settings.get("ev_partial_target_authorised") is True and options["grid_charge_support_w"] and not result.actions:
                # The full target no longer fits. A partial schedule still has
                # to beat or match its own safe native COST reference.
                partial, report["partial_search_attempts"] = _best_effort_shadow(model_base, options)
                if partial:
                    trial = copy(model_base)
                    trial.car_charging_limit = list(model_base.car_charging_limit)
                    trial.car_charging_limit[0] = partial[4]
                    selected, attempts = _search_joint_cost_candidates(trial, {**options, "forecast_basis": "envelope"}, native_snapshot, partial[:2], [])
                    economic_attempts.extend(attempts)
                    if selected and all(partial[4] - 0.002 <= check["final_ev_kwh"] < options["ev_target_kwh"] - 0.002 for check in selected["checks"].values()):
                        economic_selected = selected
                        cost_partial_target = partial[4]
            if economic_selected is None:
                report.update(
                    status="economic_rejected",
                    execution_reason="no_eligible_paired_economic_candidate",
                    reason="COST execution requires a complete safe paired native reference and material per-scenario improvement, or its safe native alternative",
                    joint_economic_search_attempts=economic_attempts,
                    native_reference_status="unavailable" if native_snapshot is None else "unsafe_or_incomplete_or_not_materially_better",
                    search_scope=JOINT_COST_SEARCH_SCOPE,
                    execution_enabled=False,
                    ready_to_activate=False,
                    bounded_search=True,
                )
                # COST exits here, before the ordinary no-plan path. An EV that
                # cannot start below restart SOC must not veto an OFF-EV buffer.
                readiness_fallback = _current_household_readiness(base, settings)
                if settings.get("household_fallback") is True and (settings.get("household_economic_fallback") is True or readiness_fallback):
                    from car_charging_household import evaluate_household_fallback

                    fallback_report = evaluate_household_fallback(base, settings, "joint_candidate_economic_rejected")
                    if isinstance(fallback_report, dict):
                        if readiness_fallback:
                            fallback_report["ev_priority_attempt"] = {"requested": options.get("requested_ev_charging_priority", options["ev_charging_priority"]), "effective": options["ev_charging_priority"]}
                        fallback_report["joint_candidate_rejection"] = {
                            "status": report["status"],
                            "execution_reason": report["execution_reason"],
                            "native_reference_status": report["native_reference_status"],
                            "search_scope": report["search_scope"],
                            "search_beam_attempts": deepcopy(report.get("search_beam_attempts", [])),
                            "joint_economic_search_attempts": deepcopy(economic_attempts),
                        }
                        pending = getattr(base, "car_charging_pending", None)
                        if isinstance(pending, dict) and pending.get("domestic_only") is True:
                            pending["report"] = deepcopy(fallback_report)
                        report = fallback_report
                _publish_report(base, report, publish)
                return report
            result = economic_selected["result"]
            slots = economic_selected["slots"]
            windows = economic_selected["windows"]
            checks = economic_selected["checks"]
            options = economic_selected["options"]
            report["economic_comparison"] = deepcopy(economic_selected["economic_comparison"])
            report["selected_candidate_source"] = economic_selected["source"]
            report["joint_economic_search_attempts"] = economic_attempts
            report["search_beam_attempts"] = [
                {
                    "source": attempt.get("source"),
                    "beam_width": attempt.get("beam_width"),
                    "solver_status": attempt.get("solver_status"),
                    "native_passed": attempt.get("native_passed"),
                    "native_reasons": attempt.get("native_reasons"),
                    "reference_passed": attempt.get("reference_passed"),
                    "reference_reasons": attempt.get("reference_reasons"),
                    "economic_rejection": attempt.get("economic_rejection"),
                    "economic_accepted": attempt.get("economic_accepted"),
                }
                for attempt in economic_attempts
            ]
        if result.actions:
            if economic_selected is not None:
                selected_basis = options.get("forecast_basis", "envelope")
                attempts = economic_attempts
            else:
                stage = "native_replay"
                windows, checks = continuous[2:] if continuous is not None else _replay_candidate(model_base, options, result, slots)
                selected_basis = "envelope" if continuous is not None else "nominal"
                attempts = [{"forecast_basis": selected_basis, "solver_status": result.status, "native_passed": all(check["passed"] for check in checks.values())}]
            if economic_selected is None and options["control_model"] in ("deye_tou", "deye_solarman") and not attempts[0]["native_passed"]:
                # One bounded retry uses the forecast envelope and PV10 charge
                # delivery assumption. Native nominal AND PV10 still validate
                # the same full-rate commands; this is not charge modulation.
                retry_options = {**options, "forecast_basis": "envelope"}
                retry_result, retry_slots = build_candidate(model_base, retry_options)
                _validate_candidate_modes(options, retry_result)
                retry_checks = {}
                if options["control_model"] == "deye_solarman" and not retry_result.actions and retry_options["beam"] < 512:
                    attempts.append({"forecast_basis": "envelope", "beam_width": retry_options["beam"], "solver_status": retry_result.status, "native_passed": False})
                    retry_options = {**retry_options, "beam": 512}
                    retry_result, retry_slots = build_candidate(model_base, retry_options)
                    _validate_candidate_modes(options, retry_result)
                if retry_result.actions:
                    retry_windows, retry_checks = _replay_candidate(model_base, retry_options, retry_result, retry_slots)
                    result, slots, windows, checks = retry_result, retry_slots, retry_windows, retry_checks
                    selected_basis = "envelope"
                attempts.append({"forecast_basis": "envelope", "beam_width": retry_options["beam"], "solver_status": retry_result.status, "native_passed": bool(retry_checks) and all(check["passed"] for check in retry_checks.values())})
                if options["mode"] == "shadow" and options["control_model"] == "deye_solarman" and not all(check["passed"] for check in checks.values()):
                    # Different finite pruning orders can lose different valid paths.
                    # Recover once with the established order; never relax replay gates.
                    fallback_options = {**options, "forecast_basis": "envelope", "economic_diversity": False}
                    fallback_result, fallback_slots = build_candidate(model_base, fallback_options)
                    fallback_checks = {}
                    if fallback_result.actions:
                        _validate_candidate_modes(options, fallback_result)
                        fallback_windows, fallback_checks = _replay_candidate(model_base, fallback_options, fallback_result, fallback_slots)
                        if all(check["passed"] for check in fallback_checks.values()):
                            result, slots, windows, checks = fallback_result, fallback_slots, fallback_windows, fallback_checks
                            selected_basis = "envelope"
                    attempts.append(
                        {
                            "forecast_basis": "envelope",
                            "beam_width": options["beam"],
                            "pruning_order": "established",
                            "solver_status": fallback_result.status,
                            "native_passed": bool(fallback_checks) and all(check["passed"] for check in fallback_checks.values()),
                        }
                    )
        partial_authorised = options["mode"] == "apply" and settings.get("ev_partial_target_authorised") is True and bool(options["grid_charge_support_w"])
        partial_search = None
        if not result.actions or (economic_selected is None and checks and not all(check["passed"] for check in checks.values())):
            recovery_retry = _deferred_ev_soc_recovery_retry(base, options, previous_report)
            # A full target that starts later cannot displace an authorised NOW
            # start. Reuse the paired search in the normal partial staging path.
            if recovery_retry and partial_authorised and options["ev_charging_priority"] == "now":
                stage = "partial_shadow_search"
                partial_search = _best_effort_shadow(model_base, options)
            if recovery_retry and (partial_search is None or partial_search[0] is None):
                report["deferred_ev_fallback_attempted"] = True
                stage = "native_replay"
                fallback = _deferred_ev_fallback_candidate(model_base, options, recovery_retry=True)
                if fallback is not None:
                    result, slots, windows, checks, options, fallback_report = fallback
                    attempts = fallback_report["deferred_ev_fallback_attempts"]
                    selected_basis = "envelope"
                    report.update(fallback_report)
        if not result.actions:
            report["status"] = "conditional_no_plan_found" if stale_hypothesis else "no_plan_found"
            report["execution_blockers"] = list(blockers)
            report["entity_observations"] = entity_observations
            report["initial_execution_state_assumption"] = "relay_value_and_elapsed_off_time" if options["entity_config"]["relay_entity"] else "assumed_off_for_minimum_cooldown_no_relay"
        else:
            from car_charging_replay import discharge_limit_w

            power_limits = []
            command_steps = []
            for action, slot in zip(result.actions, slots):
                power = discharge_limit_w(model_base, action)
                command_steps.append(
                    {
                        "start": model_base.minutes_now + slot.start_min,
                        "end": model_base.minutes_now + slot.start_min + slot.duration_min,
                        "target_soc": (
                            next(
                                (round(limit * 100 / model_base.soc_max) for window, limit in zip(windows[1], windows[2]) if window["start"] <= model_base.minutes_now + slot.start_min < window["end"]),
                                0,
                            )
                            if action.battery_mode == "charge"
                            else 0
                        ),
                        "freeze": action.battery_mode == "hold",
                        "power_w": power,
                        "ev_on": action.ev_action == "on",
                    }
                )
                if power is not None:
                    power_limits.append({"start": model_base.minutes_now + slot.start_min, "end": model_base.minutes_now + slot.start_min + slot.duration_min, "power_w": power})
            command_check = {"available": False, "passed": False, "reason": "Optional local DEYE adapter/mapping is not installed"}
            if options["control_model"] == "deye_tou" and base.args.get("deye_shadow"):
                try:
                    from deye_local_shadow import check_plan_deye_commands

                    command_check = check_plan_deye_commands(base, command_steps)
                except ImportError as exc:
                    command_check["reason"] = "Local DEYE command-check module is unavailable or incompatible"
                    command_check["error_type"] = type(exc).__name__
            report.update(
                status=("conditional_" if stale_hypothesis else "") + ("candidate" if all(check["passed"] for check in checks.values()) else "native_rejected"),
                proposed_ev_windows=windows[0],
                proposed_charge_windows=windows[1],
                proposed_charge_limits=windows[2],
                native_checks=checks,
                search_attempts=attempts,
                proposed_discharge_power_limits=power_limits,
                deye_command_check=command_check,
                solver_forecast_basis=selected_basis,
                solver_objective=getattr(result, "total_cost", None),
                solver_grid_cost=(sum(action.grid_import_kwh * action.import_price - action.grid_export_kwh * action.export_price for action in result.actions) if all(hasattr(action, "grid_import_kwh") for action in result.actions) else None),
                cost_unit=base.currency_symbols[1],
                cost_convention="solver_objective_includes_cycle_cost_and_terminal_credit; native_horizon_energy_cost_excludes_both_and_standing_charge",
                ev_window_convention="full_step_power_reservation_not_partial_target_energy",
                charge_limit_convention=(
                    "power_readiness_overlaid_targets_paired_native_replay"
                    if getattr(result, "power_readiness", {}).get("active")
                    else (
                        "generated_low_rates_window_targets_at_or_above_reserve_paired_native_replay"
                        if economic_selected is not None and economic_selected["source"] == "native_reference_alternative" and economic_selected["economic_comparison"]["reference_kind"] == "generated_fixed_ev_low_rates_native_window_reference"
                        else "solver_charge_run_peak_guarded_ceil_plus_one_percentage_point_then_paired_native_replay" if windows[1] else "no_charge_windows"
                    )
                ),
                initial_execution_state_assumption="relay_value_and_elapsed_off_time" if options["entity_config"]["relay_entity"] else "assumed_off_for_minimum_cooldown_no_relay",
                ev_initial_state={
                    "initially_on": options["initially_on"],
                    "initial_off_minutes": options["initial_off_minutes"],
                    "elapsed_minutes_since_relay_change": options["elapsed_minutes_since_relay_change"],
                    "ev_soc_source": options["ev_soc_source"],
                    "ev_soc_kwh": observed_soc if options["confirmed_observation"] else options["ev_soc"],
                },
                entity_observations=entity_observations,
                solver_ev_ac_kwh=getattr(getattr(result, "diagnostics", None), "ev_delivered_total_kwh", sum(window.get("kwh", 0) for window in windows[0])),
                solver_pv_curtailed_kwh=getattr(getattr(result, "diagnostics", None), "pv_curtailed_total_kwh", None),
                bounded_search=True,
                execution_blockers=list(blockers),
            )
            if result.status == "revalidated":
                report["charge_limit_convention"] = "observed_ceiling_with_current_readiness_and_paired_native_replay"
            report["power_readiness"] = deepcopy(getattr(result, "power_readiness", {"active": False}))
            if economic_selected is not None:
                report["cost_convention"] = "paired_raw_nominal_pv10_horizon_energy_plus_battery_cycle_cost_minus_terminal_soc_value; positive_floor_and_per_scenario_non_regression"
            if options["grid_charge_support_w"] and all(check["passed"] for check in checks.values()):
                delivered = min(check["final_ev_kwh"] for check in checks.values())
                requested = model_base.car_charging_limit[0]
                report.update(
                    requested_ev_target_kwh=requested,
                    requested_ev_target_percent=requested * 100 / model_base.car_charging_battery_size[0],
                    ev_departure_at=options["settings"]["session"]["departure"] if options["settings"] else read_car_charging_config(base)["session"]["departure"],
                    planning_ev_target_kwh=requested,
                    planned_ev_kwh_by_departure=min(delivered, model_base.car_charging_battery_size[0]),
                    planned_ev_percent_by_departure=min(100, delivered * 100 / model_base.car_charging_battery_size[0]),
                    requested_ev_target_met=delivered >= requested - 0.002,
                    ev_target_shortfall_kwh=max(0, requested - delivered),
                )
            if options["mode"] == "apply" and report["status"] == "candidate":
                from car_charging_execute import execution_fingerprint, command_fingerprint

                if windows[0] and report.get("requested_ev_target_met") and not report.get("vehicle_finishing"):
                    report["ev_window_end_at"] = (base.midnight_utc + timedelta(minutes=windows[0][-1]["end"])).isoformat()
                report["apply_candidate_staged"] = True
                pending = {
                    "report": deepcopy(report),
                    "options": deepcopy(options),
                    "commands": deepcopy(command_steps),
                    "ev_windows": deepcopy(windows[0]),
                    "initial_battery_soc_kwh": base.soc_kw,
                    "fingerprint": execution_fingerprint(base),
                }
                if options["grid_charge_support_w"] or economic_selected is not None:
                    pending["command_fingerprint"] = command_fingerprint(command_steps)
                    pending["replay_inputs"] = deepcopy((result, slots, windows))
                if observed is not None and options.get("recurring_evidence"):
                    # Keep at most one in-memory hint; never chain candidates or receipts.
                    pending["observed_proposal"] = {key: previous[key] for key in ("report", "commands", "replay_inputs", "fingerprint", "command_fingerprint")}
                if economic_selected is not None:
                    from car_charging_execute import economic_evidence_fingerprint, economic_generation_id, economic_input_fingerprint, economic_plan_fingerprint

                    comparison = report["economic_comparison"]
                    reference_snapshot = economic_selected["native_reference_snapshot"]
                    reference_fingerprint = comparison["reference_fingerprint"]
                    input_fingerprint = economic_input_fingerprint(base, options, reference_snapshot)
                    generation_id = economic_generation_id(base, options, reference_snapshot, reference_fingerprint)
                    command_hash = command_fingerprint(command_steps)
                    plan_fingerprint = economic_plan_fingerprint(command_steps, windows, checks, result.actions)
                    evidence = {
                        "generation_id": generation_id,
                        "command_fingerprint": command_hash,
                        "plan_fingerprint": plan_fingerprint,
                        "reference_fingerprint": reference_fingerprint,
                        "candidate_costs": deepcopy(comparison["candidate_costs"]),
                        "reference_costs": deepcopy(comparison["reference_costs"]),
                        "input_fingerprint": input_fingerprint,
                    }
                    evidence["evidence_fingerprint"] = economic_evidence_fingerprint(
                        generation_id,
                        command_hash,
                        plan_fingerprint,
                        reference_fingerprint,
                        evidence["candidate_costs"],
                        evidence["reference_costs"],
                        input_fingerprint,
                    )
                    comparison.update(generation_id=generation_id, plan_fingerprint=plan_fingerprint, command_fingerprint=command_hash, input_fingerprint=input_fingerprint, accepted=True, evidence=deepcopy(evidence))
                    if cost_partial_target is not None:
                        from car_charging_policy import partial_fingerprint, partial_metadata_valid

                        report.update(status="partial_candidate", planning_ev_target_kwh=cost_partial_target, partial_target_authorised=True)
                        if not partial_metadata_valid(base, report):
                            raise ValueError("Inconsistent partial COST evidence")
                        pending["partial_fingerprint"] = partial_fingerprint(report)
                    pending.update(economic_evidence=deepcopy(evidence), native_reference_snapshot=deepcopy(reference_snapshot))
                    if economic_selected.get("generated_reference_provenance") is not None:
                        pending["generated_reference_provenance"] = deepcopy(economic_selected["generated_reference_provenance"])
                    pending["report"] = deepcopy(report)
                base.car_charging_pending = pending
        if (options["mode"] == "shadow" or partial_authorised) and report["status"] in ("no_plan_found", "conditional_no_plan_found", "native_rejected", "conditional_native_rejected"):
            stage = "partial_shadow_search"
            partial, partial_attempts = partial_search if partial_search is not None else _best_effort_shadow(model_base, options)
            report["partial_search_attempts"] = partial_attempts
            if partial is not None:
                result, slots, windows, checks, planning_target, delivered = partial
                if partial_authorised and options["ev_charging_priority"] in ("asap", "now", "solar"):
                    partial_base = copy(model_base)
                    partial_base.car_charging_limit = list(model_base.car_charging_limit)
                    partial_base.car_charging_limit[0] = planning_target
                    continuous, partial_block_attempts = _continuous_grid_support_shadow(partial_base, options)
                    report["partial_continuous_block_attempts"] = [{key: value for key, value in attempt.items() if key != "_candidate"} for attempt in partial_block_attempts]
                    if continuous is not None:
                        result, slots, windows, checks = continuous
                        delivered = min(check["final_ev_kwh"] for check in checks.values())
                        report["ev_run_strategy"] = {"now": "immediate_paired_partial_continuous_block", "asap": "next_opportunity_partial_continuous_block", "solar": "solar_surplus_only_partial_block"}[options["ev_charging_priority"]]
                        report["priority_selection_reason"] = next(attempt["priority_reason"] for attempt in report["partial_continuous_block_attempts"] if attempt.get("selected"))
                requested = model_base.car_charging_limit[0]
                target_met = delivered >= requested - 0.002
                report.update(
                    full_target_search_status=report["status"],
                    status=("conditional_" if stale_hypothesis else "") + ("candidate" if target_met else "partial_candidate"),
                    proposed_ev_windows=windows[0],
                    proposed_charge_windows=windows[1],
                    proposed_charge_limits=windows[2],
                    native_checks=checks,
                    proposed_discharge_power_limits=[],
                    solver_forecast_basis="envelope",
                    solver_objective=result.total_cost,
                    solver_grid_cost=sum(action.grid_import_kwh * action.import_price - action.grid_export_kwh * action.export_price for action in result.actions),
                    requested_ev_target_kwh=requested,
                    requested_ev_target_percent=requested * 100 / model_base.car_charging_battery_size[0],
                    ev_departure_at=options["settings"]["session"]["departure"] if options["settings"] else read_car_charging_config(base)["session"]["departure"],
                    planning_ev_target_kwh=planning_target,
                    planned_ev_kwh_by_departure=delivered,
                    planned_ev_percent_by_departure=delivered * 100 / model_base.car_charging_battery_size[0],
                    requested_ev_target_met=target_met,
                    ev_target_shortfall_kwh=max(0, requested - delivered),
                    partial_plan_convention="best_paired_validated_ev_delivery_found_not_maximum_reachability_proof",
                    solver_ev_ac_kwh=result.diagnostics.ev_delivered_total_kwh,
                    solver_pv_curtailed_kwh=result.diagnostics.pv_curtailed_total_kwh,
                    bounded_search=True,
                    execution_enabled=False,
                    enforced=False,
                    actuator_signals_modified=False,
                    execution_blockers=list(blockers),
                    ev_initial_state={**evidence["ev_initial_state"], "ev_soc_source": options["ev_soc_source"]},
                    charge_limit_convention="paired_native_replay_window_peak_plus_one_percentage_point_revalidated",
                    cost_unit=base.currency_symbols[1],
                    cost_convention="solver_objective_includes_cycle_cost_and_terminal_credit; native_horizon_energy_cost_excludes_both_and_standing_charge",
                    ev_window_convention="full_step_power_reservation_not_partial_target_energy",
                    entity_observations=entity_observations,
                )
                if partial_authorised:
                    from car_charging_policy import partial_fingerprint, partial_metadata_valid
                    from car_charging_execute import execution_fingerprint, command_fingerprint

                    report["partial_target_authorised"] = True
                    if not partial_metadata_valid(base, report):
                        raise ValueError("Inconsistent partial replay evidence")
                    commands = []
                    for action, slot in zip(result.actions, slots):
                        target = next((round(limit * 100 / base.soc_max) for window, limit in zip(windows[1], windows[2]) if window["start"] <= base.minutes_now + slot.start_min < window["end"]), 0)
                        commands.append(
                            {
                                "start": base.minutes_now + slot.start_min,
                                "end": base.minutes_now + slot.start_min + slot.duration_min,
                                "target_soc": target if action.battery_mode == "charge" else 0,
                                "freeze": False,
                                "power_w": None,
                                "ev_on": action.ev_action == "on",
                            }
                        )
                    report["apply_candidate_staged"] = True
                    base.car_charging_pending = {
                        "report": deepcopy(report),
                        "options": deepcopy(options),
                        "commands": commands,
                        "ev_windows": deepcopy(windows[0]),
                        "initial_battery_soc_kwh": base.soc_kw,
                        "fingerprint": execution_fingerprint(base),
                        "command_fingerprint": command_fingerprint(commands),
                        "replay_inputs": deepcopy((result, slots, windows)),
                        "partial_fingerprint": partial_fingerprint(report),
                    }
        if options["ev_charging_priority"] == "solar" and not options.get("house_only"):
            report["solar_policy"] = "conservative_household_surplus_only_with_fresh_meter_gate_no_grid_or_battery_ev_fallback"
            if report["status"] in ("no_plan_found", "conditional_no_plan_found", "native_rejected", "conditional_native_rejected"):
                requested = model_base.car_charging_limit[0]
                report.update(
                    reason="No paired-safe solar-only EV delivery was validated; waiting for surplus without grid fallback",
                    requested_ev_target_kwh=requested,
                    requested_ev_target_percent=requested * 100 / base.car_charging_battery_size[0],
                    planned_ev_kwh_by_departure=options["ev_soc"],
                    planned_ev_percent_by_departure=options["ev_soc"] * 100 / base.car_charging_battery_size[0],
                    requested_ev_target_met=options["ev_soc"] >= requested - 0.002,
                    ev_target_shortfall_kwh=max(0, requested - options["ev_soc"]),
                    priority_selection_reason="solar_surplus_not_validated",
                )
        if options["ev_charging_priority"] == "now" and not options.get("house_only") and options["ev_soc"] < model_base.car_charging_limit[0] - 0.002:
            if report["status"] in ("no_plan_found", "conditional_no_plan_found", "native_rejected", "conditional_native_rejected"):
                report["ev_run_strategy"] = "immediate_start_not_validated"
                report["execution_blockers"] = [*report.get("execution_blockers", []), "immediate_start_not_validated"]
                report["reason"] = "No paired-safe EV start was validated for the current control interval; NOW does not defer the start"
        readiness_fallback = False
        if options["mode"] == "apply" and report["status"] in ("no_plan_found", "native_rejected"):
            readiness_fallback = _current_household_readiness(base, settings)
        if options["mode"] == "apply" and settings.get("household_fallback") is True and (settings.get("household_economic_fallback") is True or readiness_fallback) and report["status"] in ("no_plan_found", "native_rejected"):
            from car_charging_household import evaluate_household_fallback

            joint_rejection = {"status": report["status"]}
            for name in ("search_beam_attempts", "search_attempts", "execution_blockers"):
                if name in report:
                    joint_rejection[name] = deepcopy(report[name])
            fallback_report = evaluate_household_fallback(base, settings, "joint_candidate_" + report["status"])
            if isinstance(fallback_report, dict):
                if readiness_fallback:
                    fallback_report["ev_priority_attempt"] = {"requested": options.get("requested_ev_charging_priority", options["ev_charging_priority"]), "effective": options["ev_charging_priority"]}
                fallback_report["joint_candidate_rejection"] = joint_rejection
                pending = getattr(base, "car_charging_pending", None)
                if isinstance(pending, dict) and pending.get("domestic_only") is True:
                    pending["report"] = deepcopy(fallback_report)
                report = fallback_report
    except UnsupportedCarPlanning as exc:
        report = _empty_report("unsupported")
        report["reason"] = str(exc)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        input_stage = stage in ("configuration", "forecast", "evidence")
        report = _empty_report("invalid_input" if input_stage else "error")
        report["reason"] = "Check the dated session, supported settings and complete finite native forecasts" if input_stage else "Shadow calculation failed; executable native plan was not modified"
        if not input_stage:
            report["failure_stage"] = stage
            report["error_type"] = type(exc).__name__
            report["failure_site"] = _planner_failure_site(exc)
            if isinstance(exc, ReadinessWindowConflict):
                report["readiness_window_conflict"] = exc.trace
            _log_failure(base, stage, exc)
    except Exception as exc:
        report = _empty_report("error")
        report["reason"] = "Unexpected shadow-planner failure; executable native plan was not modified"
        report["failure_stage"] = stage
        report["error_type"] = type(exc).__name__
        report["failure_site"] = _planner_failure_site(exc)
        _log_failure(base, stage, exc)
    _publish_report(base, report, publish)
    return report
