"""Opt-in cheap-period energy readiness, never a raised physical safety reserve.

The policy requests ordinary shared charge targets so cheap grid energy supplies
normal loads and the battery remains usable for demand above the import setting.
All resulting controls still require complete independent native safety replay.
"""

from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import is_dataclass, replace
import math
from types import SimpleNamespace

_PEAK_PRECHARGE_LEAD_MINUTES = 30
_PEAK_PRECHARGE_MAX_WINDOW_MINUTES = 60


def readiness_settings(base):
    """Validate explicit policy settings in native minor-currency and percentage units."""
    raw = getattr(base, "args", {}).get("battery_power_readiness")
    if raw is None:
        return {"enabled": False}
    defaults = {
        "enabled": False,
        "auto_ev_now": False,
        "full_cheap_charge": False,
        "target_soc_percent": 35,
        "maximum_soc_percent": 60,
        "minimum_cheap_minutes": 360,
        "cheap_price_ceiling": 10.0,
        "daily_energy_margin_kwh": 0.0,
        "peak_precharge_price_ceiling": None,
    }
    if not isinstance(raw, dict) or set(raw) - set(defaults):
        raise ValueError("Invalid power readiness settings")
    settings = {**defaults, **raw}
    if any(type(settings[key]) is not bool for key in ("enabled", "auto_ev_now", "full_cheap_charge")):
        raise ValueError("Invalid power readiness enable flag")
    ceiling = settings["peak_precharge_price_ceiling"]
    if ceiling is not None and (type(ceiling) not in (int, float) or not -1000 <= ceiling <= 1000):
        raise ValueError("Invalid peak precharge price ceiling")
    for name, low, high in (("target_soc_percent", 1, 95), ("maximum_soc_percent", 1, 95), ("minimum_cheap_minutes", 30, 2880), ("cheap_price_ceiling", -1000, 1000), ("daily_energy_margin_kwh", 0, 10)):
        value = settings[name]
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError("Invalid power readiness " + name)
    if settings["maximum_soc_percent"] < settings["target_soc_percent"] or settings["minimum_cheap_minutes"] % 5:
        raise ValueError("Invalid power readiness bounds")
    if any(settings[name] != int(settings[name]) for name in ("target_soc_percent", "maximum_soc_percent")):
        raise ValueError("Power readiness targets require whole percentages")
    return settings


def readiness_enabled(base):
    """Return only the explicit service opt-in, without inferring authority from tariffs."""
    return readiness_settings(base)["enabled"]


def cheap_readiness_periods(base, slots, minimum=None):
    """Share strict below-ceiling tariff eligibility between domestic targets and temporary EV priority."""
    settings = readiness_settings(base)
    if not settings["enabled"]:
        return []
    minimum = max(settings["minimum_cheap_minutes"], minimum or 0)
    prices = []
    for slot in slots:
        values = [base.rate_import.get(base.minutes_now + slot.start_min + offset) for offset in range(slot.duration_min)]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
            raise ValueError("Incomplete power readiness rates")
        prices.append(sum(values) / slot.duration_min)
    if any(type(price) not in (int, float) or not math.isfinite(price) for price in prices):
        raise ValueError("Invalid power readiness rates")
    # This is a power-availability service: a brief cheaper opportunity later
    # cannot erase a long band that is already below the user's cheap ceiling.
    threshold = settings["cheap_price_ceiling"]
    periods = []
    index = 0
    while index < len(slots):
        if prices[index] >= threshold:
            index += 1
            continue
        first = index
        while index < len(slots) and prices[index] < threshold:
            index += 1
        start = base.minutes_now + slots[first].start_min
        end = base.minutes_now + slots[index - 1].start_min + slots[index - 1].duration_min
        observed_prior_minutes = 0
        if first == 0:
            for minute in range(start - 5, start - int(minimum) - 1, -5):
                price = base.rate_import.get(minute)
                if type(price) not in (int, float) or not math.isfinite(price) or price >= threshold:
                    break
                observed_prior_minutes += 5
        if end - start + observed_prior_minutes < minimum:
            continue
        periods.append({"first": first, "stop": index, "start": start, "end": end})
    return periods


def current_readiness_period(base, observed_now, minimum=None):
    """Require a known qualifying cheap band covering the actual wall-clock observation."""
    slots = [SimpleNamespace(start_min=minute, duration_min=5) for minute in range(0, base.forecast_minutes, 5)]
    periods = cheap_readiness_periods(base, slots, minimum)
    minute = (observed_now - base.midnight_utc).total_seconds() / 60
    return next((period for period in periods if period["start"] <= minute < period["end"]), None)


def _published_rate(base, minute):
    """Return a base-tariff value only when its published provenance is complete."""
    rates = getattr(base, "rate_import_base", None)
    base_replicated = getattr(base, "rate_import_base_replicated", None)
    replicated = getattr(base, "rate_import_replicated", None)
    if not all(isinstance(value, Mapping) for value in (rates, base_replicated, replicated)):
        return None
    value = rates.get(minute)
    if type(value) not in (int, float) or not math.isfinite(value) or minute in base_replicated or minute in replicated:
        return None
    return value


def _verified_cheap_minutes(base, start, end, settings):
    """Require every minute to be cheap in both the published and active tariffs."""
    return all(type(price) in (int, float) and math.isfinite(price) and price < settings["cheap_price_ceiling"] for minute in range(start, end) for price in (_published_rate(base, minute), base.rate_import.get(minute)))


def _published_cheap_start(base, slots, after, settings, *, active=False):
    """Return verified next start, status and exclusive daily forecast boundary."""
    expected = after
    run_start = None
    run_minutes = 0
    for slot in slots:
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        if end <= after:
            continue
        if start < after or start != expected or slot.duration_min != 5:
            return None, "published_coverage_gap", None
        prices = [_published_rate(base, minute) for minute in range(start, end)]
        if any(price is None for price in prices):
            # A copied tail can bound consumption, never establish another cheap band.
            if start > after and run_start is None and all(_published_rate(base, minute) is None for minute in range(start, base.minutes_now + base.forecast_minutes)):
                return None, "published_prefix", start
            return None, "published_coverage_gap", None
        if sum(prices) / len(prices) < settings["cheap_price_ceiling"]:
            if run_start is None:
                run_start = start
                run_minutes = 0
            run_minutes += slot.duration_min
            if run_minutes >= settings["minimum_cheap_minutes"]:
                return run_start, "published", run_start
        else:
            run_start = None
            run_minutes = 0
        expected = end
    # Only complete a band already started inside the simulation. No extra actions.
    if run_start is not None and expected == base.minutes_now + base.forecast_minutes and _verified_cheap_minutes(base, run_start, run_start + int(settings["minimum_cheap_minutes"]), settings):
        return run_start, "published", run_start
    # A long weekend can leave only expensive hours in the rest of the forecast.
    # Do not infer a future cheap start, even at the forecast boundary.
    if (
        active
        and after < expected == base.minutes_now + base.forecast_minutes
        and all(type(price) in (int, float) and math.isfinite(price) and price >= settings["cheap_price_ceiling"] for minute in range(after, expected) for price in (_published_rate(base, minute), base.rate_import.get(minute)))
    ):
        return None, "published_horizon", expected
    return None, "next_cheap_not_in_horizon", None


