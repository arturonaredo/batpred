"""Immediate EV starts remain constrained by real planning, replay and execution evidence."""

from tests.car_planning_fixtures import car_settings

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from car_charging_solver import BatteryConfig, EVConfig, PlannerConfig, PlannerInputError, SiteConfig, Slot, plan
from car_charging_execute import command_fingerprint, execute_car_charging_plan, publish_car_charging_slot
from car_charging_plan import _continuous_grid_support_shadow, _options, _replay_candidate, build_candidate, evaluate_car_charging
from tests.test_car_planning_actual import _set_entity


def test_now_pure_start_constraint():
    """A more expensive immediate start is required, but cooldown and availability still reject it."""
    slots = [Slot(index, index * 5, 5, 0.1, 0, price, 0) for index, price in enumerate((50, 1))]
    ev = EVConfig(25, 0, 0.5, rate_kw=6, efficiency=1, deadline_min=10)
    battery = BatteryConfig(20, 10, 2, 0, 0, 1, 1, 2)
    site = SiteConfig(10)
    ordinary = PlannerConfig(beam_width=None, allowed_battery_modes=("demand",))
    immediate = replace(ordinary, require_ev_start=True)
    cheapest = plan(slots, ev, battery, site, ordinary)
    now = plan(slots, ev, battery, site, immediate)
    assert cheapest.actions[0].ev_action == "off" and now.actions[0].ev_action == "on"
    assert now.total_cost > cheapest.total_cost
    for constrained in (replace(ev, initial_off_minutes=5), replace(ev, availability=(1,))):
        assert plan(slots, constrained, battery, site, ordinary).actions
        assert not plan(slots, constrained, battery, site, immediate).actions
    assert not plan(slots, ev, replace(battery, initial_kwh=4), site, immediate).actions
    for invalid in (1, "true", None):
        try:
            plan(slots, ev, battery, site, replace(immediate, require_ev_start=invalid))
        except PlannerInputError:
            pass
        else:
            raise AssertionError("Immediate-start flag accepted a non-boolean value")


def now_inputs(base):
    """Use the real shared template and watched HA selector with cheaper future tariffs."""
    from tests.test_car_planning_priority import _priority_inputs

    return _priority_inputs(base, priority="now")


def _active_now_inputs(base):
    """Dispatch an observed 35% ceiling, then let the external EV executor start drawing."""
    writes = now_inputs(base)
    settings = car_settings(base)
    settings.update(import_limit_w=6000, battery_min_window_minutes=30, power_readiness={"enabled": True, "minimum_cheap_minutes": 60, "target_soc_percent": 35})
    base.import_limit = 6000
    _set_entity(base, "number.test_support", "6000")
    base.rate_import.update({base.minutes_now + minute: 4 for minute in range(65)})
    base.rate_export.update({base.minutes_now + minute: 0 for minute in range(65)})
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate", report
    assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
    assert base.car_charging_execution["command"]["target_soc"] == 35 and writes
    _set_entity(base, settings["relay_entity"], "on", last_changed=base.now_utc + timedelta(seconds=5), last_updated=base.now_utc + timedelta(seconds=5))
    draw = base.now_utc + timedelta(seconds=67)
    _set_entity(base, "sensor.test_ev_power", "6.64", attributes={"unit_of_measurement": "kW"}, last_changed=draw, last_updated=draw)
    writes.clear()
    return writes


def test_now_safe_active_replan(base):
    """A same-interval EV wake must not rewrite six rows just because the solver now sees Charge."""
    writes = _active_now_inputs(base)
    previous = base.car_charging_pending
    start = base.battery_window["started_at"]
    for delay in (75, 120):
        now = base.now_utc + timedelta(seconds=delay)
        base.soc_kw -= 0.1
        with patch("car_charging_plan._observation_clock", return_value=now), patch("car_charging_plan.build_candidate", side_effect=ValueError("private")) if delay == 120 else patch("car_charging_plan.build_candidate", wraps=build_candidate):
            report = evaluate_car_charging(base, publish=False)
            assert report["status"] == "candidate", report
            assert base.car_charging_pending is not previous and base.car_charging_pending["initial_battery_soc_kwh"] == base.soc_kw
            assert base.car_charging_pending["commands"][0]["target_soc"] == 35, base.car_charging_pending["commands"][0]
            assert report["ev_run_strategy"] == "immediate_revalidated_schedule"
            assert report["search_beam_attempts"] == [] and report["charge_limit_convention"].startswith("observed_ceiling")
            assert report["generated_at"] == now.isoformat()
            assert set(report.get("preview", {})) == {"nominal", "pv10"}
            for rows in report["preview"].values():
                assert sum(row["minutes"] for row in rows) == base.forecast_minutes
                assert abs(rows[0]["charge_target_percent"] - 35) < 0.001 and rows[0]["ev_on_minutes"] > 0
                assert abs(rows[0]["battery_start_percent"] - base.soc_kw * 100 / base.soc_max) < 0.011
            assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes and check["peak_import_w"] <= 6000.001 for check in report["native_checks"].values())
            assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
            assert base.car_charging_execution["plan_generated_at"] == report["generated_at"]
            assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
            assert base.battery_window["started_at"] == start and not writes
            previous = base.car_charging_pending


def test_now_unsafe_active_replan(base):
    """The prior native pass cannot authorise an unsafe new PV10 forecast, even late in the horizon."""
    writes = _active_now_inputs(base)
    base.load_minutes_step10 = dict(base.load_minutes_step10)
    base.load_minutes_step10[base.forecast_minutes - 5] = 100 / 12
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=75)):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] in ("native_rejected", "no_plan_found"), report
        assert base.car_charging_pending is None
        execute_car_charging_plan(base)
        assert base.car_charging_execution is None and not writes
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"