def _published_cheap_span(base, start, end, settings):
    """Require the active readiness interval itself to be a published cheap base-tariff band."""
    for step_start in range(start, end, 5):
        prices = [_published_rate(base, minute) for minute in range(step_start, step_start + 5)]
        if any(price is None for price in prices):
            return False, "published_coverage_gap"
        if sum(prices) / len(prices) >= settings["cheap_price_ceiling"]:
            return False, "current_cheap_not_published"
    return True, "published"


def readiness_ev_priority(base, requested, mode, observed_now):
    """Temporarily prefer an immediate safe start without writing or losing the requested selector."""
    settings = readiness_settings(base)
    if mode != "apply" or requested not in ("cost", "asap") or not settings["enabled"] or not settings["auto_ev_now"]:
        return requested
    try:
        return "now" if current_readiness_period(base, observed_now, minimum=360) else requested
    except (ValueError, KeyError, AttributeError, TypeError):
        return requested


def readiness_profile(base, options, result, slots):
    """Derive cheap intervals, peak support targets, and next-window daily energy need."""
    settings = readiness_settings(base)
    inactive = {"active": False, "periods": []}
    if not settings["enabled"]:
        return inactive
    if options.get("control_model") != "deye_solarman" or not options.get("grid_charge_support_w"):
        raise ValueError("Power readiness requires shared grid support")
    if not slots or len(result.actions) != len(slots):
        raise ValueError("Incomplete power readiness action timeline")
    periods = []
    for period in cheap_readiness_periods(base, slots):
        first, index, start, end = (period[name] for name in ("first", "stop", "start", "end"))
        debt = maximum_debt = 0.0
        discharge_efficiency = base.inverter_loss * base.battery_loss_discharge
        charge_efficiency = base.inverter_loss * base.battery_loss
        if not 0 < discharge_efficiency <= 1 or not 0 < charge_efficiency <= 1:
            raise ValueError("Invalid power readiness efficiencies")
        for slot, action in zip(slots[first:index], result.actions[first:index]):
            minute = slot.start_min
            duration = slot.duration_min
            house = max(base.load_minutes_step[minute], base.load_minutes_step10[minute])
            pv = min(base.pv_forecast_minute_step[minute], base.pv_forecast_minute10_step[minute]) * base.inverter_loss
            pv = min(pv, base.inverter_limit * duration)
            ev = base.car_charging_rate[0] * duration / 60 if action.ev_action == "on" else 0
            headroom = options["grid_charge_support_w"] * duration / 60000 - (house + ev - pv)
            draw = -headroom / discharge_efficiency if headroom < 0 else -min(headroom * charge_efficiency, base.battery_rate_max_charge * duration)
            debt = max(0.0, debt + draw)
            maximum_debt = max(maximum_debt, debt)
        peak_required_kwh = base.reserve + maximum_debt * 1.1
        peak_required_percent = math.ceil(peak_required_kwh * 100 / base.soc_max - 1e-9)
        safety_target_percent = math.ceil(base.reserve * 100 / base.soc_max) + 1
        configured_target_kwh = base.soc_max * settings["target_soc_percent"] / 100
        peak_policy_requirement_kwh = max(
            configured_target_kwh,
            min(peak_required_kwh, base.soc_max * settings["maximum_soc_percent"] / 100),
        )
        peak_target = min(
            settings["maximum_soc_percent"],
            max(
                settings["target_soc_percent"],
                math.ceil(peak_policy_requirement_kwh * 100 / base.soc_max - 1e-9),
                safety_target_percent,
            ),
        )
        peak_target_kwh = base.soc_max * peak_target / 100
        required_kwh = peak_required_kwh
        daily_margin = settings["daily_energy_margin_kwh"]
        margin_status = "disabled" if daily_margin == 0 else "not_evaluated"
        next_cheap_start = None
        energy_end = None
        margin_stored = 0.0
        margin_applied = 0.0
        margin_shortfall = 0.0
        forecast_energy = 0.0
        daily_requirement_kwh = None
        margin_target_eligible = False
        if daily_margin > 0:
            published_current, current_status = _published_cheap_span(base, start, end, settings)
            if not published_current:
                margin_status = current_status
                margin_shortfall = daily_margin
            else:
                next_cheap_start, margin_status, energy_end = _published_cheap_start(base, slots, end, settings, active=start == base.minutes_now)
                if energy_end is None:
                    margin_shortfall = daily_margin
                else:
                    margin_stored = daily_margin / discharge_efficiency
                    future_debt = future_peak_debt = 0.0
                    expected_future_start = end
                    for slot, action in zip(slots[index:], result.actions[index:]):
                        slot_start = base.minutes_now + slot.start_min
                        slot_end = slot_start + slot.duration_min
                        if slot_start >= energy_end:
                            break
                        if slot_start != expected_future_start or slot_end > energy_end:
                            margin_status = "forecast_coverage_gap"
                            next_cheap_start = energy_end = None
                            break
                        minute = slot.start_min
                        duration = slot.duration_min
                        house = max(base.load_minutes_step[minute], base.load_minutes_step10[minute])
                        pv = min(base.pv_forecast_minute_step[minute], base.pv_forecast_minute10_step[minute]) * base.inverter_loss
                        pv = min(pv, base.inverter_limit * duration)
                        ev = base.car_charging_rate[0] * duration / 60 if action.ev_action == "on" else 0
                        net_load = house + ev - pv
                        if net_load > 0:
                            future_debt += net_load / discharge_efficiency
                        elif net_load < 0:
                            solar_charge = min(-net_load * charge_efficiency, base.battery_rate_max_charge * duration)
                            future_debt = max(0.0, future_debt - solar_charge)
                        future_peak_debt = max(future_peak_debt, future_debt)
                        expected_future_start = slot_end
                    if energy_end is not None and expected_future_start != energy_end:
                        margin_status = "forecast_coverage_gap"
                        next_cheap_start = energy_end = None
                    if energy_end is not None:
                        forecast_energy = future_peak_debt
                        daily_requirement_kwh = base.reserve + future_peak_debt * 1.1
                        required_without_margin_kwh = max(peak_policy_requirement_kwh, daily_requirement_kwh)
                        required_kwh = required_without_margin_kwh + margin_stored
                        available_margin = max(0.0, base.soc_max - required_without_margin_kwh) * discharge_efficiency
                        margin_applied = min(daily_margin, available_margin)
                        margin_shortfall = max(0.0, daily_margin - margin_applied)
                        margin_target_eligible = True
                    else:
                        forecast_energy = 0.0
                        margin_stored = 0.0
                        margin_shortfall = daily_margin
        else:
            forecast_energy = 0.0
        if margin_target_eligible:
            target = min(100, max(peak_target, math.ceil(required_kwh * 100 / base.soc_max - 1e-9)))
        else:
            target = peak_target
        verified_start = min(start, end - int(settings["minimum_cheap_minutes"]))
        full_charge = settings["full_cheap_charge"] and _verified_cheap_minutes(base, verified_start, end, settings)
        if full_charge:
            target = 100
        if target <= math.ceil(base.reserve * 100 / base.soc_max):
            raise ValueError("Readiness target cannot be represented above safety reserve")
        target_soc_kwh = base.soc_max * target / 100
        peak_target_capped = peak_required_percent > settings["maximum_soc_percent"]
        target_capped = required_kwh > base.soc_max if margin_target_eligible else peak_target_capped
        periods.append(
            {
                "start": start,
                "end": end,
                "target_soc_percent": math.ceil(target),
                "full_cheap_charge": full_charge,
                "forecast_peak_energy_kwh": maximum_debt,
                "peak_required_soc_kwh": peak_required_kwh,
                "peak_target_soc_percent": peak_target,
                "peak_target_capped": peak_target_capped,
                "peak_target_shortfall_kwh": max(0.0, peak_required_kwh - peak_target_kwh),
                "target_capped": target_capped,
                "required_soc_kwh": required_kwh,
                "next_cheap_start_minute": next_cheap_start,
                "daily_energy_end_minute": energy_end,
                "daily_energy_margin_status": margin_status,
                "daily_energy_margin_requested_kwh": daily_margin,
                "daily_energy_margin_applied_kwh": margin_applied,
                "daily_energy_margin_stored_kwh": margin_stored,
                "daily_energy_margin_shortfall_kwh": margin_shortfall,
                "forecast_energy_to_next_cheap_kwh": forecast_energy,
                "daily_energy_requirement_kwh": daily_requirement_kwh,
                "target_shortfall_kwh": max(0.0, required_kwh - target_soc_kwh),
            }
        )
    if not periods:
        return inactive
    return {
        "active": True,
        "target_soc_percent": max(period["target_soc_percent"] for period in periods),
        "periods": periods,
        "cheap_threshold": settings["cheap_price_ceiling"],
        "minimum_cheap_minutes": settings["minimum_cheap_minutes"],
        "daily_energy_margin_kwh": settings["daily_energy_margin_kwh"],
        "physical_reserve_unchanged_kwh": base.reserve,
        "buffer_usable_for_peak_support": True,
        "cost_basis": "explicit_power_availability_service_not_measured_energy_savings",
        "solver_flow_estimates_pre_policy": True,
    }