def test_now_next_interval(base):
    """Rebase on a fresh lease, not an expired plan, including a late energy batch and a new forecast tail."""
    for metered, unsafe_tail in ((0, False), (0.55, False), (1.1, False), (0.55, True)):
        writes = _active_now_inputs(base)
        original = base.car_charging_pending
        start = base.now_utc
        with patch("car_charging_plan._observation_clock", return_value=start + timedelta(seconds=280)):
            assert publish_car_charging_slot(base, renew=True)
            assert base.car_charging_execution["plan_generated_at"] == original["report"]["generated_at"]
        base.now_utc += timedelta(minutes=5)
        base.minutes_now += 5
        if metered:
            _set_entity(base, "sensor.test_ev_energy", 100 + metered, attributes={"unit_of_measurement": "kWh"}, last_updated=base.now_utc)
        if unsafe_tail:
            base.load_minutes_step10 = dict(base.load_minutes_step10)
            base.load_minutes_step10[base.forecast_minutes - 5] = 100 / 12
        report = evaluate_car_charging(base, publish=False)
        if unsafe_tail:
            assert base.car_charging_pending is None and report["status"] in ("native_rejected", "no_plan_found"), report
        else:
            assert report["status"] == "candidate" and report["ev_run_strategy"] == "immediate_revalidated_schedule", (metered, report.get("ev_run_strategy"), report.get("failure_site"))
            commands = base.car_charging_pending["commands"]
            assert len(commands) == len(original["commands"]) and commands[0]["start"] == base.minutes_now
            assert commands[-1]["end"] == base.minutes_now + base.forecast_minutes and not commands[-1]["ev_on"]
            assert sum(command["ev_on"] for command in commands) == {0: 6, 0.55: 5, 1.1: 4}[metered]
            assert report["requested_ev_target_met"] and execute_car_charging_plan(base)[0] == "Charging"
            assert base.car_charging_execution["command"]["target_soc"] == 35 and not writes
        base.battery_window = None
        base.car_charging_execution = None
        base.car_charging_pending = None


def test_now_future_peak(base):
    """A later conservative peak can move a future EV interval without rewriting the active ceiling."""
    writes = _active_now_inputs(base)
    base.load_minutes_step10 = dict(base.load_minutes_step10)
    normal = base.load_minutes_step10[15]
    base.load_minutes_step10[15] = 9 / 12
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=75)):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate" and report["requested_ev_target_met"], report
        assert report["priority_selection_reason"] == "new_ev_schedule_with_revalidated_battery_controls"
        commands = base.car_charging_pending["commands"]
        assert all(command["ev_on"] for command in commands[:3]) and not commands[3]["ev_on"] and any(command["ev_on"] for command in commands[5:])
        assert set(report.get("preview", {})) == {"nominal", "pv10"}
        for rows in report["preview"].values():
            assert [bool(row["ev_on_minutes"]) for row in rows for _ in range(row["minutes"] // 5)] == [command["ev_on"] for command in commands]
        assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes and check["peak_import_w"] <= 6000.001 for check in report["native_checks"].values())
        assert execute_car_charging_plan(base)[0] == "Charging"
        assert not writes and base.car_charging_execution["command"]["target_soc"] == 35, len(writes)
    # Keep the pause while PV10 needs it, then drop it if the forecast clears.
    for delay, demand in ((90, 9 / 12), (105, normal)):
        base.load_minutes_step10[15] = demand
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=delay)):
            report = evaluate_car_charging(base, publish=False)
            assert report["ev_run_strategy"] == "immediate_revalidated_schedule" and report["requested_ev_target_met"]
            timing = [command["ev_on"] for command in base.car_charging_pending["commands"]]
            assert sum(timing) == 6 and timing[3] == (demand == normal), timing
            if demand == normal:
                assert all(timing[:6])
            assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes for check in report["native_checks"].values())
            assert execute_car_charging_plan(base)[0] == "Charging" and not writes


def _now_recurring_dispatch(base):
    """Observe the first real template dispatch for a standing NOW session."""
    from tests.test_car_planning_recurring import recurring_inputs

    (inverter, writes, _, _), store = recurring_inputs(base)
    settings = car_settings(base)
    settings.pop("home_entity")
    settings.update(ev_charging_priority="now", import_limit_w=6000, battery_min_window_minutes=30, power_readiness={"enabled": True, "minimum_cheap_minutes": 60, "target_soc_percent": 35})
    base.import_limit = 6000
    base.soc_kw = inverter.soc_kw = base.soc_max * 0.81
    inverter.soc_percent = 81
    base.car_charging_plan_time = [(base.now_utc + timedelta(minutes=60)).strftime("%H:%M:%S")]
    base.rate_import.update({base.minutes_now + minute: 4 for minute in range(60)})
    _set_entity(base, "number.test_support", "6000")
    assert evaluate_car_charging(base)["status"] == "candidate"
    assert execute_car_charging_plan(base)[0] == "Charging" and writes
    initial_ceiling = base.car_charging_execution["command"]["target_soc"]
    writes.clear()
    on = base.now_utc + timedelta(seconds=5)
    _set_entity(base, settings["relay_entity"], "on", last_changed=on, last_updated=on)
    return writes, store, initial_ceiling


def test_now_recurring_replan(base):
    """The same protection works on a standing session, without a confirmed-session override."""
    writes, store, initial_ceiling = _now_recurring_dispatch(base)
    before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])
    draw = base.now_utc + timedelta(seconds=67)
    _set_entity(base, "sensor.test_ev_power", "6.64", attributes={"unit_of_measurement": "kW"}, last_changed=draw, last_updated=draw)
    with patch("car_charging_plan._observation_clock", return_value=draw + timedelta(seconds=6)):
        report = evaluate_car_charging(base)
        assert report.get("ev_run_strategy") == "immediate_revalidated_schedule", (report["status"], report.get("execution_reason"))
        assert execute_car_charging_plan(base)[0] == "Charging"
        assert not writes and base.car_charging_execution["command"]["target_soc"] == initial_ceiling
        after = store.records[("car_charging", "recurring_session")]["session"]
        assert before["started_at"] == after["started_at"] and before["meter_baseline"] == after["meter_baseline"]


def test_now_soc_no_rewrite(base):
    """A mid-dispatch switch from the car to the meter must not lose the observed programme."""
    from tests.test_car_planning_recurring import _set_entity as publish_sample

    writes, _, ceiling = _now_recurring_dispatch(base)
    start = base.now_utc
    for delay, total in ((40, "100.08"), (165, "100.25")):
        at = start + timedelta(seconds=delay)
        if delay == 40:
            publish_sample(base, car_settings(base)["soc_entity"], 0.05, attributes={"retrievalstatus": "VALID"}, last_changed=at, last_updated=at)
        publish_sample(base, "sensor.test_ev_energy", total, attributes={"unit_of_measurement": "kWh"}, last_changed=at, last_updated=at)
        publish_sample(base, "sensor.test_ev_power", "5.87", attributes={"unit_of_measurement": "kW"}, last_changed=at, last_updated=at)
        with patch("car_charging_plan._observation_clock", return_value=at):
            publish_car_charging_slot(base, renew=True)
    with patch("car_charging_plan._observation_clock", return_value=start + timedelta(seconds=219.946)):
        assert evaluate_car_charging(base, publish=False)["ev_run_strategy"] == "immediate_revalidated_schedule"
    with patch("car_charging_plan._observation_clock", return_value=start + timedelta(seconds=220.248)):
        assert execute_car_charging_plan(base)[0] == "Charging"
    report = base.car_charging_report
    assert not writes and base.car_charging_execution["command"]["target_soc"] == ceiling, (len(writes), ceiling, base.car_charging_execution["command"]["target_soc"])
    assert report["dispatch_soc_trace"]["outcome"] == "revalidated" and report["ev_run_strategy"] == "immediate_revalidated_schedule"
    assert set(report["native_checks"]) == {"nominal", "pv10"} and all(check["passed"] for check in report["native_checks"].values())
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"


def test_now_readiness_window(base):
    """A ten-minute gap is repairable and the selected adjustment is logged just once."""
    writes = now_inputs(base)
    car_settings(base).update(import_limit_w=6000, battery_min_window_minutes=30, power_readiness={"enabled": True, "minimum_cheap_minutes": 30, "target_soc_percent": 35})
    base.import_limit = 6000
    base.metric_battery_value_scaling = 0
    _set_entity(base, "number.test_support", "6000")
    base.rate_import.update({base.minutes_now + minute: 20 if minute < 10 else 4 for minute in range(60)})
    base.rate_export.update({base.minutes_now + minute: 0 for minute in range(60)})
    with patch.object(base, "log") as logger:
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate" and not writes, report["status"]
    adjustment = report["power_readiness"]["window_adjustment"]
    assert adjustment["deferred_minutes"] == 20 and adjustment["remaining_minutes"] == 20, adjustment
    assert all(check["passed"] for check in report["native_checks"].values())
    messages = [str(call) for call in logger.call_args_list if "EV readiness window" in str(call)]
    assert len(messages) == 1 and "deferred_minutes" in messages[0], messages
    with patch.object(base, "log", side_effect=RuntimeError("unavailable")):
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"


def test_readiness_failure_trace(base):
    """A real conflict can explain its first transition without publishing exception values."""
    from power_readiness import ReadinessWindowConflict

    now_inputs(base)
    evidence = {"from_mode": "charge", "to_mode": "demand", "minimum_minutes": 30, "remaining_minutes": 20, "offset_minutes": 10}
    error = ReadinessWindowConflict({**evidence, "commands": "private"})
    with patch("car_charging_plan.build_candidate", side_effect=error), patch.object(base, "log") as logger:
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "error" and base.car_charging_pending is None
    assert report.get("readiness_window_conflict") == evidence, report.get("readiness_window_conflict")
    assert "remaining_minutes" in str(logger.call_args_list)
    assert "private" not in str(report) + str(logger.call_args_list)


def test_now_dispatch_recheck(base):
    """A revalidated schedule is still not authority if consent or inverter observation is lost."""
    for fault in ("consent", "observation"):
        writes = _active_now_inputs(base)
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=75)):
            report = evaluate_car_charging(base, publish=False)
            assert report["ev_run_strategy"] == "immediate_revalidated_schedule"
            if fault == "consent":
                _set_entity(base, car_settings(base)["permission_entity"], "off")
            with patch("inverter_service_control.dispatch_template", return_value=False) as dispatch:
                execute_car_charging_plan(base)
            assert dispatch.call_count == int(fault == "observation")
            assert base.car_charging_execution is None and not writes
            assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
        base.battery_window = None