class ReadinessWindowConflict(ValueError):
    """An inherited programme cannot meet its minimum dwell even without optional charge slots."""

    def __init__(self, trace):
        """Retain the bounded transition evidence, not the underlying commands."""
        super().__init__("Power readiness violates battery mode commitment")
        self.trace = {key: trace[key] for key in ("from_mode", "to_mode") if trace.get(key) in ("demand", "limited_demand", "charge", "hold")}
        for key in ("minimum_minutes", "remaining_minutes", "offset_minutes"):
            if type(trace.get(key)) is int and trace[key] >= 0:
                self.trace[key] = trace[key]


def _readiness_window_mask(slots, actions, requested, minimum, initial_mode, initial_remaining):
    """Select the most eligible support minutes without shortening any battery mode run."""
    from battery_window import window_conflict

    # Most proposals are valid as-is. Do not search on the common solver path.
    commands = [
        {"start": slot.start_min, "end": slot.start_min + slot.duration_min, "target_soc": int(bool(target) or action.battery_mode == "charge"), "freeze": not target and action.battery_mode == "hold"}
        for slot, action, target in zip(slots, actions, requested)
    ]
    conflict = window_conflict(commands, minimum, initial_mode, initial_remaining)
    if not conflict:
        return requested, None

    # Paths reaching the same (mode, dwell remaining) have identical futures.
    # A bit per slot keeps the earlier support on ties. The only alternative
    # to an optional overlay is that slot's original native action.
    paths = {(initial_mode, initial_remaining): (0, 0)}
    for slot, action, target in zip(slots, actions, requested):
        following = {}
        choices = (True, False) if target and action.battery_mode != "charge" else (bool(target),)
        for (mode, remaining), (minutes, mask) in paths.items():
            for enabled in choices:
                next_mode = "charge" if enabled else action.battery_mode
                if mode != next_mode and remaining > 0:
                    continue
                dwell = remaining if mode == next_mode else minimum
                state = (next_mode, max(0, dwell - slot.duration_min))
                score = (minutes + (slot.duration_min if enabled else 0), (mask << 1) | enabled)
                if state not in following or following[state] < score:
                    following[state] = score
        if not following:
            raise ReadinessWindowConflict(conflict)
        paths = following
    minutes, mask = max(paths.values())
    conflict["deferred_minutes"] = sum(slot.duration_min for slot, target in zip(slots, requested) if target) - minutes
    return [target if mask & (1 << (len(slots) - 1 - index)) else 0 for index, target in enumerate(requested)], conflict