def test_now_failed_proposal(base):
    """A failed speculative replay must not displace a valid fresh search or confer authority."""
    from car_charging_plan import _replay

    _active_now_inputs(base)
    calls = []

    def reject_first(*args):
        """Only the old ceiling cannot be modelled; ordinary candidates still need both scenarios."""
        calls.append(args[-1])
        if len(calls) == 1:
            raise ValueError("private")
        return _replay(*args)

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=75)):
        with patch("car_charging_plan._replay", side_effect=reject_first):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate" and calls[-2:] == [0, 1], (report["status"], calls)
        assert all(check["passed"] for check in report["native_checks"].values())
        with patch("car_charging_plan._replay", side_effect=ValueError("private")):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "error" and "private" not in str(report) and base.car_charging_pending is None
        execute_car_charging_plan(base)
        assert base.car_charging_execution is None


def test_now_active_availability(base):
    """An observed ON relay cannot create a continuous block before the first eligible slot."""
    now_inputs(base)
    options = dict(_options(base), initially_on=True, arrival=5)
    assert _continuous_grid_support_shadow(base, options) == (None, [])


def test_now_replan_guards(base):
    """Unobserved, expired or changed inputs must never turn a solver failure into permission."""
    for fault in ("receipt", "clock", "expiry", "old_plan", "handoff", "missing_slots", "drift", "commands", "target", "permission", "relay", "activation", "tariff", "priority", "support"):
        writes = _active_now_inputs(base)
        settings = car_settings(base)
        now = base.now_utc + timedelta(seconds=75)
        if fault == "receipt":
            base.car_charging_execution = None
        elif fault == "clock":
            base.car_charging_execution["plan_generated_at"] = now.isoformat()
        elif fault == "expiry":
            base.car_charging_execution["expires_at"] = now.isoformat()
        elif fault == "old_plan":
            stale = (now - timedelta(minutes=10)).isoformat()
            base.car_charging_pending["report"]["generated_at"] = base.car_charging_execution["plan_generated_at"] = stale
        elif fault == "handoff":
            base.car_charging_execution["command"]["end"] = base.minutes_now
        elif fault == "missing_slots":
            del base.car_charging_pending["replay_inputs"]
        elif fault == "drift":
            base.ha_interface.dummy_items["select.combined_test_program_1_charging"]["state"] = "Disabled"
        elif fault == "commands":
            base.car_charging_pending["commands"][-1]["target_soc"] = 100
        elif fault == "target":
            base.car_charging_limit[0] = 2.5
        elif fault == "permission":
            _set_entity(base, settings["permission_entity"], "off")
        elif fault == "relay":
            _set_entity(base, settings["relay_entity"], "off")
        elif fault == "activation":
            base.car_charging_execution["observations_match"] = False
        elif fault == "tariff":
            base.rate_import[base.minutes_now + 1] = 50
        elif fault == "priority":
            _set_entity(base, settings["ev_charging_priority"], "asap")
        else:
            _set_entity(base, "number.test_support", "4000")
        with patch("car_charging_plan._observation_clock", return_value=now), patch("car_charging_plan.build_candidate", side_effect=ValueError("private")):
            report = evaluate_car_charging(base, publish=False)
            assert base.car_charging_pending is None and "private" not in str(report), fault
            execute_car_charging_plan(base)
            assert base.car_charging_execution is None and not writes, fault
            assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off", fault
        base.battery_window = None


def test_now_replan_diagnostics(base):
    """Expose the failing code location but never exception arguments, paths or stack contents."""
    now_inputs(base)
    with patch("car_charging_plan.build_candidate", side_effect=ValueError("private")):
        report = evaluate_car_charging(base, publish=False)
    assert report["failure_stage"] == "solver" and report["error_type"] == "ValueError"
    assert report["failure_site"].startswith("car_charging_plan:evaluate_car_charging:") and report["failure_site"].split(":")[-1].isdigit()
    assert "private" not in str(report) and base.car_charging_pending is None


def test_now_prefix_constraint_keeps_cooldown_and_availability():
    """An initial-run preference only removes transitions; it cannot create unsafe starts."""
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(12)]
    ev = EVConfig(25, 0, 1.5, rate_kw=6, efficiency=1, deadline_min=60)
    battery = BatteryConfig(20, 10, 2, 0, 0, 1, 1, 2)
    site = SiteConfig(10)
    preferred = PlannerConfig(beam_width=None, allowed_battery_modes=("demand",), require_ev_start=True, ev_initial_run_minutes=10)
    result = plan(slots, ev, battery, site, preferred)
    assert result.actions and all(action.ev_action == "on" for action in result.actions[:2])
    assert result.actions[-1].ev_soc_kwh_end >= ev.stop_soc_kwh
    assert not plan(slots, replace(ev, initial_off_minutes=5), battery, site, preferred).actions
    assert not plan(slots, replace(ev, availability=(0, *range(2, 12))), battery, site, preferred).actions
    assert not plan(slots, ev, replace(battery, initial_kwh=4), site, preferred).actions
    for invalid in (True, 1, 7, -5, 65, 10.0, None):
        try:
            plan(slots, ev, battery, site, replace(preferred, ev_initial_run_minutes=invalid))
        except PlannerInputError:
            pass
        else:
            raise AssertionError("Invalid initial EV run accepted: {!r}".format(invalid))