def _service_target_cap(period, settings):
    """Only the band with a verified daily requirement can exceed the peak buffer cap."""
    if period.get("full_cheap_charge") or (settings["daily_energy_margin_kwh"] > 0 and period["daily_energy_margin_status"] in ("published", "published_prefix", "published_horizon")):
        return 100
    return int(settings["maximum_soc_percent"])


def prepare_candidate(base, options, result, slots, windows=None, service_target_percent=None):
    """Overlay the same independent readiness targets on candidate or reference controls."""
    profile = readiness_profile(base, options, result, slots)
    if not profile["active"]:
        return result
    if service_target_percent is not None:
        settings = readiness_settings(base)
        maximum_target = max(_service_target_cap(period, settings) for period in profile["periods"])
        if type(service_target_percent) is not int or not settings["target_soc_percent"] <= service_target_percent <= maximum_target:
            raise ValueError("Readiness replay target exceeds authorised bounds")
        if options.get("house_only") is not True or any(action.ev_action != "off" for action in result.actions):
            raise ValueError("Readiness replay target requires an OFF-EV household service")
        for period in profile["periods"]:
            floor = min(service_target_percent, _service_target_cap(period, settings))
            period["target_soc_percent"] = max(period["target_soc_percent"], floor)
        profile["target_soc_percent"] = max(period["target_soc_percent"] for period in profile["periods"])
    from car_charging_plan import _native_windows, _solver_charge_run_limits
    from battery_window import window_conflict

    if windows is None:
        windows = _native_windows(base, result, slots)
        limits = _solver_charge_run_limits(base, result, slots)
        windows = (windows[0], windows[1], limits)
    ev_windows, inherited_windows, inherited_limits = deepcopy(windows)
    requests = []
    for slot, action in zip(slots, result.actions):
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        requested = next((period["target_soc_percent"] for period in profile["periods"] if period["start"] <= start and end <= period["end"]), 0)
        # Existing mode commitments and solar-only EV supply remain authoritative.
        committed = slot.start_min < options.get("initial_window_remaining_minutes", 0) and options.get("initial_window_mode") != "charge"
        solar_ev = options.get("ev_charging_priority") == "solar" and action.ev_action == "on"
        if committed or solar_ev:
            requested = 0
        if requested and "charge" not in getattr(slot, "allowed_battery_modes", ("demand", "charge")):
            raise ValueError("Power readiness conflicts with explicit manual battery mode")
        requests.append(requested)
    dwell = (options.get("battery_min_window_minutes", 5), options.get("initial_window_mode"), options.get("initial_window_remaining_minutes", 0))
    selected, adjustment = _readiness_window_mask(slots, result.actions, requests, *dwell)
    if adjustment:
        profile["window_adjustment"] = adjustment
    actions, charge_windows, charge_limits, commands = [], [], [], []
    for slot, action, requested in zip(slots, result.actions, selected):
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        target = next((limit for window, limit in zip(inherited_windows, inherited_limits) if window["start"] <= start and end <= window["end"]), 0)
        mode = action.battery_mode
        if requested:
            mode = "charge"
            target = max(target, base.soc_max * requested / 100)
        new_action = replace(action, battery_mode=mode) if is_dataclass(action) else copy(action)
        if not is_dataclass(action):
            new_action.battery_mode = mode
        actions.append(new_action)
        if mode in ("charge", "hold"):
            if charge_windows and charge_windows[-1]["end"] == start and charge_limits[-1] == target and charge_windows[-1]["average"] == slot.import_price:
                charge_windows[-1]["end"] = end
            else:
                charge_windows.append({"start": start, "end": end, "average": slot.import_price})
                charge_limits.append(target)
        commands.append({"start": start, "end": end, "target_soc": round(target * 100 / base.soc_max) if mode == "charge" else 0, "freeze": mode == "hold", "power_w": None, "ev_on": action.ev_action == "on"})
    conflict = window_conflict(commands, *dwell)
    if conflict:
        raise ReadinessWindowConflict(conflict)
    prepared = SimpleNamespace(**{**vars(result), "actions": tuple(actions)})
    prepared.power_readiness = profile
    prepared.native_policy_windows = (ev_windows, charge_windows, charge_limits)
    return prepared


def continuous_charge_windows(base, options, result, slots, windows):
    """Propose constant same-price readiness targets, never grant replay or execution authority."""
    unchanged = {"changed": False, "reason": "not_eligible"}
    settings = readiness_settings(base)
    profile = getattr(result, "power_readiness", {})
    if (
        not settings.get("enabled")
        or not isinstance(profile, dict)
        or not profile.get("active")
        or options.get("ev_charging_priority") not in ("cost", "now", "asap", "solar")
        or options.get("control_model") != "deye_solarman"
        or not options.get("grid_charge_support_w")
    ):
        return windows, unchanged
    if len(getattr(result, "actions", ())) != len(slots) or not slots or len(windows) != 3 or len(windows[1]) != len(windows[2]):
        return windows, {**unchanged, "reason": "incomplete_timeline"}
    previous_end = slots[0].start_min
    targets, active, covered, keys = [], [], [0] * len(windows[1]), []
    for slot, action in zip(slots, result.actions):
        if slot.start_min != previous_end or slot.duration_min != 5 or action.slot_index != slot.index:
            return windows, {**unchanged, "reason": "incomplete_timeline"}
        previous_end = slot.start_min + slot.duration_min
        start, end = base.minutes_now + slot.start_min, base.minutes_now + previous_end
        matches = [i for i, window in enumerate(windows[1]) if window["start"] < end and window["end"] > start]
        if len(matches) > 1 or any(not windows[1][i]["start"] <= start < end <= windows[1][i]["end"] for i in matches):
            return windows, {**unchanged, "reason": "ambiguous_native_windows"}
        index = matches[0] if matches else None
        target = windows[2][index] if index is not None else None
        if index is not None:
            if type(target) not in (int, float) or not math.isfinite(target) or not 0 <= target <= base.soc_max:
                return windows, {**unchanged, "reason": "invalid_target"}
            covered[index] += slot.duration_min
        active.append(index)
        targets.append(target)
        period = next((i for i, p in enumerate(profile.get("periods", [])) if p["start"] <= start < end <= p["end"]), None)
        price = slot.import_price
        eligible = period is not None and index is not None and action.battery_mode == "charge" and "charge" in getattr(slot, "allowed_battery_modes", ("demand", "charge"))
        eligible = eligible and type(price) in (int, float) and math.isfinite(price) and price < settings["cheap_price_ceiling"] and windows[1][index]["average"] == price
        keys.append((period, price) if eligible else None)
    if any(minutes != window["end"] - window["start"] for minutes, window in zip(covered, windows[1])):
        return windows, {**unchanged, "reason": "incomplete_native_windows"}
    proposed, changes_before, changes_after, groups = list(targets), 0, 0, 0
    first = 0
    while first < len(slots):
        stop = first + 1
        while keys[first] is not None and stop < len(slots) and keys[stop] == keys[first]:
            stop += 1
        original = targets[first:stop]
        if keys[first] is not None and any(right < left - 1e-9 for left, right in zip(original, original[1:])):
            proposed[first:stop] = [max(original)] * len(original)
            changes_before += sum(abs(right - left) > 1e-9 for left, right in zip(original, original[1:]))
            groups += 1
        first = stop
    if not groups:
        return windows, {**unchanged, "reason": "no_target_drops"}
    new_windows, new_limits = [], []
    for slot, index, target in zip(slots, active, proposed):
        if index is None:
            continue
        start = base.minutes_now + slot.start_min
        price = windows[1][index]["average"]
        if new_windows and new_windows[-1]["end"] == start and new_windows[-1]["average"] == price and new_limits[-1] == target:
            new_windows[-1]["end"] = start + slot.duration_min
        else:
            new_windows.append({"start": start, "end": start + slot.duration_min, "average": price})
            new_limits.append(target)
    return (deepcopy(windows[0]), new_windows, new_limits), {
        "changed": True,
        "same_price_groups": groups,
        "target_changes_before": changes_before,
        "target_changes_after": changes_after,
        "maximum_existing_target_preserved": True,
        "ev_schedule_unchanged": True,
    }