def test_now_prefix_is_not_an_alternative_priority_or_household_mode(base):
    """Only an explicit NOW EV candidate with shared support can request a forced prefix."""
    writes = now_inputs(base)
    options = {**_options(base), "ev_initial_run_minutes": 10}
    for changed in ({"ev_charging_priority": "cost"}, {"ev_charging_priority": "asap"}, {"ev_charging_priority": "solar"}, {"house_only": True}, {"grid_charge_support_w": 0}):
        try:
            build_candidate(base, {**options, **changed})
        except ValueError:
            pass
        else:
            raise AssertionError("Initial EV run escaped NOW support policy: {!r}".format(changed))
    assert not writes


def test_now_prefix_retains_full_target_and_later_safe_restart(base):
    """A longer initial run beats a cheap early pause without waiving the later restart guards."""
    writes = now_inputs(base)
    options = _options(base)
    base.soc_max, base.soc_kw, base.reserve = 10.0, 2.6, 1.0
    base.car_charging_rate, base.car_charging_limit, base.car_charging_loss = [6.0], [2.0], 1.0
    base.battery_loss = base.battery_loss_discharge = base.inverter_loss = 1.0
    base.battery_rate_max_charge, base.battery_rate_max_discharge = 3.0 / 60, 6.0 / 60
    base.battery_rate_max_scaling = base.battery_rate_max_scaling_discharge = base.charge_scaling10 = 1.0
    base.metric_battery_cycle = base.metric_battery_value_scaling = 0.0
    base.all_active_keep = {}
    for minute in range(0, base.forecast_minutes, 5):
        base.load_minutes_step[minute] = base.load_minutes_step10[minute] = 1.0 / 12
        base.pv_forecast_minute_step[minute] = base.pv_forecast_minute10_step[minute] = 0.0
    base.rate_import.update({base.minutes_now + minute: 50 if minute < 10 else 1 for minute in range(base.forecast_minutes)})
    options.update(import_limit_w=4000, grid_charge_support_w=4000, terminal_min=1.0, pause=20, restart=25, initially_on=True, initial_off_minutes=0, battery_min_window_minutes=5)
    ordinary, _ = build_candidate(base, options)
    assert ordinary.actions and ordinary.actions[0].ev_action == "on" and ordinary.actions[1].ev_action == "off", ordinary
    preferred, _ = build_candidate(base, {**options, "ev_initial_run_minutes": 10})
    assert preferred.actions and all(action.ev_action == "on" for action in preferred.actions[:2]), "NOW discarded a feasible ten-minute initial run for a cheap five-minute pulse"
    assert preferred.actions[-1].ev_soc_kwh_end >= 2.0 - 1e-9 and not writes
    # A whole-target continuous run would cross the unchanged twenty-percent
    # pause floor. A valid prefix must instead leave a safe later restart.
    assert not build_candidate(base, {**options, "ev_initial_run_minutes": 20})[0].actions
    assert any(action.ev_action == "off" for action in preferred.actions[2:])
    for left, right in zip(preferred.actions, preferred.actions[1:]):
        if left.ev_action == "off" and right.ev_action == "on":
            assert right.battery_soc_kwh_start >= 2.5 - 1e-9
    # Exercise selection, not just the low-level constraint: a full-target
    # single block fails, but the actual native engine validates the prefix
    # and safe later delivery in both forecasts before it can be selected.
    selected, attempts = _continuous_grid_support_shadow(base, options)
    assert selected is not None, attempts
    chosen = next(attempt for attempt in attempts if attempt.get("selected"))
    assert chosen["initial_run_minutes"] == 10 and chosen["priority_reason"] == "immediate_prefix_full_target", chosen
    assert all(action.ev_action == "on" for action in selected[0].actions[:2])
    assert set(selected[3]) == {"nominal", "pv10"}
    assert all(check["passed"] and check["final_ev_kwh"] >= 2.0 - 0.002 for check in selected[3].values()), selected[3]
    assert not writes


def test_now_current_command_and_selector_event(base):
    """A watched NOW selection invalidates old evidence and stages an immediate full-rate lease."""
    from tests.test_car_planning_priority import PRIORITY_ENTITY, _priority_inputs

    writes = _priority_inputs(base, priority="cost")
    assert evaluate_car_charging(base, publish=False)["proposed_ev_windows"][0]["start"] > base.minutes_now
    settings = deepcopy(car_settings(base))
    base.update_pending, base.plan_valid = False, True
    _set_entity(base, PRIORITY_ENTITY, "now")
    asyncio.run(base.trigger_watch_list(PRIORITY_ENTITY, "state", "cost", "now"))
    assert base.update_pending and not base.plan_valid
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate" and report["ev_run_strategy"] == "immediate_paired_continuous_block", report
    assert report["proposed_ev_windows"][0]["start"] == base.minutes_now
    assert all(attempt["start_offset"] == 0 for attempt in report["continuous_block_attempts"])
    assert all(check["passed"] for check in report["native_checks"].values())
    assert base.car_charging_pending["commands"][0]["ev_on"]
    assert execute_car_charging_plan(base)[0] != "EV blocked", base.car_charging_report
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
    assert car_settings(base) == settings
    assert all(service in ("number/set_value", "select/select_option") for service, _ in writes)
    count = len(writes)
    _set_entity(base, PRIORITY_ENTITY, "asap")
    publish_car_charging_slot(base)
    assert base.car_charging_execution is None and len(writes) == count