def _bounded_peak_precharge_window(base, options, slots, checks, result, windows, *, fixed_ev_reference=False):
    """Find the residual import peak and a bounded, published support interval."""
    from car_charging_plan import _number, _replay

    if (options.get("house_only") is not True and not fixed_ev_reference) or not slots or set(checks) != {"nominal", "pv10"}:
        return None
    ceiling = readiness_settings(base)["peak_precharge_price_ceiling"]
    if ceiling is None:
        return None
    if any(not isinstance(check, dict) or check.get("checked_minutes") != base.forecast_minutes for check in checks.values()):
        return None
    failed = [check for check in checks.values() if check.get("passed") is not True]
    if not failed or any(set(check.get("reasons", ())) != {"site_import_exceeded"} for check in failed):
        return None
    try:
        _number(options.get("grid_charge_support_w"), "peak_precharge_support_w", 1, options.get("import_limit_w"))
    except (ValueError, TypeError):
        return None

    if len(slots) * 5 != base.forecast_minutes or any(slot.start_min != i * 5 or slot.duration_min != 5 for i, slot in enumerate(slots)):
        return None
    overloaded = set()
    for name, scenario in (("nominal", 0), ("pv10", 1)):
        if checks[name]["passed"]:
            continue
        trace = {}
        _replay(base, options, result, slots, windows, scenario, import_trace=trace)
        overloaded.update(offset for offset, (_, peak) in trace.items() if peak > options["import_limit_w"] + 1e-6)
    if not overloaded:
        return None

    first = min(overloaded)
    end = max(overloaded) + 5
    # On a rolling horizon part of the lead time may have elapsed. Replay
    # only the remainder against the current SOC, never assume past delivery.
    intended_start = first - _PEAK_PRECHARGE_LEAD_MINUTES
    if first == 0:
        return None
    start = max(0, intended_start)

    # If the peak itself is in an expensive band, stop buying before
    # that band. Never jump over an unknown or replicated tariff.
    def affordable(offset):
        """Distinguish a known expensive tariff from a gap in publication."""
        minute = base.minutes_now + offset
        price = base.rate_import.get(minute)
        published = _published_rate(base, minute)
        if published is None or type(price) not in (float, int) or not math.isfinite(price):
            return None
        return price < ceiling and published < ceiling

    cursor = first
    while cursor >= 0 and affordable(cursor) is False:
        cursor -= 1
    if cursor < 0 or affordable(cursor) is None:
        return None
    if cursor < first or end - first >= _PEAK_PRECHARGE_MAX_WINDOW_MINUTES:
        end = (cursor + 1) // 5 * 5
        start = end
        while start >= 5 and end - start < _PEAK_PRECHARGE_MAX_WINDOW_MINUTES and all(affordable(offset) for offset in range(start - 5, start)):
            start -= 5
    else:
        start = max(start, end - _PEAK_PRECHARGE_MAX_WINDOW_MINUTES)
    if end - start < options.get("battery_min_window_minutes", 5):
        return None
    # A cheap-period opt-in alone never authorises extra grid purchases.
    # Use each actual planning minute, not a smoothed slot average.
    if not all(affordable(offset) for offset in range(start, end)):
        return None
    if any(
        not start <= slot.start_min < slot.start_min + slot.duration_min <= end
        or "charge" not in getattr(slot, "allowed_battery_modes", ("demand", "charge"))
        or (slot.start_min < options.get("initial_window_remaining_minutes", 0) and options.get("initial_window_mode") != "charge")
        for slot in slots
        if start <= slot.start_min < end
    ):
        return None
    return base.minutes_now + first, {
        "start": base.minutes_now + start,
        "end": base.minutes_now + end,
    }