def test_now_never_substitutes_asap_or_cost_fallback(base):
    """A valid later start under a current domestic floor is ASAP, never an accepted NOW plan."""
    from tests.test_car_planning_priority import PRIORITY_ENTITY

    writes = now_inputs(base)
    base.all_active_keep = {base.minutes_now + minute: 80 for minute in range(5)}
    _set_entity(base, PRIORITY_ENTITY, "asap")
    later = evaluate_car_charging(base, publish=False)
    assert later["status"] == "candidate" and later["proposed_ev_windows"][0]["start"] > base.minutes_now, later
    # Keep support authorised but below the EV + house load; immediate
    # battery-backed charging would then breach the current domestic floor.
    base.import_limit = 6000.0
    car_settings(base)["import_limit_w"] = 6000.0
    _set_entity(base, "number.test_support", "6000")
    _set_entity(base, PRIORITY_ENTITY, "now")
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "no_plan_found" and "immediate_start_not_validated" in report["execution_blockers"], report
    assert base.car_charging_pending is None
    assert execute_car_charging_plan(base)[0] == "EV blocked" and not writes


def test_now_and_asap_keep_deferred_ev_plan_after_home_soc_recovers(base):
    """A fresh recovered home SOC gets one safe future EV plan, never a NOW start."""
    from tests.test_car_planning_priority import _priority_inputs
    from unit_test import create_predbat

    for priority in ("now", "asap"):
        fresh = create_predbat()
        writes = _priority_inputs(fresh, priority=priority)
        settings = car_settings(fresh)
        fresh.forecast_minutes = 180
        departure = fresh.now_utc + timedelta(minutes=120)
        settings["session"]["departure"] = settings["confirmed_session"]["departure"] = departure.isoformat()
        settings["import_limit_w"] = 5000
        fresh.import_limit = 5000
        fresh.car_charging_limit[0] = 0.5
        fresh.all_active_keep = {fresh.minutes_now + minute: 80 for minute in range(5)}
        for offset in range(0, fresh.forecast_minutes, 5):
            fresh.load_minutes_step[offset] = fresh.load_minutes_step10[offset] = 0.5 * 5 / 60
            fresh.pv_forecast_minute_step[offset] = fresh.pv_forecast_minute10_step[offset] = 0
        fresh.pv_forecast_minute_step[0] = fresh.pv_forecast_minute10_step[0] = 0.5 * 5 / 60
        fresh.rate_import.update({fresh.minutes_now + minute: 50 if minute < 60 else 1 for minute in range(180)})
        fresh.rate_export.update({fresh.minutes_now + minute: 0 for minute in range(180)})
        inverter = fresh.inverters[0]
        fresh.soc_kw = fresh.reserve
        inverter.soc_kw, inverter.soc_percent = fresh.soc_kw, fresh.soc_kw * 100 / fresh.soc_max
        _set_entity(fresh, "number.test_support", "5000")

        with patch("car_charging_plan._observation_clock", side_effect=lambda: fresh.now_utc):
            unavailable = evaluate_car_charging(fresh, publish=False)
            assert unavailable["status"] in ("no_plan_found", "native_rejected"), unavailable
            assert unavailable["initial_battery_soc_kwh"] == fresh.reserve
            assert not unavailable.get("deferred_ev_fallback_attempted")
            assert fresh.car_charging_pending is None

            fresh.soc_kw = fresh.soc_max * 0.8
            inverter.soc_kw, inverter.soc_percent = fresh.soc_kw, 80
            report = evaluate_car_charging(fresh, publish=False)
            assert report["status"] == "candidate", report
            if priority == "now":
                assert report["deferred_ev_fallback_attempted"] is True
                assert report["deferred_ev_fallback"]["requested_priority"] == priority
            else:
                assert not report.get("deferred_ev_fallback_attempted")
            assert report["ev_charging_priority"] == priority
            assert report["proposed_ev_windows"] and report["proposed_ev_windows"][0]["start"] >= fresh.minutes_now + 60
            assert all(window["end"] <= fresh.minutes_now + 120 for window in report["proposed_ev_windows"])
            assert report["requested_ev_target_met"] is True
            assert report["planned_ev_kwh_by_departure"] >= fresh.car_charging_limit[0] - 0.002
            assert all(check["passed"] and check["final_ev_kwh"] >= fresh.car_charging_limit[0] - 0.002 for check in report["native_checks"].values())
            assert fresh.car_charging_pending["commands"][0]["ev_on"] is False

            status = execute_car_charging_plan(fresh)
            assert status[0] != "EV blocked", fresh.car_charging_report
            assert fresh.car_charging_execution["command"]["ev_on"] is False
            assert not any(service.startswith("switch") for service, _ in writes)


def test_soc_recovery_retry_does_not_cross_target_change(base):
    """A recovered home SOC cannot carry a failed retry into a changed EV target."""
    from tests.test_car_planning_priority import _priority_inputs
    from unit_test import create_predbat

    fresh = create_predbat()
    _priority_inputs(fresh, priority="now")
    settings = car_settings(fresh)
    fresh.forecast_minutes = 180
    departure = fresh.now_utc + timedelta(minutes=120)
    settings["session"]["departure"] = settings["confirmed_session"]["departure"] = departure.isoformat()
    settings["import_limit_w"] = 5000
    fresh.import_limit = 5000
    fresh.car_charging_limit[0] = 0.5
    fresh.all_active_keep = {fresh.minutes_now + minute: 80 for minute in range(5)}
    for offset in range(0, fresh.forecast_minutes, 5):
        fresh.load_minutes_step[offset] = fresh.load_minutes_step10[offset] = 0.5 * 5 / 60
        fresh.pv_forecast_minute_step[offset] = fresh.pv_forecast_minute10_step[offset] = 0
    fresh.pv_forecast_minute_step[0] = fresh.pv_forecast_minute10_step[0] = 0.5 * 5 / 60
    fresh.rate_import.update({fresh.minutes_now + minute: 50 if minute < 60 else 1 for minute in range(180)})
    fresh.rate_export.update({fresh.minutes_now + minute: 0 for minute in range(180)})
    inverter = fresh.inverters[0]
    fresh.soc_kw = fresh.reserve
    inverter.soc_kw, inverter.soc_percent = fresh.soc_kw, fresh.soc_kw * 100 / fresh.soc_max
    _set_entity(fresh, "number.test_support", "5000")

    with patch("car_charging_plan._observation_clock", side_effect=lambda: fresh.now_utc):
        unavailable = evaluate_car_charging(fresh, publish=False)
        assert unavailable["status"] in ("no_plan_found", "native_rejected"), unavailable

        fresh.car_charging_limit[0] = 0.75
        fresh.soc_kw = fresh.soc_max * 0.8
        inverter.soc_kw, inverter.soc_percent = fresh.soc_kw, 80
        report = evaluate_car_charging(fresh, publish=False)
        assert report["status"] in ("candidate", "no_plan_found", "native_rejected"), report
        if report["status"] == "candidate":
            assert report["proposed_ev_windows"][0]["start"] == fresh.minutes_now, report
        assert not report.get("deferred_ev_fallback_attempted")
        assert "deferred_ev_fallback" not in report


def test_now_cooldown_and_active_continuation(base):
    """NOW cannot waive the OFF cooldown; an already-ON EV does not acquire a new restart wait."""
    writes = now_inputs(base)
    relay = car_settings(base)["relay_entity"]
    _set_entity(base, relay, "off", last_changed=base.now_utc - timedelta(minutes=5))
    assert _continuous_grid_support_shadow(base, _options(base)) == (None, [])
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "no_plan_found" and base.car_charging_pending is None, report
    assert not writes
    _set_entity(base, relay, "on", last_changed=base.now_utc - timedelta(seconds=20))
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate" and report["proposed_ev_windows"][0]["start"] == base.minutes_now, report


def test_now_requires_both_native_forecasts(base):
    """A failed conservative replay cannot turn into a delayed or nominal-only NOW approval."""
    writes = now_inputs(base)

    def failed_conservative(*args, **kwargs):
        """Keep the actual native trajectories but reject the conservative acceptance evidence."""
        windows, checks = _replay_candidate(*args, **kwargs)
        checks["pv10"]["passed"] = False
        return windows, checks

    with patch("car_charging_plan._replay_candidate", side_effect=failed_conservative):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "native_rejected" and "immediate_start_not_validated" in report["execution_blockers"], report
    assert base.car_charging_pending is None and not writes


def test_now_partial_target_preserves_immediate_start(base):
    """Authorised shortfall planning retains the requested target and cannot move the first ON step."""
    from tests.test_car_planning_partial_apply import partial_inputs

    _, writes, _, _ = partial_inputs(base)
    car_settings(base)["ev_charging_priority"] = "now"
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "partial_candidate" and report["ev_target_shortfall_kwh"] > 0, report
    assert report["requested_ev_target_kwh"] == base.car_charging_limit[0] == 25
    assert base.car_charging_pending["commands"][0]["ev_on"]
    assert report["proposed_ev_windows"][0]["start"] == base.minutes_now
    assert execute_car_charging_plan(base)[0] != "EV blocked", base.car_charging_report
    assert all(service in ("number/set_value", "select/select_option") for service, _ in writes)
    # A fresh fixture with the same explicit partial consent still honours cooldown.
    partial_inputs(base)
    car_settings(base)["ev_charging_priority"] = "now"
    _set_entity(base, car_settings(base)["relay_entity"], "off", last_changed=base.now_utc - timedelta(minutes=5))
    assert evaluate_car_charging(base, publish=False)["status"] == "no_plan_found"
    assert base.car_charging_pending is None


def test_now_partial_before_deferred_target(base):
    """A later full target cannot pre-empt an authorised immediate start after SOC recovery."""
    writes = now_inputs(base)
    settings = car_settings(base)
    settings.update(min_off_minutes=15, import_limit_w=6000)
    base.import_limit = 6000
    _set_entity(base, "number.test_support", "6000")
    _set_entity(base, settings["relay_entity"], "off", last_changed=base.now_utc - timedelta(minutes=20))
    # A peak at minute five forces an immediate run to pause until minute
    # twenty. Waiting until minute ten instead would fit the entire target.
    base.car_charging_limit[0] = 5
    base.load_minutes_step[5] = base.load_minutes_step10[5] = 9 / 12
    inverter = base.inverters[0]
    for authorised in (False, True):
        settings["ev_partial_target_authorised"] = authorised
        base.soc_kw = inverter.soc_kw = base.soc_max * 0.25
        inverter.soc_percent = 25
        assert evaluate_car_charging(base, publish=False)["status"] == "no_plan_found"
        assert base.car_charging_pending is None
        base.soc_kw = inverter.soc_kw = base.soc_max * 0.8
        inverter.soc_percent = 80
        report = evaluate_car_charging(base, publish=False)
        assert report["requested_ev_target_kwh"] == base.car_charging_limit[0] == 5
        assert all(check["passed"] for check in report["native_checks"].values())
        if not authorised:
            assert report["requested_ev_target_met"] and report["deferred_ev_fallback_attempted"]
            assert report["proposed_ev_windows"][0]["start"] == base.minutes_now + 10
            assert not base.car_charging_pending["commands"][0]["ev_on"]
            continue
        assert report["status"] == "partial_candidate" and report["full_target_search_status"] == "no_plan_found"
        assert report["ev_target_shortfall_kwh"] > 0 and not report.get("deferred_ev_fallback_attempted")
        assert report["effective_ev_charging_priority"] == "now"
        assert [window["start"] - base.minutes_now for window in report["proposed_ev_windows"][:2]] == [0, 20]
        assert execute_car_charging_plan(base)[0] != "EV blocked" and base.car_charging_slots[0]
        assert not any(service.startswith("switch") for service, _ in writes)