def _peak_precharge_candidate(base, result, slots, precharge):
    """Add a single bounded charge-support run while preserving every existing native target."""
    from car_charging_plan import _native_windows

    original_windows = getattr(result, "native_policy_windows", None)
    if original_windows is None:
        original_windows = _native_windows(base, result, slots)
    target_percent = min(result.power_readiness["target_soc_percent"], readiness_settings(base)["maximum_soc_percent"])
    target_kwh = base.soc_max * target_percent / 100
    actions = []
    for action, slot in zip(result.actions, slots):
        start = base.minutes_now + slot.start_min
        new_action = action
        if precharge["start"] <= start < precharge["end"]:
            if action.ev_action != "off" or "charge" not in getattr(slot, "allowed_battery_modes", ("demand", "charge")):
                return None
            new_action = replace(action, battery_mode="charge") if is_dataclass(action) else copy(action)
            if not is_dataclass(action):
                new_action.battery_mode = "charge"
        actions.append(new_action)

    candidate = SimpleNamespace(**{**vars(result), "actions": tuple(actions)})
    charge_windows, charge_limits, charge_modes = [], [], []
    for action, slot in zip(candidate.actions, slots):
        if action.battery_mode not in ("charge", "hold"):
            continue
        start = base.minutes_now + slot.start_min
        end = start + slot.duration_min
        mode = action.battery_mode
        if mode == "hold":
            target = base.reserve
        else:
            target = next((limit for window, limit in zip(original_windows[1], original_windows[2]) if window["start"] <= start and end <= window["end"]), None)
            if target is None:
                if not precharge["start"] <= start < precharge["end"]:
                    return None
                target = target_kwh
        if charge_windows and charge_windows[-1]["end"] == start and charge_modes[-1] == mode and charge_limits[-1] == target and charge_windows[-1]["average"] == slot.import_price:
            charge_windows[-1]["end"] = end
        else:
            charge_windows.append({"start": start, "end": end, "average": slot.import_price})
            charge_limits.append(target)
            charge_modes.append(mode)
    candidate.native_policy_windows = (deepcopy(original_windows[0]), charge_windows, charge_limits)
    precharge["target_soc_percent"] = target_percent
    return candidate


def _current_native_targets(base):
    """Return whole-percent limits only while the ordinary plan is valid for this joint cycle."""
    from car_charging_household import _snapshot_native_plan
    from const import RUN_EVERY

    updated = getattr(base, "plan_last_updated", None)
    updated_minute = getattr(base, "plan_last_updated_minutes", None)
    if updated is None or type(updated_minute) is not int or not 0 <= updated_minute <= base.minutes_now:
        return []
    if updated != base.now_utc:
        # Match plan_once: a retained plan must still cover the next dispatch.
        # Do not carry targets across midnight, a version change or a clock jump.
        age = (base.now_utc - updated).total_seconds() / 60
        if age <= 0 or age != base.minutes_now - updated_minute or age + RUN_EVERY > base.calculate_plan_every:
            return []
        if not base.plan_made_by_version or base.plan_made_by_version != base.running_version:
            return []
    elif updated_minute != base.minutes_now:
        return []
    # The native plan stores limits to three decimal places. Accept a rounded
    # full battery without changing either the snapshot validator or real capacity.
    source = copy(base)
    source.soc_max = max(base.soc_max, round(base.soc_max, 3))
    snapshot = _snapshot_native_plan(source)
    if not snapshot:
        return []
    return [(window["start"], window["end"], round(100 * min(limit, base.soc_max) / base.soc_max)) for window, limit in zip(snapshot["charge_windows"], snapshot["charge_limits"])]


def _preserve_native_cheap_targets(base, result, checks):
    """Try higher existing cheap targets without inheriting any native modes, windows or authority."""
    if set(checks) != {"nominal", "pv10"} or any(check.get("checked_minutes") != base.forecast_minutes for check in checks.values()):
        return False
    failed = [check for check in checks.values() if not check.get("passed")]
    if not failed or any(set(check.get("reasons", ())) != {"site_import_exceeded"} for check in failed):
        return False
    native = _current_native_targets(base)
    _, windows, limits = result.native_policy_windows
    changed = False
    for period in result.power_readiness["periods"]:
        target = next((value for start, end, value in native if start <= period["start"] and period["end"] <= end), 0)
        if target <= period["target_soc_percent"]:
            continue
        # Keep the readiness dwell mask, including all deferred minutes.
        for index, window in enumerate(windows):
            if period["start"] <= window["start"] and window["end"] <= period["end"]:
                limits[index] = base.soc_max * target / 100
                period["target_soc_percent"] = target
                changed = True
    if changed:
        result.power_readiness["target_soc_percent"] = max(period["target_soc_percent"] for period in result.power_readiness["periods"])
    return changed


def readiness_input_fingerprint(base):
    """Bind a domestic service to actual tariff and forecast inputs while SOC is independently replayed."""
    import hashlib
    import json

    offsets = range(0, base.forecast_minutes, 5)
    settings = readiness_settings(base)
    payload = {
        "settings": settings,
        "minutes_now": base.minutes_now,
        "forecast_minutes": base.forecast_minutes,
        "rates": [base.rate_import.get(minute) for minute in range(base.minutes_now - int(settings.get("minimum_cheap_minutes", 360)), base.minutes_now + base.forecast_minutes)],
        "forecasts": {name: [getattr(base, name).get(offset) for offset in offsets] for name in ("load_minutes_step", "load_minutes_step10", "pv_forecast_minute_step", "pv_forecast_minute10_step")},
    }
    if settings.get("peak_precharge_price_ceiling") is not None or settings.get("daily_energy_margin_kwh") or settings.get("full_cheap_charge"):
        minimum = int(settings["minimum_cheap_minutes"])
        start = base.minutes_now - (minimum if settings["full_cheap_charge"] else 0)
        end = base.minutes_now + base.forecast_minutes
        payload["published_rates"] = [_published_rate(base, minute) for minute in range(start, end)]
        if settings["daily_energy_margin_kwh"]:
            payload["tariff_tail"] = [(_published_rate(base, minute), base.rate_import.get(minute)) for minute in range(end, end + minimum - 5)]
    if settings.get("daily_energy_margin_kwh"):
        payload["native_targets"] = _current_native_targets(base)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _later_excess(candidate, demand, limit, start, end, next_start, horizon):
    """Compare every raw five-minute average and boundary peak, not just the two maxima."""
    offsets = range(0, horizon, 5)
    if set(candidate) != set(offsets) or set(demand) != set(offsets):
        return None
    excess = []
    charge_peak = 0.0
    for offset in offsets:
        average, peak = candidate[offset]
        reference_average, reference_peak = demand[offset]
        if not all(type(value) in (float, int) and math.isfinite(value) and value >= 0 for value in (average, peak, reference_average, reference_peak)):
            return None
        if average > peak or reference_average > reference_peak:
            return None
        minute = start + offset
        if minute < end:
            charge_peak = max(charge_peak, peak)
        if peak > limit + 1e-6:
            if not end <= minute < next_start or reference_peak <= limit + 1e-6 or peak > reference_peak + 1e-6 or average > reference_average + 1e-6:
                return None
            excess.append(minute)
    return {"first_excess": excess[0] if excess else None, "minutes_over": 5 * len(excess), "charge_peak_w": charge_peak}


def _before_charge_proof(base, options, result, slots, windows, first):
    """Prove only the present Demand command, never permission to start a future charge."""
    from car_charging_plan import _replay

    now = base.minutes_now
    boundary = first["start"]
    if not first.get("full_cheap_charge") or first["target_soc_percent"] != 100 or not now + 5 < boundary < now + base.forecast_minutes:
        return None
    if windows[1][0]["start"] != boundary or any(window["start"] < boundary for window in windows[1]):
        return None
    if any(action.battery_mode != "demand" for action in result.actions[: (boundary - now) // 5]):
        return None
    limit = options["import_limit_w"]
    discharge_w = base.battery_rate_max_discharge * 60000
    if not math.isfinite(discharge_w) or discharge_w <= 0:
        return None
    demand = SimpleNamespace(actions=tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for slot in slots))
    warning = {"reason": "pre_charge_household_peak_also_present_without_charging", "demand_until": now + 5, "first_charge": boundary}
    checks = {}
    for name, scenario in (("nominal", 0), ("pv10", 1)):
        trace, reference = {}, {}
        check = _replay(base, options, result, slots, windows, scenario, import_trace=trace)
        baseline = _replay(base, options, demand, slots, ([], [], []), scenario, import_trace=reference)
        if any(row["checked_minutes"] != base.forecast_minutes or row["reasons"] not in ([], ["site_import_exceeded"]) for row in (check, baseline)):
            return None
        comparison = _later_excess(trace, reference, limit, now, now + 5, boundary, base.forecast_minutes)
        if comparison is None or bool(comparison["minutes_over"]) == check["passed"] or any(peak > limit + discharge_w for _, peak in trace.values()):
            return None
        comparison["current_demand_peak_w"] = comparison.pop("charge_peak_w")
        warning[name] = comparison
        check.pop("_charge_peak_kwh", None)
        checks[name] = check
    return (checks, warning) if any(warning[name]["minutes_over"] for name in checks) else None


def current_charge_proof(base, options, result, slots, windows):
    """Prove the current domestic command against independent all-Demand replays."""
    from car_charging_plan import _replay

    settings = readiness_settings(base)
    if options.get("house_only") is not True or not options.get("grid_charge_support_w") or not settings.get("daily_energy_margin_kwh"):
        return None
    if windows[0] or not windows[1] or len(slots) != base.forecast_minutes // 5 or len(result.actions) != len(slots):
        return None
    if any(action.ev_action != "off" or action.battery_mode not in ("charge", "demand") or action.discharge_limit_kw is not None for action in result.actions):
        return None
    period = result.power_readiness["periods"][0]
    start, end = period["start"], period["end"]
    if start > base.minutes_now and settings["full_cheap_charge"]:
        return _before_charge_proof(base, options, result, slots, windows, period)
    next_start = period.get("next_cheap_start_minute")
    if start != base.minutes_now or period["daily_energy_margin_status"] != "published" or not next_start or not start < end < next_start or period["target_soc_percent"] != 100:
        return None
    if result.actions[0].battery_mode != "charge" or windows[1][0]["start"] != start or abs(windows[2][0] - base.soc_max) > 1e-6:
        return None
    for minute in range(start, end):
        published = _published_rate(base, minute)
        if published is None or max(published, base.rate_import[minute]) >= settings["cheap_price_ceiling"]:
            return None
    if any(window["start"] < next_start and window["end"] > end for window in windows[1]):
        return None
    # Only an entirely passive tail can extend the Demand comparison beyond
    # the next cheap band. Check both representations again at dispatch.
    passive_tail = all(window["end"] <= end for window in windows[1]) and all(action.battery_mode == "demand" for action in result.actions[(end - start) // 5 :])
    demand = SimpleNamespace(actions=tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for slot in slots))
    warning = {"charge_until": end, "reason": "later_household_peak_also_present_without_charging"}
    checks = {}
    for name, scenario in (("nominal", 0), ("pv10", 1)):
        trace, reference = {}, {}
        check = _replay(base, options, result, slots, windows, scenario, import_trace=trace)
        baseline = _replay(base, options, demand, slots, ([], [], []), scenario, import_trace=reference)
        if any(row["checked_minutes"] != base.forecast_minutes or row["reasons"] not in ([], ["site_import_exceeded"]) for row in (check, baseline)):
            return None
        comparison_end = next_start
        if passive_tail:
            # Do not extend the exception to peaks beyond even the combined
            # grid and rated battery power. This is a veto, not extra headroom.
            discharge_w = base.battery_rate_max_discharge * 60000
            if not math.isfinite(discharge_w) or discharge_w <= 0 or any(peak > options["import_limit_w"] + discharge_w for offset, (_, peak) in trace.items() if start + offset >= next_start):
                return None
            comparison_end = start + base.forecast_minutes
        comparison = _later_excess(trace, reference, options["import_limit_w"], start, end, comparison_end, base.forecast_minutes)
        if comparison is None or bool(comparison["minutes_over"]) == check["passed"]:
            return None
        warning[name] = comparison
        check.pop("_charge_peak_kwh", None)
        checks[name] = check
    if not any(warning[name]["minutes_over"] for name in checks):
        return None
    return checks, warning


def stage_household_readiness(base, options, slots, unavailable_reason):
    """Stage an explicitly authorised OFF-EV power service without pretending it is an energy saving."""
    from car_charging_plan import _candidate_commands, _replay_candidate
    from car_charging_household import _native_adjusted_cost, _paired_passed, _plan_report, _public_checks
    from car_charging_execute import command_fingerprint, execution_fingerprint

    actions = tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for slot in slots)
    seed = SimpleNamespace(status="power_readiness_service", actions=actions, total_cost=None)
    result = prepare_candidate(base, options, seed, slots, ([], [], []))
    if not getattr(result, "power_readiness", {}).get("active"):
        return None
    settings = readiness_settings(base)
    caps = [_service_target_cap(period, settings) for period in result.power_readiness["periods"]]
    attempts = []
    preserved_native = False
    while True:
        windows, checks = _replay_candidate(base, options, result, slots)
        targets = [period["target_soc_percent"] for period in result.power_readiness["periods"]]
        attempts.append(
            {
                "target_soc_percent": max(targets),
                "period_targets": targets,
                "paired_safe": _paired_passed(checks, base.forecast_minutes),
                "target_achieved": all(check.get("readiness_target_achieved", True) for check in checks.values()),
                "target_shortfall_kwh": max((check.get("readiness_target_shortfall_kwh", 0.0) for check in checks.values()), default=0.0),
            }
        )
        if preserved_native:
            attempts[-1]["strategy"] = "preserve_native_cheap_targets"
            break
        if attempts[-1]["paired_safe"] or options.get("house_only") is not True:
            break
        # A full first night must not exhaust the following night's search.
        # Raise the lowest uncapped floor, retaining higher targets and keeping
        # EV OFF and Demand outside the original cheap bands on every replay.
        remaining = [target for target, cap in zip(targets, caps) if target < cap]
        if not remaining:
            if settings["daily_energy_margin_kwh"] and _preserve_native_cheap_targets(base, result, checks):
                preserved_native = True
                continue
            break
        floor = min(min(remaining) + 5, max(caps))
        result = prepare_candidate(base, options, seed, slots, ([], [], []), service_target_percent=floor)
    if not attempts[-1]["paired_safe"]:
        support = _bounded_peak_precharge_window(base, options, slots, checks, result, windows)
        if support is not None:
            from battery_window import commands_respect_windows

            first_peak, bounds = support
            starts = [bounds["start"]]
            if bounds["end"] <= first_peak:
                minimum = options.get("battery_min_window_minutes", 5)
                starts = range(bounds["end"] - math.ceil(minimum / 5) * 5, bounds["start"] - 1, -5)
        else:
            starts = ()
        for start in starts:
            precharge = {**bounds, "start": start}
            candidate = _peak_precharge_candidate(base, result, slots, precharge)
            if candidate is not None:
                candidate_windows = candidate.native_policy_windows
                commands = _candidate_commands(base, candidate, slots, candidate_windows)
                respects_windows = commands_respect_windows(
                    commands,
                    options.get("battery_min_window_minutes", 5),
                    options.get("initial_window_mode"),
                    options.get("initial_window_remaining_minutes", 0),
                )
                if respects_windows:
                    candidate_windows, trial = _replay_candidate(base, options, candidate, slots)
                    safe = _paired_passed(trial, base.forecast_minutes)
                    if safe:
                        result, windows, checks = candidate, candidate_windows, trial
                    attempts.append(
                        {
                            "strategy": "bounded_peak_precharge",
                            "first_peak_minute": first_peak,
                            "target_soc_percent": precharge["target_soc_percent"],
                            "paired_safe": safe,
                            "target_achieved": all(check.get("readiness_target_achieved", True) for check in trial.values()),
                            "target_shortfall_kwh": max((check.get("readiness_target_shortfall_kwh", 0.0) for check in trial.values()), default=0.0),
                            "precharge_windows": [precharge],
                        }
                    )
                    if safe:
                        break
    warning = None
    if not _paired_passed(checks, base.forecast_minutes):
        proof = current_charge_proof(base, options, result, slots, windows)
        first = result.power_readiness["periods"][0]
        if proof is None and options.get("house_only") is True and first["start"] == base.minutes_now and first["target_soc_percent"] == 100 and len(result.power_readiness["periods"]) > 1:
            # A later night is a separate decision. Remove its commands, not
            # its load, and replay the entire horizon before accepting night one.
            from battery_window import commands_respect_windows

            end = first["end"]
            count = sum(window["end"] <= end for window in windows[1])
            cut = (end - base.minutes_now) // 5
            isolated = copy(result)
            isolated.actions = result.actions[:cut] + seed.actions[cut:]
            isolated.power_readiness = {**result.power_readiness, "periods": [first]}
            isolated.native_policy_windows = ([], windows[1][:count], windows[2][:count])
            commands = _candidate_commands(base, isolated, slots, isolated.native_policy_windows)
            if count and commands_respect_windows(commands, options.get("battery_min_window_minutes", 5), options.get("initial_window_mode"), options.get("initial_window_remaining_minutes", 0)):
                isolated_windows, isolated_checks = _replay_candidate(base, options, isolated, slots)
                safe = _paired_passed(isolated_checks, base.forecast_minutes)
                if not safe:
                    proof = current_charge_proof(base, options, isolated, slots, isolated_windows)
                if safe or proof:
                    result, windows, checks = isolated, isolated_windows, isolated_checks
                    attempts.append({"strategy": "current_cheap_band_only", "target_soc_percent": 100, "period_targets": [100], "paired_safe": safe})
        if proof is not None:
            checks, warning = proof
        elif not _paired_passed(checks, base.forecast_minutes):
            return _plan_report(base, "power_readiness_native_replay_failed", native_checks=_public_checks(checks), power_readiness=result.power_readiness, power_readiness_target_attempts=attempts)
    costs = _native_adjusted_cost(base, checks)
    if costs is None:
        return _plan_report(base, "power_readiness_costs_unavailable")
    commands = _candidate_commands(base, result, slots, windows)
    report = _plan_report(
        base,
        unavailable_reason,
        status="candidate",
        household_executor="grid_charge_support",
        power_readiness_service=True,
        power_readiness_target_attempts=attempts,
        power_readiness=deepcopy(result.power_readiness),
        battery_plan_improvement=False,
        service_costs=costs,
        cost_convention="explicit_power_availability_service_paired_native_cost_not_claimed_savings",
        control_model="deye_solarman",
        grid_charge_support_w=options["grid_charge_support_w"],
        import_limit_w=options["import_limit_w"],
        battery_min_window_minutes=options["battery_min_window_minutes"],
        proposed_charge_windows=deepcopy(windows[1]),
        proposed_charge_limits=deepcopy(windows[2]),
        native_checks=_public_checks(checks),
        apply_candidate_staged=True,
        execution_blockers=[],
        hardware_confirmed=False,
    )
    if warning:
        report["future_import_warning"] = warning
    base.car_charging_pending = {
        "domestic_only": True,
        "readiness_service": True,
        "current_charge_warning": deepcopy(warning),
        "readiness_input_fingerprint": readiness_input_fingerprint(base),
        "report": deepcopy(report),
        "options": deepcopy(options),
        "commands": commands,
        "ev_windows": [],
        "initial_battery_soc_kwh": base.soc_kw,
        "fingerprint": execution_fingerprint(base, domestic_only=True),
        "command_fingerprint": command_fingerprint(commands),
        "replay_inputs": deepcopy((result, slots, windows)),
    }
    return report