def test_now_partial_after_native_rejection(base):
    """Check paired partial replays before the readiness fallback, once per calculation."""
    from car_charging_plan import _best_effort_shadow

    now_inputs(base)
    car_settings(base)["ev_partial_target_authorised"] = True
    requested = base.car_charging_limit[0]

    def reject_immediate_full(model, options, result, slots):
        """Only full-target starts fail the conservative forecast."""
        windows, checks = _replay_candidate(model, options, result, slots)
        if model.car_charging_limit[0] == requested and result.actions[0].ev_action == "on":
            checks["pv10"]["passed"] = False
            checks["pv10"]["reasons"] = ["site_import_exceeded"]
        return windows, checks

    with patch("car_charging_plan._current_household_readiness", return_value=True), patch("car_charging_plan._replay_candidate", side_effect=reject_immediate_full), patch("car_charging_plan._best_effort_shadow", wraps=_best_effort_shadow) as search:
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "partial_candidate" and report["full_target_search_status"] == "native_rejected"
        assert report["planning_ev_target_kwh"] <= report["planned_ev_kwh_by_departure"] < requested - 0.002
        assert report["proposed_ev_windows"][0]["start"] == base.minutes_now
        assert all(check["passed"] for check in report["native_checks"].values())
        assert search.call_count == 1
        assert execute_car_charging_plan(base)[0] != "EV blocked" and base.car_charging_slots[0]


def test_now_execution_rejects_a_deferred_command(base):
    """Even a re-fingerprinted schedule cannot satisfy NOW with a current OFF command."""
    writes = now_inputs(base)
    assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
    pending = base.car_charging_pending
    pending["commands"][0]["ev_on"] = False
    pending["command_fingerprint"] = command_fingerprint(pending["commands"])
    assert execute_car_charging_plan(base) == ("EV blocked", "immediate_start_not_validated")
    assert not writes


def test_now_availability_before_vehicle_soc(base):
    """An away vehicle still routes to household control before any EV energy read."""
    from tests.test_car_planning_session import session_inputs

    _, writes, _, _ = session_inputs(base)
    settings = car_settings(base)
    settings["ev_charging_priority"] = "now"
    _set_entity(base, settings["home_entity"], "not_home")
    original = base.get_state_wrapper

    def guard(*args, **kwargs):
        """Reject any direct or indirect attempt to fabricate an absent vehicle's energy."""
        entity = kwargs.get("entity_id", args[0] if args else None)
        assert entity not in (settings["soc_entity"], "sensor.test_ev_energy", "sensor.test_ev_power")
        return original(*args, **kwargs)

    with patch.object(base, "get_state_wrapper", side_effect=guard):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "household_fallback" and base.car_charging_pending is None and not writes


def test_now_completed_target_and_unsupported_controls(base):
    """NOW does not charge a satisfied target or enable an unsupported control backend."""
    now_inputs(base)
    base.car_charging_limit[0] = 0
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate" and not report["proposed_ev_windows"], report
    assert not base.car_charging_pending["commands"][0]["ev_on"]
    assert execute_car_charging_plan(base)[0] != "EV blocked", base.car_charging_report
    car_settings(base).pop("grid_charge_support")
    assert evaluate_car_charging(base, publish=False)["status"] == "invalid_input"


def run_car_planning_now_tests(base, template_available):
    """Run pure constraints independently, and real-template cases only with their actual backend."""
    test_now_pure_start_constraint()
    test_now_prefix_constraint_keeps_cooldown_and_availability()
    if template_available:
        from unit_test import create_predbat

        for test in (
            test_now_safe_active_replan,
            test_now_unsafe_active_replan,
            test_now_next_interval,
            test_now_future_peak,
            test_now_recurring_replan,
            test_now_soc_no_rewrite,
            test_now_readiness_window,
            test_readiness_failure_trace,
            test_now_dispatch_recheck,
            test_now_failed_proposal,
            test_now_active_availability,
            test_now_replan_guards,
            test_now_replan_diagnostics,
            test_now_prefix_retains_full_target_and_later_safe_restart,
            test_now_prefix_is_not_an_alternative_priority_or_household_mode,
            test_now_current_command_and_selector_event,
            test_now_never_substitutes_asap_or_cost_fallback,
            test_now_and_asap_keep_deferred_ev_plan_after_home_soc_recovers,
            test_soc_recovery_retry_does_not_cross_target_change,
            test_now_cooldown_and_active_continuation,
            test_now_requires_both_native_forecasts,
            test_now_partial_target_preserves_immediate_start,
            test_now_partial_before_deferred_target,
            test_now_partial_after_native_rejection,
            test_now_execution_rejects_a_deferred_command,
            test_now_availability_before_vehicle_soc,
            test_now_completed_target_and_unsupported_controls,
        ):
            fresh = create_predbat()
            with patch("car_charging_plan._observation_clock", side_effect=lambda: fresh.now_utc):
                test(fresh)
