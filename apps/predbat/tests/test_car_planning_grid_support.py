"""Opt-in grid-charge sharing models actual flows without adding execution authority."""

from tests.car_planning_fixtures import car_settings, configure_car_settings

from dataclasses import replace
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from types import SimpleNamespace

from car_charging_solver import BatteryConfig, EVConfig, SiteConfig, PlannerConfig, Slot, _segment, plan
from car_charging_plan import _options, _continuous_grid_support_shadow, _native_windows, _priority_block_starts, _replay, evaluate_car_charging
from prediction import Prediction
from tests.test_car_planning_native import _setup, _controls, _set_entity
from tests.test_infra import reset_rates


def test_grid_support_recorded_charge_request():
    """A synthetic 7 kW load needs battery support, not an unconstrained grid purchase."""
    battery = BatteryConfig(40, 16, 4, 3 / 0.96, 8 * 0.96, 0.95 * 0.96, 0.95 * 0.96, 4)
    ev = EVConfig(40, 4, 35, rate_kw=7, efficiency=0.9)
    site = SiteConfig(6, 0, 16, charge_import_cap_kw=6)
    flows, end = _segment(5, 1, 6, 0, battery.initial_kwh, "charge", battery, ev, site)
    assert len(flows) == 1 and abs(flows[0].grid_import_kw - 6) < 1e-10
    assert flows[0].battery_charge_kw == 0 and abs(flows[0].battery_discharge_kw - 1) < 1e-10
    assert end < battery.initial_kwh and abs(end - (battery.initial_kwh - 1 / 12 / battery.discharge_efficiency)) < 1e-10
    assert _segment(5, 1, 6, 0, battery.initial_kwh, "charge", battery, ev, SiteConfig(6, 0, 16)) is None
    for mode in ("demand", "hold"):
        assert _segment(5, 1, 0, 0, battery.initial_kwh, mode, battery, ev, site) == _segment(5, 1, 0, 0, battery.initial_kwh, mode, battery, ev, SiteConfig(6, 0, 16))


def test_grid_support_headroom_and_exhaustion():
    """Charging yields first; insufficient energy/rate never becomes a fake capped import."""
    battery = BatteryConfig(10, 5, 1, 3, 8, 0.9, 0.9, 1)
    ev = EVConfig(40, 0, 35, rate_kw=7, efficiency=0.9, pause_battery_percent=0)
    site = SiteConfig(6, 0, 16, charge_import_cap_kw=6)
    for load, pv, expected_charge, expected_discharge in ((4.5, 0, 1.5, 0), (7.5, 1, 0, 0.5), (2, 4, 3, 0)):
        flows, _ = _segment(5, load, 0, pv, 5, "charge", battery, ev, site)
        for flow in flows:
            assert abs(flow.battery_charge_kw - expected_charge) < 1e-10 and abs(flow.battery_discharge_kw - expected_discharge) < 1e-10
            assert abs(flow.grid_import_kw + pv + flow.battery_discharge_kw - load - flow.battery_charge_kw - flow.curtailed_kw) < 1e-10
    assert _segment(5, 7.5, 0, 0, 5, "charge", replace(battery, max_discharge_kw=0.5), ev, site) is None
    assert _segment(5, 7.5, 0, 0, 1.01, "charge", battery, ev, site) is None
    full_flows, full_end = _segment(5, 7.5, 0, 0, 10, "charge", battery, ev, site)
    assert len(full_flows) == 1
    assert full_flows[0].battery_charge_kw == 0 and abs(full_flows[0].battery_discharge_kw - 1.5) < 1e-10
    assert abs(full_flows[0].grid_import_kw - 6) < 1e-10
    assert abs(full_end - (10 - 1.5 / 12 / battery.discharge_efficiency)) < 1e-10
    assert _segment(5, 7.5, 0, 0, 1, "charge", battery, ev, site) is None
    flows, end = _segment(5, 4.5, 0, 0, 9.99, "charge", battery, ev, site)
    assert len(flows) == 2 and abs(end - 10) < 1e-10 and all(flow.grid_import_kw <= 6 for flow in flows)
    for value in (True, float("nan"), -1, 7):
        try:
            plan([Slot(0, 0, 5, 0.1, 0, 10, 0)], ev, battery, replace(site, charge_import_cap_kw=value), PlannerConfig())
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid support cap accepted")


def _support_fixture(base):
    """Explicit shadow setting and cached entities authorise modelling, never control."""
    _setup(base, minutes=60)
    base.set_read_only = base.set_discharge_during_charge = True
    car_settings(base).update(control_model="deye_solarman", grid_charge_support={"enabled_entity": "switch.test_grid_support", "limit_entity": "number.test_grid_support"})
    _set_entity(base, "switch.test_grid_support", "on")
    _set_entity(base, "number.test_grid_support", "6000")


def test_grid_support_continuous_ev_before_solar():
    """Grid and battery can supply an uninterrupted fixed-rate EV block before departure."""
    battery = BatteryConfig(32.154, 12.21852, 3.2154, 3 / 0.96, 8.192 * 0.96, 0.97 * 0.96, 0.97 * 0.96, 3.2154)
    ev = EVConfig(25, 3.25, 3.25 + 6.77 * 0.92, rate_kw=6.77, efficiency=0.92, deadline_min=60, initial_off_minutes=10)
    slots = [Slot(index, index * 5, 5, 0.5 / 12, 0 if index < 12 else 1, 10 if index < 12 else 0, 0) for index in range(24)]
    result = plan(slots, ev, battery, SiteConfig(6, 0, 16, charge_import_cap_kw=6), PlannerConfig(allowed_battery_modes=("charge",)))
    assert result.status == "feasible" and result.diagnostics.ev_stop_target_met
    assert all(action.ev_action == "on" and abs(action.ev_on_minutes - 5) < 1e-8 for action in result.actions[:12])
    assert all(action.ev_action == "off" for action in result.actions[12:])
    assert abs(sum(action.ev_delivered_kwh for action in result.actions) - 6.77) < 1e-8
    assert all(abs(segment.ev_kw - 6.77) < 1e-8 and abs(segment.battery_discharge_kw - 1.27) < 1e-8 for action in result.actions[:12] for segment in action.segments)
    # A higher target cannot be rescued by the cheap sunshine AFTER departure.
    missed = plan(slots, replace(ev, stop_soc_kwh=25), battery, SiteConfig(6, 0, 16, charge_import_cap_kw=6), PlannerConfig())
    assert missed.status == "bounded_no_plan" and not missed.actions


def test_grid_support_options_fail_closed(base):
    """Wrong models, missing apply observations or unavailable caps fail closed."""
    _support_fixture(base)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        assert _options(base)["grid_charge_support_w"] == 6000
        for change in ({"control_model": "native"}, {"grid_charge_support": True}):
            original = deepcopy(car_settings(base))
            car_settings(base).update(change)
            try:
                _options(base)
            except ValueError:
                pass
            else:
                raise AssertionError("Grid sharing accepted outside its contract")
            configure_car_settings(base, original)
        car_settings(base)["mode"] = "apply"
        assert "measured_ev_soc_required" in _options(base)["entity_blockers"]
        car_settings(base)["mode"] = "shadow"
        for entity, value in (("switch.test_grid_support", "off"), ("number.test_grid_support", "unavailable"), ("number.test_grid_support", "nan"), ("number.test_grid_support", "6500")):
            _support_fixture(base)
            _set_entity(base, entity, value)
            assert "grid_charge_support_unavailable" in _options(base)["entity_blockers"]
    _support_fixture(base)
    before = _controls(base)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("inverter_service_control.validate_template"):
        report = evaluate_car_charging(base, publish=False)
    assert report["grid_charge_support_w"] == 6000 and not report["execution_enabled"]
    assert _controls(base) == before and not getattr(base, "plan_grid_charge_support_w", 0)
    assert getattr(base, "car_charging_pending", None) is None


def test_grid_support_continuous_candidate_is_paired(base):
    """Continuity changes real reservations, keeps both gates, and falls back on replay failure."""
    _support_fixture(base)
    before = _controls(base)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = _options(base)
    chosen, attempts = _continuous_grid_support_shadow(base, options)
    assert chosen is not None and 1 <= len(attempts) <= 12
    result, slots, windows, checks = chosen
    assert all(check["passed"] for check in checks.values())
    assert all(a["end"] == b["start"] for a, b in zip(windows[0], windows[0][1:]))
    assert all(abs(window["kwh"] - 6.77 / 12) < 1e-8 for window in windows[0])
    assert _controls(base) == before
    for change in ({"grid_charge_support_w": 0}, {"house_only": True}):
        assert _continuous_grid_support_shadow(base, {**options, **change}) == (None, [])
    for change in ({"mode": "apply"}, {"initially_on": True, "initial_off_minutes": 0, "deadline": 30}):
        continued, runs = _continuous_grid_support_shadow(base, {**options, **change})
        assert continued is not None and all(check["passed"] for check in continued[3].values())
        if change.get("initially_on"):
            assert len(runs) == 1 and runs[0]["start_offset"] == 0
    assert _controls(base) == before
    with patch("car_charging_plan._replay_candidate", return_value=(windows, {"nominal": {"passed": False}, "pv10": {"passed": True}})):
        rejected, attempts = _continuous_grid_support_shadow(base, options)
    assert rejected is None and all(not attempt["native_passed"] for attempt in attempts)


def _priority_test_base(rates=None, solar_kwh=0):
    """Build a compact rate/PV view for priority-window shortlist tests."""
    rates = rates or {minute: 10.0 for minute in range(1000)}
    return SimpleNamespace(
        car_charging_rate=[6.0],
        inverter_hybrid=False,
        inverter_limit=20.0,
        inverter_loss=1.0,
        load_minutes_step={minute: 0.0 for minute in range(1000)},
        load_minutes_step10={minute: 0.0 for minute in range(1000)},
        minutes_now=0,
        pv_ac_limit=0.0,
        pv_forecast_minute_step={minute: solar_kwh for minute in range(1000)},
        pv_forecast_minute10_step={minute: solar_kwh for minute in range(1000)},
        rate_export={minute: 0.0 for minute in range(1000)},
        rate_import=rates,
    )


def test_cost_priority_shortlist_retains_baseline_and_samples_ties():
    """The prior twelve cost starts remain while twelve stratified ties extend coverage."""
    base = _priority_test_base()
    options = {"ev_charging_priority": "cost", "initially_on": False}

    selected = _priority_block_starts(base, options, first=0, last=775, duration=130)
    starts = [start for start, _ in selected]

    assert starts[:12] == list(range(0, 60, 5))
    assert 710 in starts
    assert len(starts) == len(set(starts))
    assert len(starts) <= 24


def test_cost_priority_shortlist_keeps_cheaper_starts_and_other_priorities():
    """Every strictly cheaper candidate survives without changing non-cost priorities."""
    rates = {minute: 10.0 for minute in range(1000)}
    cheaper_rates = {0: 1.0, 5: 2.0, 10: 3.0, 15: 4.0}
    rates.update(cheaper_rates)
    base = _priority_test_base(rates)
    cost_options = {"ev_charging_priority": "cost", "initially_on": False}
    selected = _priority_block_starts(base, cost_options, first=0, last=775, duration=5)
    starts = [start for start, _ in selected]

    assert set(cheaper_rates).issubset(starts)
    assert len(starts) == len(set(starts))
    assert len(starts) <= 24
    assert _priority_block_starts(base, {"ev_charging_priority": "now", "initially_on": False}, 0, 60, 5) == [(0, "immediate")]
    assert _priority_block_starts(base, {"ev_charging_priority": "asap", "initially_on": False}, 0, 60, 5) == [(start, "deadline_or_no_opportunity") for start in range(0, 60, 5)]
    assert _priority_block_starts(_priority_test_base(solar_kwh=1.0), {"ev_charging_priority": "solar", "initially_on": False}, 0, 60, 5) == [(start, "solar_surplus_only") for start in range(0, 60, 5)]


def test_active_ev_session_keeps_safe_current_step_across_replan(base):
    """A conservative load spike must not erase a safe active prefix."""
    _support_fixture(base)
    car_settings(base)["ev_charging_priority"] = "asap"
    # The first five-minute EV interval is safe. The following PV10 load peak
    # makes one uninterrupted block unsafe, but is safe with the EV paused.
    base.load_minutes_step10[5] = 8.5 * 5 / 60
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = _options(base)
    options.update(initially_on=True, initial_off_minutes=0)

    chosen, attempts = _continuous_grid_support_shadow(base, options)

    assert chosen is not None, attempts
    result, _, windows, checks = chosen
    assert result.actions[0].ev_action == "on"
    assert result.actions[1].ev_action == "off", result.actions[:3]
    assert windows[0][0]["start"] == base.minutes_now and windows[0][0]["end"] == base.minutes_now + 5, (windows, attempts)
    assert all(check["passed"] for check in checks.values()), checks
    assert all(check["final_ev_kwh"] >= base.car_charging_limit[0] - 0.002 for check in checks.values()), checks
    assert all(check["peak_import_w"] <= options["import_limit_w"] for check in checks.values()), checks
    assert all(check["minimum_battery_kwh"] >= base.reserve - 0.002 for check in checks.values()), checks


def test_cost_priority_tie_search_samples_late_candidate():
    """Equal EV-cost starts are spread so a later coupled-cost winner stays in the bounded search."""
    base = SimpleNamespace(
        car_charging_limit=[13.0],
        car_charging_loss=1.0,
        car_charging_rate=[6.0],
        minutes_now=0,
        rate_export={minute: 0.0 for minute in range(1000)},
        rate_import={minute: 10.0 for minute in range(1000)},
    )
    options = {
        "arrival": 0,
        "control_model": "deye_solarman",
        "deadline": 905,
        "ev_charging_priority": "cost",
        "ev_soc": 0.0,
        "grid_charge_support_w": 6000,
        "house_only": False,
        "initial_off_minutes": 10,
        "initially_on": False,
        "mode": "shadow",
        "off_minutes": 10,
        "self_consumption_first": False,
    }

    def build_candidate(_, trial):
        """Make the omitted late block cheaper while keeping every trial structurally valid."""
        block = trial.get("ev_continuous_block")
        cost = 0.0 if block and block[0] == 710 else 10.0 if block else 100.0
        result = SimpleNamespace(
            actions=[SimpleNamespace(battery_mode="demand", discharge_limit_kw=None)],
            status="feasible",
            total_cost=cost,
        )
        return result, []

    def replay_candidate(_, trial, result, slots):
        """Treat fixed blocks as paired-safe; the unrestricted fallback remains rejected."""
        passed = trial.get("ev_continuous_block") is not None
        checks = {name: {"passed": passed} for name in ("nominal", "pv10")}
        return ([], [], []), checks

    with (
        patch("car_charging_plan._solar_surplus_kwh", return_value=0),
        patch("car_charging_plan.build_candidate", side_effect=build_candidate),
        patch("car_charging_plan._replay_candidate", side_effect=replay_candidate),
    ):
        chosen, attempts = _continuous_grid_support_shadow(base, options)

    assert chosen is not None and chosen[0].total_cost == 0.0
    assert any(attempt.get("selected") and attempt.get("start_offset") == 710 for attempt in attempts)
    assert len([attempt for attempt in attempts if "start_offset" in attempt]) <= 24


def test_cost_priority_compares_safe_initial_demand_with_ordinary_candidate():
    """A feasible current Demand step must not hide cheaper, paired-safe charging now."""
    base = _priority_test_base()
    base.car_charging_limit = [13.0]
    base.car_charging_loss = 1.0
    options = {
        "arrival": 0,
        "beam": 512,
        "control_model": "deye_solarman",
        "deadline": 905,
        "ev_charging_priority": "cost",
        "ev_soc": 0.0,
        "grid_charge_support_w": 6000,
        "house_only": False,
        "initial_off_minutes": 10,
        "initially_on": False,
        "mode": "apply",
        "off_minutes": 10,
        "self_consumption_first": True,
    }

    def build(_, trial):
        constrained = trial.get("initial_demand_only", False)
        mode = "demand" if constrained else "charge"
        cost = 2.0 if constrained else ordinary_cost
        if "ev_continuous_block" not in trial:
            cost = 100.0
        return SimpleNamespace(actions=[SimpleNamespace(battery_mode=mode, discharge_limit_kw=None)], status="feasible", total_cost=cost), []

    for ordinary_safe, ordinary_cost, expected_mode, expected_cost in ((True, 1.0, "charge", 1.0), (True, 2.0, "demand", 2.0), (False, 1.0, "demand", 2.0)):

        def replay(_, trial, result, slots):
            safe = trial.get("initial_demand_only", False) or ordinary_safe
            return ([], [], []), {"nominal": {"passed": True}, "pv10": {"passed": safe}}

        with (
            patch("car_charging_plan._priority_block_starts", return_value=[(0, "coupled_cost")]),
            patch("car_charging_plan.build_candidate", side_effect=build),
            patch("car_charging_plan._replay_candidate", side_effect=replay),
        ):
            chosen, attempts = _continuous_grid_support_shadow(base, options)

        assert chosen is not None and chosen[0].total_cost == expected_cost
        assert chosen[0].actions[0].battery_mode == expected_mode
        assert len([attempt for attempt in attempts if "start_offset" in attempt]) == 2


def test_apply_cost_refines_representative_starts_even_after_a_feasible_result():
    """Feasibility at a narrow beam must not prevent bounded economic refinement."""
    base = _priority_test_base()
    base.car_charging_limit = [13.0]
    base.car_charging_loss = 1.0
    options = {
        "arrival": 0,
        "beam": 128,
        "control_model": "deye_solarman",
        "deadline": 905,
        "ev_charging_priority": "cost",
        "ev_soc": 0.0,
        "grid_charge_support_w": 6000,
        "house_only": False,
        "initial_off_minutes": 10,
        "initially_on": False,
        "mode": "apply",
        "off_minutes": 10,
        "self_consumption_first": False,
    }
    ranked = [(index * 5, "coupled_cost") for index in range(24)]

    for refined_safe in (True, False):
        calls = []

        def build(_, trial):
            block = trial.get("ev_continuous_block")
            calls.append((trial["beam"], block))
            cost = 1.0 if trial["beam"] == 512 and block and block[0] == 115 else 10.0
            if block is None:
                cost = 100.0
            result = SimpleNamespace(actions=[SimpleNamespace(battery_mode="demand", discharge_limit_kw=None)], status="feasible", total_cost=cost)
            return result, []

        def replay(_, trial, result, slots):
            safe = trial["beam"] != 512 or refined_safe
            return ([], [], []), {"nominal": {"passed": True}, "pv10": {"passed": safe}}

        with (
            patch("car_charging_plan._priority_block_starts", return_value=ranked),
            patch("car_charging_plan.build_candidate", side_effect=build),
            patch("car_charging_plan._replay_candidate", side_effect=replay),
        ):
            chosen, attempts = _continuous_grid_support_shadow(base, options)

        assert chosen is not None and chosen[0].total_cost == (1.0 if refined_safe else 10.0)
        assert {block[0] for beam, block in calls if beam == 128 and block} == {start for start, _ in ranked}
        assert [(beam, block[0]) for beam, block in calls if beam == 512] == [(512, start) for start in [0, 35, 75, 115]]
        selected = next(attempt for attempt in attempts if attempt.get("selected"))
        assert selected["beam_width"] == (512 if refined_safe else 128)
        assert len(attempts) == 29


def test_grid_support_replay_rejects_hidden_reserve_tail(base):
    """The independent bridge uses exact intra-step peaks even without companion import diagnostics."""
    _support_fixture(base)
    base.forecast_minutes = base.end_record = 5
    base.soc_kw = base.reserve + 0.1
    base.car_charging_limit = [0] * len(base.car_charging_limit)
    base.load_minutes_step = base.load_minutes_step10 = {0: 6.5 / 12}
    base.pv_forecast_minute_step = base.pv_forecast_minute10_step = {0: 0}
    options = dict(
        mode="shadow", control_model="deye_solarman", grid_charge_support_w=5000, ev_soc=0, import_limit_w=6000, terminal_min=base.reserve, initially_on=False, initial_off_minutes=10, pause=15, restart=25, arrival=0, deadline=5, off_minutes=10, load_cap=16
    )
    result = SimpleNamespace(actions=[SimpleNamespace(slot_index=0, battery_mode="charge", ev_action="off")])
    slots = [Slot(0, 0, 5, 6.5 / 12, 0, 10, 0)]
    original = Prediction.run_prediction

    def without_diagnostic(pred, *args, **kwargs):
        """Simulate independent installation of the combined PR without the diagnostic PR."""
        returned = original(pred, *args, **kwargs)
        pred.import_limit_diagnostics = None
        return returned

    with patch.object(Prediction, "run_prediction", without_diagnostic):
        check = _replay(base, options, result, slots, _native_windows(base, result, slots), 0)
    assert not check["passed"] and "site_import_exceeded" in check["reasons"]
    assert abs(check["peak_import_w"] - 6500) < 1e-6 and check["checked_minutes"] == 5


def test_grid_support_capped_plan_replays_without_pv_and_with_solar(base):
    """Battery support can make a no-PV EV schedule safe; both full native traces enforce the cap."""
    safe_solar_plan = None
    for sunny in (False, True):
        _support_fixture(base)
        base.forecast_minutes = base.end_record = 360
        reset_rates(base, 10, 0)
        base.rate_import.update({base.minutes_now + minute: 40 for minute in range(180, 360)})
        base.soc_kw = base.soc_max * 0.40
        # Hold the same terminal floor without rewarding extra end-of-horizon stock.
        base.metric_battery_value_scaling = 0
        base.load_minutes_step = base.load_minutes_step10 = {minute: 2 / 12 for minute in range(0, 360, 5)}
        base.pv_forecast_minute_step = base.pv_forecast_minute10_step = {minute: 4 / 12 if sunny and minute >= 180 else 0 for minute in range(0, 360, 5)}
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            options = _options(base)
        chosen, attempts = _continuous_grid_support_shadow(base, options)
        if not sunny:
            assert chosen is not None
            result, slots, windows, checks = chosen
            assert all(check["passed"] and check["checked_minutes"] == 360 and check["peak_import_w"] <= 6000 for check in checks.values())
            assert all(check["final_ev_kwh"] >= 3 and check["minimum_battery_kwh"] >= base.reserve - 0.002 for check in checks.values())
            assert all(limit < base.soc_max for limit in windows[2])
            assert any(action.ev_action == "on" for action in result.actions)
            assert any(attempt.get("selected") and attempt.get("native_passed") for attempt in attempts)
            continue

        assert chosen is not None
        result, slots, windows, checks = chosen
        assert all(check["passed"] and check["final_ev_kwh"] >= 3 for check in checks.values())
        assert all(window["end"] <= base.minutes_now + 60 for window in windows[0])
        assert all(limit < base.soc_max for limit in windows[2])
        assert any(action.pv_kwh > 0 for action in result.actions)
        safe_solar_plan = result
    assert safe_solar_plan is not None


def test_initial_demand_is_a_scoped_search_constraint():
    """Consistent demand-first actions can still use later grid preparation for the same floor."""
    slots = [Slot(index, index * 5, 5, 0, 0, 10, 0) for index in range(3)]
    battery = BatteryConfig(10, 2, 1, 3, 8, 1, 1, 2.4, terminal_value_per_kwh=100)
    ev = EVConfig(40, 0, 0, rate_kw=7, efficiency=0.9, deadline_min=15)
    site = SiteConfig(6, 0, 16)
    config = PlannerConfig(beam_width=None, allowed_battery_modes=("demand", "charge"))
    default = plan(slots, ev, battery, site, config)
    preferred = plan(slots, ev, battery, site, replace(config, initial_battery_mode="demand"))
    assert default.actions[0].battery_mode == "charge"
    assert preferred.status == "feasible" and preferred.actions[0].battery_mode == "demand"
    assert preferred.actions[0].grid_import_kwh == 0 and preferred.actions[0].battery_soc_kwh_end == 2
    assert any(action.battery_mode == "charge" for action in preferred.actions[1:])
    assert preferred.diagnostics.final_battery_soc_kwh >= 2.4
    for mode in (True, "unsupported", "hold"):
        try:
            plan(slots, ev, battery, site, replace(config, initial_battery_mode=mode))
        except ValueError:
            pass
        else:
            raise AssertionError("Unsupported initial mode accepted")


def test_self_consumption_preference_is_paired_and_explicit(base):
    """Opt-in sources preference changes the search, not source settings or replay guards."""
    _support_fixture(base)
    car_settings(base).update(self_consumption_first=True, ev_charging_priority="asap")
    before = deepcopy(base.args)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = _options(base)
    chosen, attempts = _continuous_grid_support_shadow(base, options)
    assert chosen is not None and chosen[0].actions[0].battery_mode == "demand"
    assert attempts[0]["initial_demand_only"] is True and attempts[0]["native_passed"]
    assert all(check["passed"] for check in chosen[3].values())
    assert base.args == before and not getattr(base, "car_charging_pending", None)
    # Force the initial-demand trial to fail independent replay. The fallback
    # must be separately checked, rather than hiding the rejection or dropping a gate.
    from car_charging_plan import _replay_candidate as original

    def reject_demand(base, trial, result, slots):
        """Inject a paired-check failure only in the preferred trial."""
        windows, checks = original(base, trial, result, slots)
        if trial.get("initial_demand_only"):
            checks["pv10"]["passed"] = False
        return windows, checks

    with patch("car_charging_plan._replay_candidate", side_effect=reject_demand):
        fallback, attempts = _continuous_grid_support_shadow(base, options)
    assert fallback is not None and all(check["passed"] for check in fallback[3].values())
    assert attempts[0]["initial_demand_only"] and not attempts[0]["native_passed"]
    assert not attempts[1]["initial_demand_only"] and attempts[1]["native_passed"]
    assert base.args == before
    for value in ("yes", 1, None):
        car_settings(base)["self_consumption_first"] = value
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            try:
                _options(base)
            except ValueError:
                pass
            else:
                raise AssertionError("Non-boolean source preference accepted")


def test_joint_native_reference_reuses_identical_ev_pattern_and_native_battery_windows(base):
    """The cost baseline is the current native battery schedule plus the candidate EV schedule."""
    from car_charging_household import _replay_native_joint_plan

    _setup(base, minutes=10)
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(2)]
    candidate = SimpleNamespace(
        actions=(
            SimpleNamespace(slot_index=0, battery_mode="demand", ev_action="on", discharge_limit_kw=None),
            SimpleNamespace(slot_index=1, battery_mode="demand", ev_action="off", discharge_limit_kw=None),
        )
    )
    ev_windows = _native_windows(base, candidate, slots)[0]
    snapshot = {
        "plan_valid": True,
        "charge_windows": [{"start": base.minutes_now + 5, "end": base.minutes_now + 10}],
        "charge_limits": [base.soc_max],
    }
    replayed = []

    def capture_replay(_base, _options, result, observed_slots, windows, scenario):
        """Record the replay contract without replacing its schedule construction."""
        replayed.append((result, observed_slots, windows, scenario))
        return {"passed": True, "reasons": [], "checked_minutes": 10}

    with patch("car_charging_plan._replay", side_effect=capture_replay):
        result, windows, checks = _replay_native_joint_plan(base, {}, snapshot, candidate, slots, ev_windows)

    assert windows[0] == ev_windows
    assert [(action.battery_mode, action.ev_action) for action in result.actions] == [("demand", "on"), ("charge", "off")]
    assert [item[2][0] for item in replayed] == [ev_windows, ev_windows]
    assert [item[3] for item in replayed] == [0, 1]
    assert all(check["passed"] for check in checks.values())


def test_native_plan_snapshot_clips_only_to_replay_horizon_and_preserves_provenance(base):
    """An active native window and one crossing the horizon remain exact except for clipped bounds."""
    from car_charging_household import _snapshot_native_plan, _replay_native_joint_plan

    _setup(base, minutes=10)
    now = base.minutes_now
    first = {"start": now - 5, "end": now + 5, "average": 8.1, "target": base.soc_max * 0.88, "mode": "charge", "source": "native"}
    second = {"start": now + 5, "end": now + 15, "average": 4.2, "target": base.soc_max, "mode": "charge", "source": "native"}
    base.plan_valid = True
    base.plan_made_by_version = "current-cycle-version"
    base.plan_last_updated = base.now_utc
    base.plan_last_updated_minutes = now
    base.charge_window_best = [deepcopy(first), deepcopy(second)]
    base.charge_limit_best = [first["target"], second["target"]]
    base.export_window_best = []
    base.export_limits_best = []

    snapshot = _snapshot_native_plan(base)

    expected_first = {**first, "start": now}
    expected_second = {**second, "end": now + base.forecast_minutes}
    assert snapshot == {
        "plan_valid": True,
        "plan_provenance": {
            "plan_made_by_version": "current-cycle-version",
            "plan_last_updated": base.now_utc,
            "plan_last_updated_minutes": now,
        },
        "charge_windows": [expected_first, expected_second],
        "charge_limits": [first["target"], second["target"]],
    }

    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(2)]
    candidate = SimpleNamespace(actions=tuple(SimpleNamespace(slot_index=index, battery_mode="demand", ev_action="on" if index == 0 else "off", discharge_limit_kw=None) for index in range(2)))
    ev_windows = _native_windows(base, candidate, slots)[0]
    replayed = []

    def capture_replay(_base, _options, result, observed_slots, windows, scenario):
        """Record the clipped native charge modes replayed alongside the fixed EV slots."""
        replayed.append(([(action.battery_mode, action.ev_action) for action in result.actions], windows, scenario))
        return {"passed": True, "reasons": [], "checked_minutes": base.forecast_minutes}

    with patch("car_charging_plan._replay", side_effect=capture_replay):
        result, windows, checks = _replay_native_joint_plan(base, {}, snapshot, candidate, slots, ev_windows)

    assert result.actions[0].battery_mode == result.actions[1].battery_mode == "charge"
    assert windows[1] == snapshot["charge_windows"]
    assert [item[2] for item in replayed] == [0, 1]
    assert all(check["passed"] for check in checks.values())


def test_native_plan_snapshot_accepts_empty_plan_and_rejects_unsafe_shapes(base):
    """Empty demand-only plans are valid; malformed, overlapping, misaligned and export plans fail closed."""
    from car_charging_household import _snapshot_native_plan

    _setup(base, minutes=60)
    now = base.minutes_now
    base.plan_valid = True
    base.export_window_best = []
    base.export_limits_best = []
    base.charge_window_best = []
    base.charge_limit_best = []
    assert _snapshot_native_plan(base)["charge_windows"] == []

    invalid_plans = (
        ([{"start": now, "end": now + 10}, {"start": now + 5, "end": now + 15}], [base.soc_max, base.soc_max], [], []),
        ([{"start": now + 1, "end": now + 10}], [base.soc_max], [], []),
        ([{"start": now, "target": base.soc_max}], [base.soc_max], [], []),
        ([{"start": now, "end": now + 5}], [base.soc_max], [{"start": now, "end": now + 5}], [base.soc_max]),
    )
    for windows, limits, export_windows, export_limits in invalid_plans:
        base.charge_window_best = windows
        base.charge_limit_best = limits
        base.export_window_best = export_windows
        base.export_limits_best = export_limits
        assert _snapshot_native_plan(base) is None


def _generated_reference_inputs(base, minutes=15, low_rates=None):
    """Build a short real native replay with one fixed EV reservation."""
    from car_charging_plan import _replay_candidate, build_native_slots

    _setup(base, minutes=minutes)
    for name in ("manual_charge_times", "manual_demand_times", "manual_freeze_charge_times", "manual_export_times", "manual_freeze_export_times"):
        setattr(base, name, [])
    base.all_active_keep = {}
    base.car_charging_limit[0] = 0.5
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    base.low_rates = deepcopy(low_rates) if low_rates is not None else [{"start": base.minutes_now, "end": base.minutes_now + minutes, "average": 8.0}]
    options = {
        "arrival": 0,
        "beam": 512,
        "battery_min_window_minutes": 5,
        "control_model": "deye_solarman",
        "deadline": minutes,
        "ev_charging_priority": "cost",
        "ev_soc": 0.0,
        "grid_charge_support_w": 0,
        "import_limit_w": 10000,
        "initial_off_minutes": 10,
        "initially_on": False,
        "load_cap": None,
        "mode": "apply",
        "off_minutes": 5,
        "pause": 10,
        "restart": 10,
        "terminal_min": base.reserve,
    }
    slots = build_native_slots(base, options)
    result = SimpleNamespace(
        status="feasible",
        total_cost=0,
        actions=tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="on" if slot.index == 0 else "off", discharge_limit_kw=None) for slot in slots),
    )
    _, checks = _replay_candidate(base, options, result, slots)
    assert all(check["passed"] for check in checks.values()), checks
    return options, slots, result, checks


def test_generated_low_rates_reference_replays_fixed_ev_and_normalises_reserve(base):
    """Generated references use independent low-rate geometry, reserve-safe levels, and real paired replay."""
    import car_charging_household

    options, slots, candidate, candidate_checks = _generated_reference_inputs(base)
    options["grid_charge_support_w"] = 6000
    fixed_schedule_builder = getattr(car_charging_household, "_fixed_ev_action_schedule", None)
    generator = getattr(car_charging_household, "_generate_low_rates_native_reference", None)
    assert callable(fixed_schedule_builder), "fixed EV action extraction must be explicit and battery-independent"
    assert callable(generator), "unsafe ordinary references need a bounded low_rates reference generator"

    class BatteryOpaqueAction:
        """Expose only EV identity; accidental candidate-battery reads fail the test."""

        def __init__(self, action):
            self.slot_index = action.slot_index
            self.ev_action = action.ev_action

        @property
        def battery_mode(self):
            raise AssertionError("Generated reference read a candidate battery action")

        @property
        def discharge_limit_kw(self):
            raise AssertionError("Generated reference read a candidate discharge limit")

    opaque_candidate = SimpleNamespace(actions=tuple(BatteryOpaqueAction(action) for action in candidate.actions))
    original_low_rates = deepcopy(base.low_rates)
    original_schedule = tuple((slot.index, "on" if slot.index == 0 else "off") for slot in slots)
    assert fixed_schedule_builder(opaque_candidate, slots) == original_schedule

    reference = generator(base, options, original_schedule, candidate_checks)

    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["source_kind"] == "copied_low_rates_geometry_fixed_ev_schedule"
    assert reference["provenance"]["eligible_target_levels_percent"] == [0, 11, 25, 50, 75, 100]
    assert reference["provenance"]["paired_evaluations"] <= 768
    assert reference["windows"][0] == _native_windows(base, candidate, slots)[0]
    assert [(action.slot_index, action.ev_action) for action in reference["result"].actions] == list(original_schedule)
    assert all(action.battery_mode in ("demand", "charge") for action in reference["result"].actions)
    assert all(check["checked_minutes"] == base.forecast_minutes and check["passed"] for check in reference["checks"].values())
    assert all(abs(reference["checks"][name]["final_ev_kwh"] - candidate_checks[name]["final_ev_kwh"]) <= 0.002 for name in ("nominal", "pv10"))
    assert all(limit >= base.reserve for limit in reference["windows"][2])
    assert all(limit > 0 for limit in reference["windows"][2])
    assert base.low_rates == original_low_rates

    charge_only_slots = [SimpleNamespace(**slot.__dict__, allowed_battery_modes=("charge",)) for slot in slots]
    positive_reference = generator(base, options, original_schedule, candidate_checks, charge_only_slots)
    assert positive_reference["status"] == "paired_safe", positive_reference
    assert positive_reference["provenance"]["selected_target_levels_percent"] == [11]
    assert positive_reference["windows"][1] == [{"start": base.minutes_now, "end": base.minutes_now + 15, "average": 8.0}]


def test_generated_reference_targets_are_executable_with_and_without_shared_support(base):
    """Every generated target obeys the executor's strict reserve and shared-support command contract."""
    from car_charging_household import _generate_low_rates_native_reference
    from car_charging_execute import _intent

    for support, fractional_reserve in ((0, False), (6000, False), (6000, True)):
        options, slots, candidate, checks = _generated_reference_inputs(base)
        options["grid_charge_support_w"] = support
        if fractional_reserve:
            base.reserve = base.soc_max * 0.101
        inverter = SimpleNamespace(inverter_type="DeyeSolarman", reserve_percent=base.reserve * 100 / base.soc_max)
        schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)
        reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
        assert reference["status"] == "paired_safe", reference
        eligible = reference["provenance"]["eligible_target_levels_percent"]
        assert eligible == ([0, 100] if not support else [0, 12 if fractional_reserve else 11, 25, 50, 75, 100])
        for target in eligible + reference["provenance"]["selected_target_levels_percent"]:
            command = {"target_soc": target, "freeze": False, "ev_on": False, "power_w": None}
            assert _intent(command, inverter, bool(support)) == (target, False, None)


def test_generated_low_rates_reference_fails_closed_for_manual_overrides_and_ev_mismatch(base):
    """Manual mode requests and changed EV delivery cannot be hidden by a generated reference."""
    import car_charging_household

    options, _slots, candidate, candidate_checks = _generated_reference_inputs(base)
    generator = getattr(car_charging_household, "_generate_low_rates_native_reference", None)
    assert callable(generator), "unsafe ordinary references need a bounded low_rates reference generator"
    fixed_schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)

    base.manual_demand_times = [base.minutes_now]
    manual_reference = generator(base, options, fixed_schedule, candidate_checks)
    assert manual_reference["status"] != "paired_safe"
    assert manual_reference["reason"] == "manual_override_active"
    base.manual_demand_times = []

    constrained_slots = [SimpleNamespace(**slot.__dict__, allowed_battery_modes=("demand",) if slot.index == 0 else ("demand", "charge")) for slot in _slots]
    base.manual_demand_times = [base.minutes_now]
    constrained_reference = generator(base, options, fixed_schedule, candidate_checks, constrained_slots)
    assert constrained_reference["status"] == "paired_safe", constrained_reference
    assert constrained_reference["result"].actions[0].battery_mode == "demand"
    assert "generated_action_violates_native_allowed_modes" in constrained_reference["provenance"]["rejected_proposal_reasons"]
    base.manual_demand_times = []

    charge_override_slots = [SimpleNamespace(**slot.__dict__, allowed_battery_modes=("demand", "charge")) for slot in _slots]
    base.manual_charge_times = [base.minutes_now]
    manual_charge_reference = generator(base, options, fixed_schedule, candidate_checks, charge_override_slots)
    assert manual_charge_reference["status"] != "paired_safe"
    assert manual_charge_reference["reason"] == "manual_target_override_unsupported"
    base.manual_charge_times = []

    mismatched_checks = deepcopy(candidate_checks)
    for check in mismatched_checks.values():
        check["final_ev_kwh"] += 0.1
    mismatched_reference = generator(base, options, fixed_schedule, mismatched_checks)
    assert mismatched_reference["status"] != "paired_safe"
    assert mismatched_reference["reason"] == "ev_delivery_mismatch"

    original_low_rates = deepcopy(base.low_rates)
    base.low_rates = [{"start": base.minutes_now, "end": base.minutes_now, "average": 8.0}]
    invalid_reference = generator(base, options, fixed_schedule, candidate_checks)
    assert invalid_reference["status"] != "paired_safe"
    assert invalid_reference["reason"] == "low_rates_geometry_invalid"
    assert base.low_rates == [{"start": base.minutes_now, "end": base.minutes_now, "average": 8.0}]
    base.low_rates = original_low_rates

    base.all_active_keep = {base.minutes_now: 90}
    floor_reference = generator(base, options, fixed_schedule, candidate_checks)
    assert floor_reference["status"] != "paired_safe"
    assert "domestic_manual_floor" in floor_reference["provenance"]["failure_reasons"]
    base.all_active_keep = {}

    original_low_rates = deepcopy(base.low_rates)
    base.low_rates = []
    missing_reference = generator(base, options, fixed_schedule, candidate_checks)
    assert missing_reference["status"] != "paired_safe"
    assert missing_reference["reason"] == "low_rates_unavailable"
    base.low_rates = original_low_rates

    with patch("car_charging_household.GENERATED_REFERENCE_MAX_PAIRED_EVALUATIONS", 1):
        exhausted_reference = generator(base, options, fixed_schedule, candidate_checks)
    assert exhausted_reference["status"] == "blocked"
    assert exhausted_reference["reason"] == "search_budget_exhausted"


def test_generated_reference_retains_safe_result_when_refinement_budget_ends(base):
    """A finite search must retain a fully replayed safe reference found before its budget ends."""
    from car_charging_household import _generate_low_rates_native_reference

    options, slots, candidate, checks = _generated_reference_inputs(base)
    schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)
    with patch("car_charging_household.GENERATED_REFERENCE_MAX_PAIRED_EVALUATIONS", 2):
        reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["search_budget_exhausted"] is True
    assert reference["provenance"]["paired_evaluations"] == 2
    assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes for check in reference["checks"].values())


def test_generated_reference_refines_native_targets_between_coarse_levels(base):
    """Real replay finds the least-cost 26% start target rather than stopping near the coarse 50% seed."""
    from car_charging_household import _generate_low_rates_native_reference
    from car_charging_plan import _replay_candidate, build_native_slots

    options, _slots, _candidate, _checks = _generated_reference_inputs(base)
    base.soc_max, base.reserve, base.soc_kw = 10.0, 1.0, 2.4
    base.low_rates = [{"start": base.minutes_now, "end": base.minutes_now + 10, "average": 10.0}]
    options.update(grid_charge_support_w=6000, import_limit_w=6000, restart=25, terminal_min=base.reserve)
    slots = build_native_slots(base, options)
    candidate = SimpleNamespace(
        status="feasible",
        total_cost=None,
        actions=tuple(SimpleNamespace(slot_index=slot.index, battery_mode="charge" if slot.index < 2 else "demand", ev_action="on" if slot.index == 2 else "off", discharge_limit_kw=None) for slot in slots),
        battery_soc_trace=(2.4, 2.6, 2.6, 1.9),
    )
    _windows, checks = _replay_candidate(base, options, candidate, slots)
    assert all(check["passed"] for check in checks.values()), checks
    schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)
    reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["selected_target_levels_percent"] == [26], reference["provenance"]
    assert all(check["passed"] for check in reference["checks"].values())


def test_generated_reference_retains_only_bounded_complete_trial_payloads(base):
    """Memoisation must not retain every full native preview while refining a safe reference."""
    import weakref
    import car_charging_plan
    from car_charging_household import _generate_low_rates_native_reference

    options, slots, candidate, checks = _generated_reference_inputs(base)
    options["grid_charge_support_w"] = 6000
    schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)
    original = car_charging_plan._replay
    live_payloads = weakref.WeakSet()
    peaks = []

    class TrialPayload:
        """Observe ownership of trial check dictionaries without altering their physical values."""

    def observed_replay(*args, **kwargs):
        """Attach a lifetime marker to a real native replay's complete check payload."""
        check = original(*args, **kwargs)
        marker = TrialPayload()
        live_payloads.add(marker)
        check["_trial_payload_lifetime_marker"] = marker
        peaks.append(len(live_payloads))
        return check

    with patch("car_charging_plan._replay", side_effect=observed_replay):
        reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["evaluated_proposals"] > 20
    assert max(peaks) <= 12, "complete preview/check payloads accumulated beyond the four retained safe references"


def test_generated_reference_bounds_more_than_three_low_rate_windows(base):
    """Longer low-rate lists are reduced to three evenly spaced windows before paired replay."""
    import car_charging_household

    now = base.minutes_now
    low_rates = [{"start": now + index * 5, "end": now + (index + 1) * 5, "average": 8.0 - index} for index in range(6)]
    options, slots, candidate, candidate_checks = _generated_reference_inputs(base, minutes=30, low_rates=low_rates)
    generator = getattr(car_charging_household, "_generate_low_rates_native_reference", None)
    assert callable(generator), "unsafe ordinary references need a bounded low_rates reference generator"
    fixed_schedule = tuple((action.slot_index, action.ev_action) for action in candidate.actions)
    constrained_slots = [SimpleNamespace(**slot.__dict__, allowed_battery_modes=("demand",)) for slot in slots]

    reference = generator(base, options, fixed_schedule, candidate_checks, constrained_slots)

    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["selected_source_window_indexes"] == [0, 2, 5]
    assert len(reference["provenance"]["source_windows"]) == 6
    assert len(reference["provenance"]["selected_target_levels_percent"]) == 3
    assert reference["provenance"]["paired_evaluations"] <= 768
    assert all(action.battery_mode == "demand" for action in reference["result"].actions)


def test_unsafe_ordinary_native_reference_uses_generated_alternative_without_savings(base):
    """A real paired low_rates reference may replace an unsafe ordinary replay but claims no savings."""
    from car_charging_plan import _search_joint_cost_candidates

    options, slots, candidate, _checks = _generated_reference_inputs(base)
    options["import_limit_w"] = 10000
    now = base.minutes_now
    native_snapshot = {
        "plan_valid": True,
        "charge_windows": [{"start": now, "end": now + 15, "average": 8.0}],
        "charge_limits": [base.soc_max * 0.9],
    }
    original_snapshot = deepcopy(native_snapshot)
    from car_charging_household import _replay_native_joint_plan

    _, _, original_checks = _replay_native_joint_plan(base, options, native_snapshot, candidate, slots, _native_windows(base, candidate, slots)[0])
    assert original_checks["nominal"]["passed"] is False, original_checks
    assert "site_import_exceeded" in original_checks["nominal"]["reasons"], original_checks

    selected, attempts = _search_joint_cost_candidates(base, options, native_snapshot, (candidate, slots), [])

    assert selected is not None and selected["source"] == "native_reference_alternative"
    comparison = selected["economic_comparison"]
    assert attempts[0]["reference_passed"] is False
    assert "site_import_exceeded" in attempts[0]["reference_reasons"]["nominal"], attempts
    assert attempts[0]["generated_reference_passed"] is True
    assert comparison["ordinary_native_reference"]["passed"] is False
    assert comparison["reference_kind"] == "generated_fixed_ev_low_rates_native_window_reference"
    assert comparison["generated_reference_provenance"]["source_kind"] == "copied_low_rates_geometry_fixed_ev_schedule"
    assert comparison["battery_plan_improvement"] is False
    assert comparison["candidate_costs"] == comparison["reference_costs"]
    assert selected["commands"] == [{"start": now + 5 * index, "end": now + 5 * (index + 1), "target_soc": 0, "freeze": False, "power_w": None, "ev_on": index == 0} for index in range(3)]
    assert selected["native_reference_snapshot"] == original_snapshot
    assert native_snapshot == original_snapshot


def test_joint_cost_improvement_uses_raw_paired_vectors_and_switch_floor():
    """Numerical noise, one-scenario savings, and extra switching cannot qualify COST."""
    from car_charging_household import _joint_cost_improvement

    reference = {"nominal": 100.0, "pv10": 110.0}
    assert _joint_cost_improvement({"nominal": 98.5, "pv10": 109.5}, reference, 2, 0) is False
    assert _joint_cost_improvement({"nominal": 98.5, "pv10": 110.0}, reference, 0, 0) is True
    assert _joint_cost_improvement({"nominal": 99.5, "pv10": 109.5}, reference, 0, 0) is False
    assert _joint_cost_improvement({"nominal": 101.0, "pv10": 90.0}, reference, 0, 0) is False
    assert _joint_cost_improvement({"nominal": 96.9, "pv10": 110.0}, reference, 2, 0) is True


def test_incident_shaped_early_100_at_19_1_is_rejected_for_native_88_at_8_1(base):
    """Synthetic paired replay rejects early full charging against a cheaper 88% native band."""
    from car_charging_plan import _search_joint_cost_candidates

    _setup(base, minutes=10)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    base.rate_import.update({base.minutes_now: 19.1, base.minutes_now + 5: 8.1})
    options = {"beam": 512, "mode": "apply", "ev_charging_priority": "cost", "control_model": "deye_solarman"}
    slots = [Slot(0, 0, 5, 0, 0, 19.1, 0), Slot(1, 5, 5, 0, 0, 8.1, 0)]
    candidate = SimpleNamespace(
        status="feasible",
        total_cost=0,
        actions=(
            SimpleNamespace(slot_index=0, battery_mode="charge", ev_action="off", discharge_limit_kw=None),
            SimpleNamespace(slot_index=1, battery_mode="demand", ev_action="on", discharge_limit_kw=None),
        ),
    )
    ev_windows = _native_windows(base, candidate, slots)[0]
    candidate_windows = (
        ev_windows,
        [{"start": base.minutes_now, "end": base.minutes_now + 5, "average": 19.1}],
        [base.soc_max],
    )
    candidate_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 19.1, "battery_cycle_kwh": 0, "final_battery_kwh": 10, "final_ev_kwh": 1} for name in ("nominal", "pv10")}
    reference_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 8.1, "battery_cycle_kwh": 0, "final_battery_kwh": 10, "final_ev_kwh": 1, "validated_ev_target_kwh": 1} for name in ("nominal", "pv10")}
    native_snapshot = {
        "plan_valid": True,
        "charge_windows": [{"start": base.minutes_now + 5, "end": base.minutes_now + 10, "average": 8.1, "target": base.soc_max * 0.88}],
        "charge_limits": [base.soc_max * 0.88],
    }
    reference_actions = []

    def replay(_base, _options, result, _slots, windows, scenario):
        """Return complete generic-horizon evidence, keeping the candidate EV reservation fixed."""
        assert windows[0] == ev_windows
        if result.status == "ordinary_native_joint_reference":
            reference_actions.append([(action.battery_mode, action.ev_action) for action in result.actions])
            return deepcopy(reference_checks["nominal" if scenario == 0 else "pv10"])
        raise AssertionError("Unexpected replay source in synthetic reference test")

    with (
        patch("car_charging_plan._replay_candidate", return_value=(candidate_windows, candidate_checks)),
        patch("car_charging_plan._replay", side_effect=replay),
    ):
        selected, attempts = _search_joint_cost_candidates(base, options, native_snapshot, (candidate, slots), [])

    assert selected is not None and selected["source"] == "native_reference_alternative"
    assert native_snapshot["charge_limits"] == [base.soc_max * 0.88]
    assert candidate_windows[2] == [base.soc_max]  # early proposed full target, not incident replay evidence
    assert selected["commands"][0]["target_soc"] == 0
    assert selected["commands"][1]["target_soc"] == 88
    assert selected["economic_comparison"]["proposed_candidate_costs"] == {"nominal": 19.1, "pv10": 19.1}
    assert selected["economic_comparison"]["candidate_costs"] == {"nominal": 8.1, "pv10": 8.1}
    assert selected["economic_comparison"]["battery_plan_improvement"] is False
    assert selected["economic_comparison"]["same_ev_delivery"] is True
    assert reference_actions == [[("demand", "off"), ("charge", "on")]] * 2
    assert attempts[0]["economic_rejection"] == "no_material_battery_improvement"


def test_unsafe_configured_battery_candidate_can_select_safe_native_reference(base):
    """A failed proposed battery replay still evaluates the same EV timeline on the native battery plan."""
    from car_charging_plan import _search_joint_cost_candidates

    _setup(base, minutes=10)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    options = {"beam": 512, "mode": "apply", "ev_charging_priority": "cost", "control_model": "deye_solarman"}
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(2)]
    candidate = SimpleNamespace(
        status="feasible",
        total_cost=0,
        actions=tuple(SimpleNamespace(slot_index=index, battery_mode="charge", ev_action="on" if index == 0 else "off", discharge_limit_kw=None) for index in range(2)),
    )
    ev_windows = _native_windows(base, candidate, slots)[0]
    candidate_windows = (ev_windows, [], [])
    unsafe_checks = {name: {"passed": False, "reasons": ["site_import_exceeded"], "checked_minutes": 10, "final_ev_kwh": 3, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    safe_reference_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 12, "battery_cycle_kwh": 0, "final_battery_kwh": 10, "final_ev_kwh": 3, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    native_snapshot = {"plan_valid": True, "charge_windows": [], "charge_limits": []}
    reference_result = SimpleNamespace(
        status="ordinary_native_joint_reference",
        actions=tuple(SimpleNamespace(slot_index=index, battery_mode="demand", ev_action="on" if index == 0 else "off", discharge_limit_kw=None) for index in range(2)),
    )
    replayed_ev_windows = []

    def replay_reference(_base, _options, snapshot, _candidate, _slots, windows):
        """Record the reservation that receives its own independent native proof."""
        assert snapshot == native_snapshot
        replayed_ev_windows.append(deepcopy(windows))
        return reference_result, (deepcopy(windows), [], []), deepcopy(safe_reference_checks)

    with (
        patch("car_charging_plan._replay_candidate", return_value=(candidate_windows, unsafe_checks)),
        patch("car_charging_household._replay_native_joint_plan", side_effect=replay_reference),
    ):
        selected, attempts = _search_joint_cost_candidates(base, options, native_snapshot, (candidate, slots), [])

    assert selected is not None and selected["source"] == "native_reference_alternative"
    assert replayed_ev_windows == [ev_windows]
    assert all(not command["ev_on"] or command["start"] < base.minutes_now + 5 for command in selected["commands"])
    assert selected["economic_comparison"]["battery_plan_improvement"] is False
    assert selected["economic_comparison"]["same_ev_delivery"] is True
    assert selected["economic_comparison"]["proposed_candidate_same_ev_delivery"] is None
    assert selected["economic_comparison"]["candidate_costs"] == selected["economic_comparison"]["reference_costs"]
    assert attempts[0]["native_passed"] is False
    assert attempts[0]["economic_rejection"] == "candidate_native_replay_unsafe_or_incomplete"


def test_failed_continuous_battery_replay_is_retained_for_native_alternative_only(base):
    """COST apply may reuse a bounded solver EV block after battery replay fails, but selects only native battery commands."""
    from car_charging_household import _snapshot_native_plan
    from car_charging_plan import _continuous_grid_support_shadow, _search_joint_cost_candidates

    _setup(base, minutes=60)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    base.plan_valid = True
    base.charge_window_best = []
    base.charge_limit_best = []
    base.export_window_best = []
    base.export_limits_best = []
    options = {
        "arrival": 0,
        "beam": 512,
        "control_model": "deye_solarman",
        "deadline": 60,
        "ev_charging_priority": "cost",
        "ev_soc": 0,
        "grid_charge_support_w": 6000,
        "house_only": False,
        "initial_off_minutes": 10,
        "initially_on": False,
        "mode": "apply",
        "off_minutes": 10,
        "self_consumption_first": False,
    }
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(12)]
    unsafe_checks = {name: {"passed": False, "reasons": ["site_import_exceeded"], "checked_minutes": 60, "final_ev_kwh": 3.1, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    safe_reference_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 60, "horizon_energy_cost": 12, "battery_cycle_kwh": 0, "final_battery_kwh": 10, "final_ev_kwh": 3.1, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    unsafe_reference_checks = {
        name: {"passed": False, "reasons": ["site_import_exceeded"], "checked_minutes": 60, "horizon_energy_cost": 12, "battery_cycle_kwh": 0, "final_battery_kwh": 10, "final_ev_kwh": 3.1, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")
    }

    def build(_base, trial):
        """Return solver-feasible actions for the fixed block and a separate flexible attempt."""
        block = trial.get("ev_continuous_block")
        actions = tuple(
            SimpleNamespace(
                slot_index=slot.index,
                battery_mode="charge" if block else "demand",
                ev_action="on" if block and block[0] <= slot.start_min < block[1] else "off",
                discharge_limit_kw=None,
            )
            for slot in slots
        )
        return SimpleNamespace(status="feasible", actions=actions, total_cost=1), slots

    def replay_candidate(_base, _trial, result, observed_slots):
        """Give the proposed battery plan a complete but unsafe paired trace."""
        return (_native_windows(base, result, observed_slots)[0], [], []), deepcopy(unsafe_checks)

    native_result = SimpleNamespace(
        status="ordinary_native_joint_reference",
        actions=tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="on" if slot.start_min < 30 else "off", discharge_limit_kw=None) for slot in slots),
    )
    native_snapshot = _snapshot_native_plan(base)
    reference_calls = []
    reference_checks_to_return = [unsafe_reference_checks, safe_reference_checks]

    def replay_reference(_base, _trial, snapshot, candidate, observed_slots, ev_windows):
        """Accept only the exact solver EV reservation on the current empty native plan."""
        assert snapshot == native_snapshot
        assert [(action.ev_action) for action in candidate.actions] == ["on"] * 6 + ["off"] * 6
        reference_calls.append(deepcopy(ev_windows))
        windows = (deepcopy(ev_windows), [], [])
        return native_result, windows, deepcopy(reference_checks_to_return.pop(0))

    with (
        patch("car_charging_plan._priority_block_starts", return_value=[(0, "coupled_cost")]),
        patch("car_charging_plan.build_candidate", side_effect=build),
        patch("car_charging_plan._replay_candidate", side_effect=replay_candidate),
        patch("car_charging_household._replay_native_joint_plan", side_effect=replay_reference),
    ):
        continuous, continuous_attempts = _continuous_grid_support_shadow(base, options)
        assert continuous is None
        failed_attempt = next(attempt for attempt in continuous_attempts if "start_offset" in attempt)
        assert failed_attempt["native_passed"] is False and "_candidate" in failed_attempt
        unsafe_reference, unsafe_attempts = _search_joint_cost_candidates(base, options, native_snapshot, None, continuous_attempts)
        assert unsafe_reference is None
        assert unsafe_attempts[0]["economic_rejection"] == "native_reference_unsafe_or_incomplete"
        selected, attempts = _search_joint_cost_candidates(base, options, native_snapshot, None, continuous_attempts)

    assert selected is not None and selected["source"] == "native_reference_alternative"
    assert reference_calls and reference_calls[0]
    assert all(command["target_soc"] == 0 and not command["freeze"] for command in selected["commands"])
    assert [command["ev_on"] for command in selected["commands"]] == [True] * 6 + [False] * 6
    assert attempts[0]["native_passed"] is False
    assert attempts[0]["economic_rejection"] == "candidate_native_replay_unsafe_or_incomplete"


def test_flat_cost_replan_preserves_only_accepted_active_charging():
    """A cheaper delayed alternative must not repeatedly interrupt a safe run on a flat tariff."""
    from car_charging_plan import _select_joint_cost_candidate

    slots = [Slot(index, index * 5, 5, 0.1, 0, rate, 0) for index, rate in enumerate((8.1, 8.1, 1))]
    options = dict(initially_on=True, deadline=10, grid_charge_support_w=6000, house_only=False)
    delayed = dict(source="configured_beam", commands=[{"ev_on": False}], sort_costs={"nominal": 10, "pv10": 12}, slots=slots)
    active = dict(delayed, commands=[{"ev_on": True}], sort_costs={"nominal": 11, "pv10": 13})
    for alternatives in ([active, delayed], [delayed, active]):
        assert _select_joint_cost_candidate(alternatives, options) is active
        assert _select_joint_cost_candidate(alternatives, dict(options, initially_on=False)) is delayed
        assert _select_joint_cost_candidate(alternatives, dict(options, deadline=15)) is delayed
        assert _select_joint_cost_candidate(alternatives, dict(options, house_only=True)) is delayed
    assert _select_joint_cost_candidate([delayed], options) is delayed


def test_active_cost_search_replays_delayed_and_current_windows(base):
    """Replan against two native schedules, rejecting a continuation when its site limit fails."""
    from car_charging_plan import _replay_candidate, _search_joint_cost_candidates

    snapshot = {"plan_valid": True, "charge_windows": [], "charge_limits": []}
    for minutes in (25, 20, 15):
        options, slots, current, _ = _generated_reference_inputs(base, minutes)
        options.update(initially_on=True, initial_off_minutes=0, grid_charge_support_w=6000, import_limit_w=6000)
        delayed = deepcopy(current)
        delayed.actions[0].ev_action = "off"
        delayed.actions[2].ev_action = "on"
        windows, checks = _replay_candidate(base, options, current, slots)
        attempt = {"_candidate": (current, slots, windows, checks, options, "continuous_block")}
        selected, attempts = _search_joint_cost_candidates(base, options, snapshot, (delayed, slots), [attempt])
        assert len(attempts) == 2 and all(item.get("reference_passed") for item in attempts), attempts
        assert selected["commands"][0]["ev_on"], attempts
        base.load_minutes_step[0] = base.load_minutes_step10[0] = 10 / 12
        windows, checks = _replay_candidate(base, options, current, slots)
        assert "site_import_exceeded" in checks["nominal"]["reasons"], checks
        selected, _ = _search_joint_cost_candidates(base, options, snapshot, (current, slots), [])
        assert selected is None


def test_joint_cost_search_keeps_configured_and_continuous_candidates_when_512_fails(base):
    """A failed unrestricted refinement cannot erase an earlier continuous winner or its reasons."""
    from car_charging_plan import _search_joint_cost_candidates

    _setup(base, minutes=10)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    options = {"beam": 128, "mode": "apply", "ev_charging_priority": "cost", "control_model": "deye_solarman"}
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(2)]

    def make_result(label, mode="demand"):
        """Build a distinguishable result without depending on solver rank."""
        actions = tuple(SimpleNamespace(slot_index=index, battery_mode=mode, ev_action="off", discharge_limit_kw=None) for index in range(2))
        return SimpleNamespace(status="feasible", actions=actions, total_cost=label, diagnostics=SimpleNamespace(ev_delivered_total_kwh=0, pv_curtailed_total_kwh=0), label=label)

    configured = make_result("configured")
    continuous = make_result("continuous", "charge")
    refined = make_result("refined")
    safe_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 98.0, "battery_cycle_kwh": 0, "final_battery_kwh": 0, "final_ev_kwh": 3} for name in ("nominal", "pv10")}
    baseline_checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 100.0, "battery_cycle_kwh": 0, "final_battery_kwh": 0, "final_ev_kwh": 3, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    refined_failure = {name: {"passed": False, "reasons": ["site_import_exceeded"], "checked_minutes": 10} for name in ("nominal", "pv10")}
    windows = ([], [], [])
    continuous_attempt = {
        "beam_width": 128,
        "native_passed": True,
        "_candidate": (continuous, slots, windows, safe_checks, {**options, "beam": 128}, "continuous_block"),
    }
    baseline_result = SimpleNamespace(status="ordinary_native_joint_reference", actions=tuple(SimpleNamespace(slot_index=i, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for i in range(2)))
    build_calls = []

    def build(_base, trial):
        """Return only the unrestricted 512 refinement requested by the search."""
        build_calls.append(trial["beam"])
        return refined, slots

    def replay(_base, _trial, result, _slots):
        """Keep configured evidence and make only the wider replay unsafe."""
        return windows, baseline_checks if result is configured else refined_failure

    with (
        patch("car_charging_plan.build_candidate", side_effect=build),
        patch("car_charging_plan._replay_candidate", side_effect=replay),
        patch("car_charging_household._replay_native_joint_plan", return_value=(baseline_result, ([], [], []), baseline_checks)),
    ):
        selected, attempts = _search_joint_cost_candidates(
            base,
            options,
            {"plan_valid": True, "charge_windows": [], "charge_limits": []},
            (configured, slots),
            [continuous_attempt],
        )

    assert build_calls == [512]
    assert selected["source"] == "continuous_block"
    assert [attempt["beam_width"] for attempt in attempts if "beam_width" in attempt] == [128, 128, 512]
    assert attempts[-1]["native_reasons"] == {"nominal": ["site_import_exceeded"], "pv10": ["site_import_exceeded"]}


def test_joint_cost_search_retains_equal_native_battery_plan_for_ev_delivery(base):
    """An equal-cost, paired-safe native battery schedule remains an executable EV alternative."""
    from car_charging_plan import _search_joint_cost_candidates

    _setup(base, minutes=10)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    base.battery_value_rate = lambda _minute: 0
    options = {"beam": 512, "mode": "apply", "ev_charging_priority": "cost", "control_model": "deye_solarman"}
    slots = [Slot(index, index * 5, 5, 0.1, 0, 10, 0) for index in range(2)]
    result = SimpleNamespace(
        status="feasible",
        actions=tuple(SimpleNamespace(slot_index=index, battery_mode="demand", ev_action="on" if index == 0 else "off", discharge_limit_kw=None) for index in range(2)),
        total_cost=-1000,
        diagnostics=SimpleNamespace(ev_delivered_total_kwh=1, pv_curtailed_total_kwh=0),
    )
    checks = {name: {"passed": True, "reasons": [], "checked_minutes": 10, "horizon_energy_cost": 100, "battery_cycle_kwh": 0, "final_battery_kwh": 5, "final_ev_kwh": 3, "validated_ev_target_kwh": 3} for name in ("nominal", "pv10")}
    windows = ([{"start": base.minutes_now, "end": base.minutes_now + 5, "kwh": 1}], [], [])
    native_result = SimpleNamespace(
        status="ordinary_native_joint_reference",
        actions=tuple(SimpleNamespace(slot_index=index, battery_mode="demand", ev_action="on" if index == 0 else "off", discharge_limit_kw=None) for index in range(2)),
        total_cost=None,
        diagnostics=SimpleNamespace(ev_delivered_total_kwh=1, pv_curtailed_total_kwh=0),
    )

    with (
        patch("car_charging_plan._replay_candidate", return_value=(windows, checks)),
        patch("car_charging_household._replay_native_joint_plan", return_value=(native_result, windows, checks)),
    ):
        selected, attempts = _search_joint_cost_candidates(
            base,
            options,
            {"plan_valid": True, "charge_windows": [], "charge_limits": []},
            (result, slots),
            [],
        )

    assert selected["source"] == "native_reference_alternative"
    assert selected["commands"] == [
        {"start": base.minutes_now, "end": base.minutes_now + 5, "target_soc": 0, "freeze": False, "power_w": None, "ev_on": True},
        {"start": base.minutes_now + 5, "end": base.minutes_now + 10, "target_soc": 0, "freeze": False, "power_w": None, "ev_on": False},
    ]
    assert selected["economic_comparison"]["battery_plan_improvement"] is False
    assert selected["economic_comparison"]["status"] == "native_reference_alternative"
    assert any(attempt.get("economic_rejection") == "no_material_battery_improvement" for attempt in attempts)


def _household_template_fixture(base, minutes=360, economic_fallback=True):
    """Build the actual verified template with no configured EV permission or SOC source."""
    from tests.test_car_planning_combined import _template_inputs

    inverter, writes, _, _ = _template_inputs(base, minutes=minutes, pv=0)
    settings = car_settings(base)
    for name in ("session", "soc_entity", "soc_observed_at_entity", "permission_entity", "connection_entity", "connection_observed_at_entity"):
        settings.pop(name, None)
    settings.update(
        mode="apply",
        control_model="deye_solarman",
        apply_verified=True,
        household_fallback=True,
        ev_executor_lease_verified=False,
        grid_charge_support={"enabled_entity": "switch.combined_test_grid_support", "limit_entity": "number.combined_test_grid_support"},
        import_limit_w=6000,
    )
    base.args["car_charging_household_economic_fallback"] = economic_fallback
    base.ha_interface.is_alive = lambda: True

    def live_state_api(endpoint, **_kwargs):
        """Mirror HA's GET /api/states/<entity_id> response for configured controls."""
        if not isinstance(endpoint, str) or not endpoint.startswith("/api/states/"):
            return None
        entity = endpoint.removeprefix("/api/states/")
        payload = base.ha_interface.get_state(entity_id=entity, raw=True)
        if not isinstance(payload, dict):
            return None
        last_changed = payload.get("last_changed")
        last_updated = payload.get("last_updated")
        return {
            "entity_id": entity,
            "state": payload.get("state"),
            "last_changed": last_changed.isoformat() if hasattr(last_changed, "isoformat") else last_changed,
            "last_updated": last_updated.isoformat() if hasattr(last_updated, "isoformat") else last_updated,
            "attributes": payload.get("attributes", {}),
        }

    base.ha_interface.api_call = live_state_api
    _set_entity(base, "switch.combined_test_grid_support", "on")
    _set_entity(base, "number.combined_test_grid_support", "6000")
    _set_entity(base, "binary_sensor.combined_test_relay", "off", last_changed=base.now_utc - timedelta(minutes=10))
    base.soc_kw = 4.0
    base.metric_battery_value_scaling = 0
    base.plan_valid = True
    target = min(base.soc_max, base.soc_kw + 3)
    start = base.minutes_now + (120 if minutes >= 360 else 0)
    base.charge_window_best = [{"start": start, "end": start + min(60, minutes), "average": 8.1, "target": target}]
    base.charge_limit_best = [target]
    base.export_window_best = []
    base.export_limits_best = []
    return inverter, writes


def test_household_authorized_metered_route_does_not_require_ev_reads(base):
    """The existing metered control-authorisation route is not a commissioning attestation."""
    from car_charging_household import evaluate_household_fallback, household_options

    _household_template_fixture(base)
    settings = car_settings(base)
    settings.update(
        apply_verified=False,
        execution_authorised=True,
    )
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    reads = []
    original = base.ha_interface.api_call

    def record_read(endpoint, **kwargs):
        """Record exact live HA state reads so this proves EV evidence is not consulted."""
        reads.append(endpoint.removeprefix("/api/states/"))
        return original(endpoint, **kwargs)

    with patch.object(base.ha_interface, "api_call", side_effect=record_read), patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, settings)
        report = evaluate_household_fallback(base, settings, "connection_not_confirmed")

    assert options["domestic_only"] is True
    assert options["settings"]["apply_verified"] is False
    assert report["status"] == "candidate", report
    assert "execution_authorised_or_apply_commissioning" in report["activation_requirements"]
    assert "apply_commissioning" not in report["activation_requirements"]
    assert set(reads) == {
        "switch.combined_test_grid_support",
        "number.combined_test_grid_support",
    }
    assert "sensor.combined_test_ev_soc" not in reads
    assert "switch.combined_test_permission" not in reads


def test_household_fallback_refuses_to_stage_without_a_valid_native_plan(base):
    """An invalid ordinary plan cannot be replaced by a fabricated Demand baseline."""
    from car_charging_household import evaluate_household_fallback

    _household_template_fixture(base, minutes=60)
    base.plan_valid = False
    base.charge_window_best = []
    base.charge_limit_best = []
    searched = []

    def record_search(*_args):
        """Record whether fallback improperly searches without a native reference."""
        searched.append(True)
        return None

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_household._solve_and_replay", side_effect=record_search):
        report = evaluate_household_fallback(base, car_settings(base), "connection_not_confirmed")

    assert report["execution_reason"] == "native_baseline_unavailable", report
    assert report.get("native_comparison", {}).get("status") == "baseline_unavailable"
    assert searched == []
    assert base.car_charging_pending is None


def test_household_native_baseline_replays_the_pre_fallback_plan_snapshot(base):
    """The reported native reference is the saved ordinary plan, not candidate or all-Demand windows."""
    import car_charging_plan
    from car_charging_household import evaluate_household_fallback

    _household_template_fixture(base, minutes=360)
    original_windows = deepcopy(base.charge_window_best)
    original_limits = deepcopy(base.charge_limit_best)
    replayed_native = []
    original_replay = car_charging_plan._replay

    def record_replay(observed_base, options, result, slots, windows, scenario, **kwargs):
        """Capture the actual native schedule passed into both independent replays."""
        if getattr(result, "status", None) == "ordinary_native_household_plan":
            replayed_native.append((deepcopy(windows[1]), deepcopy(windows[2])))
        return original_replay(observed_base, options, result, slots, windows, scenario, **kwargs)

    def search_mutates_native_state(*_args):
        """Model a fallback candidate builder replacing shared plan fields after the snapshot."""
        base.charge_window_best = [{"start": base.minutes_now, "end": base.minutes_now + 5, "target": base.soc_max}]
        base.charge_limit_best = [base.soc_max]
        return None

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_plan._replay", side_effect=record_replay),
        patch("car_charging_household._solve_and_replay", side_effect=search_mutates_native_state),
    ):
        report = evaluate_household_fallback(base, car_settings(base), "connection_not_confirmed")

    comparison = report.get("native_comparison", {})
    assert comparison.get("baseline_kind") == "ordinary_native_household_plan"
    assert comparison.get("baseline_charge_windows") == original_windows
    assert comparison.get("baseline_charge_limits") == original_limits
    assert replayed_native == [(original_windows, original_limits), (original_windows, original_limits)]
    assert report["demand_comparison"].get("baseline_kind") == "direct_all_demand_counterfactual"
    assert report["demand_comparison"].get("baseline_executable") is False


def test_household_baseline_uses_native_schedule_after_current_cycle_recompute(base):
    """Fallback economics bind to calculate_plan's new schedule, not the previous incumbent or test pollution."""
    from unit_test import create_predbat

    base = create_predbat()
    _household_template_fixture(base, minutes=1440)
    base.args["threads"] = 0
    now = base.minutes_now
    previous_windows = [{"start": now + 35, "end": now + 55, "average": 8.1, "target": base.soc_max}]
    current_window = {"start": now + 5, "end": now + 25, "average": 5.0, "target": base.soc_max}
    base.plan_valid = True
    base.plan_made_by_version = "previous-cycle-plan"
    base.update_pending = False
    base.current_charge_limit = 100.0
    base.charge_window_best = deepcopy(previous_windows)
    base.charge_limit_best = [base.soc_max]
    base.export_window_best = []
    base.export_limits_best = []
    base.calculate_best_charge = False
    base.calculate_best_export = False
    base.charge_window = [deepcopy(current_window)]
    base.charge_limit = [base.soc_max]
    base.export_window = []
    base.export_limits = []
    native_snapshots = []
    from car_charging_household import _snapshot_native_plan

    def capture_native_snapshot(observed_base):
        """Capture the exact snapshot helper used at calculate_plan's fallback boundary."""
        snapshot = _snapshot_native_plan(observed_base)
        native_snapshots.append(deepcopy(snapshot))
        return snapshot

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_household._snapshot_native_plan", side_effect=capture_native_snapshot),
        patch("car_charging_household._solve_and_replay", return_value=None),
    ):
        base.calculate_plan(recompute=True, publish=True)

    current_windows = deepcopy(base.charge_window_best)
    current_limits = deepcopy(base.charge_limit_best)
    assert current_windows != previous_windows, (previous_windows, current_windows)
    expected_snapshot = {
        "plan_valid": True,
        "plan_provenance": {
            "plan_made_by_version": base.plan_made_by_version,
            "plan_last_updated": base.plan_last_updated,
            "plan_last_updated_minutes": base.plan_last_updated_minutes,
        },
        "charge_windows": current_windows,
        "charge_limits": current_limits,
    }
    assert native_snapshots == [expected_snapshot], (
        native_snapshots,
        base.car_charging_report,
        {name: getattr(base, name) for name in ("plan_valid", "charge_window_best", "charge_limit_best", "export_window_best", "export_limits_best", "forecast_minutes")},
    )
    comparison = base.car_charging_report["native_comparison"]
    assert comparison["baseline_charge_windows"] == current_windows
    assert comparison["baseline_charge_limits"] == current_limits
    assert comparison["baseline_initial_battery_soc_kwh"] == base.soc_kw


def test_household_economic_gate_rejects_nominal_regression_hidden_by_pv10_savings(base):
    """A PV10 improvement cannot authorize a candidate that is costlier than native nominal."""
    from car_charging_household import evaluate_household_fallback

    _household_template_fixture(base, minutes=60)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    options = {"mode": "apply", "grid_charge_support_w": 6000, "import_limit_w": 6000}
    action = SimpleNamespace(slot_index=0, battery_mode="charge", ev_action="off", discharge_limit_kw=None)
    result = SimpleNamespace(actions=(action,), status="candidate", total_cost=None)
    slots = [SimpleNamespace(index=0, start_min=0, duration_min=5)]
    windows = ([], [{"start": base.minutes_now, "end": base.minutes_now + 5}], [base.soc_max])
    candidate_checks = {
        "nominal": {"passed": True, "checked_minutes": 60, "horizon_energy_cost": 150, "battery_cycle_kwh": 0, "final_battery_kwh": 0},
        "pv10": {"passed": True, "checked_minutes": 60, "horizon_energy_cost": 100, "battery_cycle_kwh": 0, "final_battery_kwh": 0},
    }
    baseline_checks = {
        "nominal": {"passed": True, "checked_minutes": 60, "horizon_energy_cost": 100, "battery_cycle_kwh": 0, "final_battery_kwh": 0},
        "pv10": {"passed": True, "checked_minutes": 60, "horizon_energy_cost": 200, "battery_cycle_kwh": 0, "final_battery_kwh": 0},
    }
    demand_checks = {name: {**check, "horizon_energy_cost": 300} for name, check in candidate_checks.items()}
    baseline_result = SimpleNamespace(status="ordinary_native_household_plan", actions=())
    demand_result = SimpleNamespace(status="direct_demand_counterfactual", total_cost=None, actions=())
    fake_candidate = (result, slots, windows, candidate_checks, options)

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_household._replay_native_plan", return_value=(baseline_result, ([], base.charge_window_best, base.charge_limit_best), baseline_checks), create=True),
        patch("car_charging_household._solve_and_replay", return_value=fake_candidate),
        patch("car_charging_household._replay_demand_counterfactual", return_value=(demand_result, ([], [], []), demand_checks)),
    ):
        report = evaluate_household_fallback(base, car_settings(base), "connection_not_confirmed")

    assert report["status"] == "household_fallback", report
    assert report["execution_reason"] == "no_componentwise_savings_over_native", report
    assert base.car_charging_pending is None


def test_household_fallback_requires_live_ha_transport_for_cached_controls(base):
    """An OFF/on cache snapshot cannot grant a domestic command without the existing HA transport."""
    from car_charging_household import HouseholdFallbackBlocked, household_options

    _household_template_fixture(base)
    base.ha_interface.is_alive = lambda: False
    try:
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            household_options(base, car_settings(base))
    except HouseholdFallbackBlocked as exc:
        assert exc.reason == "household_control_transport_unavailable"
    else:
        raise AssertionError("Disconnected HA transport accepted cached relay/support values")


def test_household_fallback_rechecks_controls_from_live_ha_state_api(base):
    """Only grid support controls are read; domestic options never claim relay OFF."""
    from car_charging_household import household_options

    _household_template_fixture(base)
    live_states = {
        "/api/states/binary_sensor.combined_test_relay": {
            "entity_id": "binary_sensor.combined_test_relay",
            "state": "on",
            "last_changed": base.now_utc.isoformat(),
            "last_updated": base.now_utc.isoformat(),
            "attributes": {},
        },
        "/api/states/switch.combined_test_grid_support": {
            "entity_id": "switch.combined_test_grid_support",
            "state": "on",
            "last_changed": base.now_utc.isoformat(),
            "last_updated": base.now_utc.isoformat(),
            "attributes": {},
        },
        "/api/states/number.combined_test_grid_support": {
            "entity_id": "number.combined_test_grid_support",
            "state": "6000",
            "last_changed": base.now_utc.isoformat(),
            "last_updated": base.now_utc.isoformat(),
            "attributes": {},
        },
    }
    reads = []
    base.ha_interface.api_call = lambda endpoint, **_kwargs: reads.append(endpoint) or live_states.get(endpoint)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, car_settings(base))
    assert set(reads) == {endpoint for endpoint in live_states if "grid_support" in endpoint}
    assert options["entity_observations"] == {}


def test_household_fallback_blocks_when_live_control_request_raises(base):
    """Missing live grid support blocks domestic charging."""
    from car_charging_household import HouseholdFallbackBlocked, household_options

    _household_template_fixture(base)

    def fail_live_read(_endpoint, **_kwargs):
        """Represent a transport exception from the HA current-state request."""
        raise OSError("test transport failure")

    base.ha_interface.api_call = fail_live_read
    try:
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            household_options(base, car_settings(base))
    except HouseholdFallbackBlocked as exc:
        assert exc.reason == "grid_charge_support_unavailable"
        assert not exc.waiting
    else:
        raise AssertionError("A failed current-state request was treated as valid cached evidence")


def test_joint_search_miss_attempts_opted_in_household_fallback(base):
    """A missing joint candidate triggers domestic fallback without replacing its diagnostics."""
    from tests.test_car_planning_combined import _template_inputs

    _template_inputs(base, minutes=60, pv=0)
    settings = car_settings(base)
    settings.update(
        mode="apply",
        control_model="deye_solarman",
        apply_verified=True,
        household_fallback=True,
        household_economic_fallback=True,
        grid_charge_support={"enabled_entity": "switch.combined_test_grid_support", "limit_entity": "number.combined_test_grid_support"},
        import_limit_w=6000,
    )
    _set_entity(base, "switch.combined_test_grid_support", "on")
    _set_entity(base, "number.combined_test_grid_support", "6000")
    _set_entity(base, "binary_sensor.combined_test_relay", "off", last_changed=base.now_utc - timedelta(minutes=10))
    fallback_report = {"status": "candidate", "domestic_only": True, "native_checks": {}}
    no_candidate = SimpleNamespace(actions=(), status="bounded_no_plan", total_cost=None)
    base.car_charging_pending = {"report": {"status": "candidate"}, "commands": [{"ev_on": True}]}

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_policy.household_reason", return_value=None),
        patch("car_charging_plan.build_candidate", return_value=(no_candidate, [])),
        patch("car_charging_household.evaluate_household_fallback", return_value=fallback_report) as fallback,
    ):
        report = evaluate_car_charging(base, publish=False)

    assert fallback.call_count == 1
    assert fallback.call_args.args[2] == "joint_candidate_economic_rejected"
    assert report is fallback_report
    assert report["joint_candidate_rejection"]["status"] == "economic_rejected"
    assert report["joint_candidate_rejection"]["search_beam_attempts"]
    assert report["joint_candidate_rejection"]["joint_economic_search_attempts"]
    assert all(attempt["native_reasons"] == {"nominal": ["solver_no_plan"], "pv10": ["solver_no_plan"]} for attempt in report["joint_candidate_rejection"]["joint_economic_search_attempts"])
    assert base.car_charging_pending is None


def test_household_native_cost_refinement_runs_both_beams_and_includes_cycle_and_terminal_value(base):
    """Refinement ranks paired native costs, including each replay's cycle and terminal terms."""
    from car_charging_household import _solve_and_replay, household_options

    _household_template_fixture(base, minutes=60)
    base.metric_battery_cycle = 2
    base.metric_battery_value_scaling = 1
    base.battery_value_rate = lambda _minute: 5
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, car_settings(base))
    options["beam"] = 128
    options["native_reference_costs"] = {"nominal": 100, "pv10": 100}
    calls = []

    def fake_build(_base, trial):
        """Return a feasible, one-slot Demand shape with deliberately misleading solver ranks."""
        calls.append(trial["beam"])
        action = SimpleNamespace(slot_index=0, battery_mode="demand", ev_action="off", discharge_limit_kw=None)
        result = SimpleNamespace(actions=(action,), total_cost=1 if trial["beam"] == 128 else 1000, beam=trial["beam"])
        return result, [SimpleNamespace(index=0)]

    def fake_replay(_base, _trial, result, _slots):
        """Make the wider search cheaper only after native cycle and terminal adjustments."""
        horizon_cost, cycle_kwh, final_soc = (90, 10, 10) if result.beam == 128 else (95, 0, 8)
        checks = {
            name: {
                "passed": True,
                "checked_minutes": 60,
                "horizon_energy_cost": horizon_cost,
                "battery_cycle_kwh": cycle_kwh,
                "final_battery_kwh": final_soc,
            }
            for name in ("nominal", "pv10")
        }
        return ([], [], []), checks

    with patch("car_charging_plan.build_candidate", side_effect=fake_build), patch("car_charging_plan._replay_candidate", side_effect=fake_replay):
        selected = _solve_and_replay(base, options)

    assert calls == [128, 512], calls
    assert selected is not None
    assert selected[0].beam == 512, "the wider plan should win on replay cost, not the solver objective"
    assert selected[4]["beam"] == 512


def test_household_native_cost_refinement_discards_scenario_regression_before_ranking(base):
    """A lower worst-case scalar cannot hide nominal regression against the native reference."""
    from car_charging_household import _solve_and_replay, household_options

    _household_template_fixture(base, minutes=60)
    base.metric_battery_cycle = 0
    base.metric_battery_value_scaling = 0
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, car_settings(base))
    options["beam"] = 128
    options["native_reference_costs"] = {"nominal": 100, "pv10": 200}

    def fake_build(_base, trial):
        """Return two paired-safe schedules: the scalar winner regresses nominal cost."""
        action = SimpleNamespace(slot_index=0, battery_mode="charge", ev_action="off", discharge_limit_kw=None)
        return SimpleNamespace(actions=(action,), beam=trial["beam"]), [SimpleNamespace(index=0)]

    def fake_replay(_base, _trial, result, _slots):
        """Expose literal costs where beam 512 improves PV10 but regresses nominal."""
        costs = (99, 199) if result.beam == 128 else (101, 150)
        checks = {
            name: {
                "passed": True,
                "checked_minutes": 60,
                "horizon_energy_cost": cost,
                "battery_cycle_kwh": 0,
                "final_battery_kwh": 0,
            }
            for name, cost in zip(("nominal", "pv10"), costs)
        }
        return ([], [{"start": base.minutes_now, "end": base.minutes_now + 5}], [base.soc_max]), checks

    with patch("car_charging_plan.build_candidate", side_effect=fake_build), patch("car_charging_plan._replay_candidate", side_effect=fake_replay):
        selected = _solve_and_replay(base, options)

    assert selected is not None
    assert selected[0].beam == 128, "the nominal-regressing scalar winner must be excluded before ranking"


def test_household_direct_demand_counterfactual_can_fail_cap_without_blocking_candidate(base):
    """The non-executable direct-Demand replay is diagnostic, not a solver-feasibility gate."""
    import car_charging_plan

    _household_template_fixture(base)
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    original_build = car_charging_plan.build_candidate
    original_replay = car_charging_plan._replay
    demand_searches = []

    def build_without_feasible_demand(observed_base, options):
        """Retain ordinary candidates while making the Demand solver baseline infeasible."""
        result, slots = original_build(observed_base, options)
        if options.get("domestic_demand_baseline"):
            demand_searches.append(options["beam"])
            return SimpleNamespace(actions=(), status="bounded_no_plan", total_cost=None), slots
        return result, slots

    def replay_with_counterfactual_cap_failure(observed_base, options, result, slots, windows, scenario, **kwargs):
        """Keep real replay accounting, but model a Demand-only site-cap violation."""
        check = original_replay(observed_base, options, result, slots, windows, scenario, **kwargs)
        if result.actions and all(action.battery_mode == "demand" for action in result.actions):
            check["passed"] = False
            check["reasons"] = ["site_import_exceeded"]
            check["peak_import_w"] = options["import_limit_w"] + 100
        return check

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_plan.build_candidate", side_effect=build_without_feasible_demand),
        patch("car_charging_plan._replay", side_effect=replay_with_counterfactual_cap_failure),
    ):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "candidate", report
    assert report["native_checks"]["nominal"]["passed"] and report["native_checks"]["pv10"]["passed"]
    assert demand_searches == [], "the direct Demand counterfactual must not require a feasible solver result"
    assert report["demand_comparison"]["baseline_executable"] is False
    assert report["demand_comparison"]["baseline_checks"]["nominal"]["reasons"] == ["site_import_exceeded"]


def test_household_direct_demand_replay_runs_when_solver_finds_no_candidate(base):
    """A bounded search miss still records the full non-executable all-Demand replay, including cap failure."""
    import car_charging_plan
    from car_charging_household import evaluate_household_fallback

    _household_template_fixture(base, minutes=60)
    reset_rates(base, 10, 0)
    original_build = car_charging_plan.build_candidate
    original_replay = car_charging_plan._replay
    replayed_modes = []

    def build_without_plan(observed_base, options):
        """Return complete forecast slots with a truthful bounded search miss."""
        _, slots = original_build(observed_base, options)
        return SimpleNamespace(actions=(), status="bounded_no_plan", total_cost=None), slots

    def record_demand_replay(observed_base, options, result, slots, windows, scenario, **kwargs):
        """Keep native replay behavior but expose that both direct-Demand scenarios ran."""
        if result.status == "direct_demand_counterfactual":
            replayed_modes.append((scenario, {action.battery_mode for action in result.actions}))
        check = original_replay(observed_base, options, result, slots, windows, scenario, **kwargs)
        if result.status == "direct_demand_counterfactual":
            check["passed"] = False
            check["reasons"] = ["site_import_exceeded"]
        return check

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_plan.build_candidate", side_effect=build_without_plan),
        patch("car_charging_plan._replay", side_effect=record_demand_replay),
    ):
        report = evaluate_household_fallback(base, car_settings(base), "joint_candidate_no_plan_found")

    assert report["execution_reason"] == "household_plan_not_found", report
    assert replayed_modes == [(0, {"demand"}), (1, {"demand"})]
    comparison = report["demand_comparison"]
    assert comparison["baseline_kind"] == "direct_all_demand_counterfactual"
    assert comparison["baseline_executable"] is False
    assert comparison["baseline_checks"]["nominal"]["checked_minutes"] == 60
    assert comparison["baseline_checks"]["pv10"]["checked_minutes"] == 60
    assert comparison["baseline_checks"]["nominal"]["reasons"] == ["site_import_exceeded"]
    assert comparison["baseline_checks"]["pv10"]["reasons"] == ["site_import_exceeded"]


def test_household_failed_economic_gate_resumes_paired_safe_native_plan(base):
    """Zero-price paired replay has no positive savings, so native execution remains in control."""
    from inverter_service_control import dispatch_template

    _household_template_fixture(base)
    reset_rates(base, 0, 0)
    base.soc_kw = 20
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "household_fallback"
    assert report["native_comparison"]["baseline_passed"] is True, report
    assert base.car_charging_pending is None

    inverter = base.inverters[0]
    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as shared_dispatch,
        patch.object(inverter, "adjust_charge_window", wraps=inverter.adjust_charge_window) as native_window,
        patch.object(base, "set_window_minutes", 240),
    ):
        base.execute_plan()

    assert shared_dispatch.call_count == 0
    assert native_window.called
    assert base.car_charging_execution is None
    assert base.car_charging_report["household_native_handoff"] == "paired_safe"


def test_household_rejected_candidate_reports_conflict_when_native_replay_fails(base):
    """A cap-failing native schedule is neither silently executed nor replaced with fresh Demand."""
    from car_charging_household import _replay_native_plan, _snapshot_native_plan, household_options
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    _household_template_fixture(base)
    reset_rates(base, 0, 0)
    base.soc_kw = 20
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "household_fallback" and base.car_charging_pending is None, report
    comparison = report["native_comparison"]

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, car_settings(base))
    assert options["import_limit_w"] == 6000
    snapshot = _snapshot_native_plan(base)
    assert snapshot is not None

    def replay_with_exact_site_peaks(replay_base, replay_options, result, slots, windows, scenario, *, import_trace=None):
        """Supply complete paired traces with a passing nominal edge and real PV10 excess."""
        trace = {offset: (5000.0, 5000.0) for offset in range(0, replay_base.forecast_minutes, 5)}
        if scenario == 0:
            trace[5] = (6000.0, 6000.000000000002)
            reasons = []
            peak = 6000.000000000002
        else:
            trace[5] = (6000.0, 6040.8)
            trace[15] = (6500.0, 6565.2)
            reasons = ["site_import_exceeded"]
            peak = 6565.2
        if import_trace is not None:
            import_trace.update(trace)
        return {
            "passed": scenario == 0,
            "reasons": reasons,
            "checked_minutes": replay_base.forecast_minutes,
            "peak_import_w": peak,
            "final_battery_kwh": replay_base.soc_kw,
            "battery_cycle_kwh": 0.0,
            "minimum_battery_kwh": replay_base.reserve,
            "horizon_energy_cost": 0.0,
        }

    with patch("car_charging_plan._replay", side_effect=replay_with_exact_site_peaks):
        _, _, native_checks = _replay_native_plan(base, options, snapshot)

    exceedance = {
        "limit_w": options["import_limit_w"],
        "first_exceeded_minute": base.minutes_now + 5,
        "first_exceeded_peak_w": 6040.8,
        "minutes_over": 10,
        "peak_minute": base.minutes_now + 15,
        "peak_w": 6565.2,
    }
    assert native_checks["nominal"]["passed"] is True
    assert "site_import_exceedance" not in native_checks["nominal"]
    assert native_checks["pv10"]["passed"] is False
    assert native_checks["pv10"]["site_import_exceedance"] == exceedance

    comparison["baseline_passed"] = False
    comparison["baseline_checks"] = native_checks

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as shared_dispatch:
        outcome = execute_car_charging_plan(base)

    assert outcome[0] == "Household conflict", outcome
    assert shared_dispatch.call_count == 0
    assert base.car_charging_report["status"] == "safety_economics_conflict"
    assert base.car_charging_report["household_native_handoff"] == "blocked"
    assert base.car_charging_report["native_comparison"]["baseline_checks"]["nominal"]["passed"] is True
    assert base.car_charging_report["native_comparison"]["baseline_checks"]["pv10"]["site_import_exceedance"] == exceedance


def test_household_handoff_failure_retains_original_planner_reason(base):
    """The final handoff error must not overwrite why EV planning was rejected."""
    from car_charging_execute import _withdraw_for_household

    _household_template_fixture(base)
    base.car_charging_report = {"domestic_only": True, "execution_reason": "power_readiness_native_replay_failed", "joint_candidate_rejection": {"execution_blockers": ["immediate_start_not_validated"]}}
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        result = _withdraw_for_household(base, "connection_not_confirmed")
    assert result[0] == "Household conflict"
    report = base.car_charging_report
    assert report["execution_reason"] == "native_baseline_unavailable"
    assert report["ev_withdrawal_reason"] == "connection_not_confirmed"
    assert report["prior_plan_reason"] == "power_readiness_native_replay_failed"
    assert report["joint_candidate_rejection"] == {"execution_blockers": ["immediate_start_not_validated"]}

    # A rejected service is not evidence that the ordinary plan is unsafe.
    from car_charging_household import _plan_report, _replay_native_plan

    _household_template_fixture(base, economic_fallback=False)
    reset_rates(base, 0, 0)
    base.soc_kw = 20
    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("power_readiness.readiness_enabled", return_value=True),
        patch("power_readiness.stage_household_readiness", return_value=_plan_report(base, "power_readiness_native_replay_failed")),
        patch("car_charging_household._replay_native_plan", wraps=_replay_native_plan) as replay,
    ):
        report = evaluate_car_charging(base, publish=False)
        assert report["native_comparison"]["baseline_passed"] and replay.call_count == 1
        assert _withdraw_for_household(base, "connection_not_confirmed") is None
        assert replay.call_count == 2 and base.car_charging_report["household_native_handoff"] == "paired_safe"


def test_household_prior_temporary_authority_is_cancelled_before_native_handoff(base):
    """Only a genuine earlier receipt gets checked target-zero cancellation before native execution."""
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    _household_template_fixture(base)
    reset_rates(base, 0, 0)
    base.soc_kw = 20
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
    assert report["native_comparison"]["baseline_passed"] is True, report
    assert report["status"] == "household_fallback" and base.car_charging_pending is None, report
    base.car_charging_execution = {"domestic_only": True}

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as shared_dispatch:
        outcome = execute_car_charging_plan(base)

    assert outcome is None
    assert [call.args[1] for call in shared_dispatch.call_args_list] == [0]
    assert base.car_charging_execution is None
    assert base.car_charging_report["household_native_handoff"] == "paired_safe_after_cancellation"


def test_household_fallback_validates_48h_and_displays_only_24h(base):
    """The accepted domestic route keeps its full paired replay while the view stops at 24 hours."""
    from datetime import datetime

    from car_charging_view import build_car_charging_plan_view

    _household_template_fixture(base, minutes=2880)
    base.forecast_plan_hours = 24
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "candidate", report
    assert set(report["native_checks"]) == {"nominal", "pv10"}
    assert all(check["passed"] and check["checked_minutes"] == 2880 for check in report["native_checks"].values())
    assert all(sum(row["minutes"] for row in rows) == 2880 for rows in report["preview"].values())
    view = build_car_charging_plan_view({}, report, now=base.now_utc)
    assert view["plan_simulation"] is True and view["rows"]
    visible_minutes = sum((datetime.fromisoformat(row["plan_interval_end"]) - datetime.fromisoformat(row["time"])).total_seconds() / 60 for row in view["rows"])
    cutoff = datetime.fromisoformat(report["preview"]["nominal"][0]["start"]) + timedelta(hours=24)
    assert visible_minutes == 1440
    assert datetime.fromisoformat(view["rows"][-1]["plan_interval_end"]) == cutoff
    assert any(datetime.fromisoformat(row["start"]) >= cutoff for row in report["preview"]["nominal"])


def test_household_demand_comparison_uses_an_all_demand_baseline(base):
    """The candidate comparison uses an independently replayed all-Demand diagnostic."""
    from car_charging_household import _replay_demand_counterfactual, _solve_and_replay, household_options

    _household_template_fixture(base)
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        options = household_options(base, car_settings(base))
    candidate = _solve_and_replay(base, options)

    assert candidate is not None
    candidate_result, slots, _, candidate_checks, _ = candidate
    demand_result, _, demand_checks = _replay_demand_counterfactual(base, options, candidate_result, slots)
    assert any(action.battery_mode == "charge" for action in candidate_result.actions)
    assert all(action.battery_mode == "demand" for action in demand_result.actions)
    assert demand_result.status == "direct_demand_counterfactual" and demand_result.total_cost is None
    assert all(check["passed"] and check["checked_minutes"] == 360 for check in (*candidate_checks.values(), *demand_checks.values()))
    assert all(action.ev_action == "off" for action in (*candidate_result.actions, *demand_result.actions))
    assert all("battery_cycle_kwh" in check for check in (*candidate_checks.values(), *demand_checks.values()))


def test_household_fallback_plans_cheaper_than_demand_without_ev_evidence(base):
    """The opt-in household schedule beats native operation, replays both cases, and reads no EV consent or SOC."""
    import car_charging_plan
    from car_charging_policy import household_reason

    _, writes = _household_template_fixture(base)
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    original = car_charging_plan._read_entity_state
    read_entities = []

    def guarded_read(observed_base, entity):
        """Keep real HA cache reads but reject an EV permission or SOC lookup."""
        read_entities.append(entity)
        assert entity not in ("sensor.combined_test_ev_soc", "switch.combined_test_permission")
        return original(observed_base, entity)

    with patch.object(car_charging_plan, "_read_entity_state", side_effect=guarded_read), patch.object(car_charging_plan, "_observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "candidate", report
    assert report["domestic_only"] is True and report["ev_soc_not_required"] is True
    assert "ev_initial_state" not in report and not report.get("proposed_ev_windows")
    assert all(check["passed"] and check["checked_minutes"] == 360 for check in report["native_checks"].values())
    assert {"nominal", "pv10"} == set(report["native_checks"])
    assert report["native_comparison"]["status"] == "componentwise_cheaper_than_native"
    assert report["native_comparison"]["componentwise_non_regression"] is True
    assert report["native_comparison"]["positive_improvement"] is True
    assert report["native_comparison"]["baseline_kind"] == "ordinary_native_household_plan"
    assert all(check["final_battery_kwh"] >= base.reserve - 0.002 for check in report["native_comparison"]["baseline_checks"].values())
    assert len(base.car_charging_pending["commands"]) == 72
    assert all(command["ev_on"] is False for command in base.car_charging_pending["commands"])
    assert any(command["target_soc"] > 0 for command in base.car_charging_pending["commands"])
    assert "sensor.combined_test_ev_soc" not in read_entities
    assert "switch.combined_test_permission" not in read_entities
    assert not writes

    pending = deepcopy(base.car_charging_pending)
    from inverter_service_control import dispatch_template

    _set_entity(base, "select.combined_test_program_1_charging", "Grid", attributes={"options": ["Disabled", "Grid", "Generator", "Both"]})
    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("car_charging_policy.household_reason", wraps=household_reason) as fallback_reason,
        patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as shared_dispatch,
    ):
        fallback_reason.reset_mock()
        base.publish_car_plan()
        assert fallback_reason.call_count == 0, "Domestic candidate publication must not inspect EV availability or consent"
        assert base.car_charging_pending is not None
        empty_slot = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
        assert empty_slot["state"] == "off" and empty_slot["attributes"]["planned"] == []

        outcome = base.execute_plan()
        assert fallback_reason.call_count == 0, "Domestic dispatch must not inspect EV availability or consent"
        assert outcome[0] == ("Charging" if pending["commands"][0]["target_soc"] else "Demand"), (outcome, base.car_charging_report)
        assert shared_dispatch.call_count == 1
        assert writes
        assert base.car_charging_execution["domestic_only"] is True
        assert base.car_charging_report["hardware_confirmed"] is False
        base.publish_car_plan()
        assert fallback_reason.call_count == 0, "Domestic receipt publication must not inspect EV availability or consent"
    signal = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
    assert signal["state"] == "off" and signal["attributes"]["planned"] == []
    assert base.car_charging_report["status"] == "applied"

    base.car_charging_execution = {"domestic_only": False, "observations_match": True}
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_policy.household_reason", wraps=household_reason) as fallback_reason:
        fallback_reason.reset_mock()
        base.publish_car_plan()
        assert fallback_reason.call_count == 0, "Domestic handback must revoke stale EV authority without checking consent"
    assert base.car_charging_execution is None and base.car_charging_pending is None
    assert base.car_charging_report["status"] == "household_fallback"


def test_household_execution_rechecks_relay_and_support_before_dispatch(base):
    """Support loss blocks dispatch independently of relay changes."""
    from car_charging_policy import household_reason
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    for entity, state, expected_status in (
        ("switch.combined_test_grid_support", "off", "safety_economics_conflict"),
        ("binary_sensor.combined_test_relay", "on", "applied"),
    ):
        _, writes = _household_template_fixture(base)
        reset_rates(base, 10, 0)
        base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate", report
        _set_entity(base, entity, state)

        with (
            patch("car_charging_plan._observation_clock", return_value=base.now_utc),
            patch("car_charging_policy.household_reason", wraps=household_reason) as fallback_reason,
            patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as shared_dispatch,
        ):
            fallback_reason.reset_mock()
            outcome = execute_car_charging_plan(base)
            if entity == "switch.combined_test_grid_support":
                assert shared_dispatch.call_count == 0
            else:
                assert shared_dispatch.call_count == 1
            assert fallback_reason.call_count == 0
            base.publish_car_plan()
            assert fallback_reason.call_count == 0

        if entity == "switch.combined_test_grid_support":
            assert not writes
            assert base.car_charging_pending is None
            assert outcome[0] == "Household conflict", outcome
            assert base.car_charging_report["status"] == "safety_economics_conflict"
            assert base.car_charging_report["household_demand_handback"] is False
        else:
            assert base.car_charging_execution["domestic_only"], outcome
            assert not any(service.startswith("switch") for service, _ in writes)
            assert outcome[0] == ("Charging" if base.isCharging else "Demand"), outcome
        assert (base.car_charging_execution is None) == (entity == "switch.combined_test_grid_support")
        assert base.car_charging_report["status"] == expected_status
        signal = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
        assert signal["state"] == "off" and signal["attributes"]["planned"] == []


def test_household_execution_rechecks_relay_and_support_after_dispatch(base):
    """Evidence changing while shared writes settle revokes the receipt and returns safe handback."""
    from car_charging_policy import household_reason
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    for changed_entity, changed_state, expected_status in (
        ("switch.combined_test_grid_support", "off", "safety_economics_conflict"),
        ("binary_sensor.combined_test_relay", "unavailable", "applied"),
    ):
        _, writes = _household_template_fixture(base)
        reset_rates(base, 10, 0)
        base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate", report
        candidate_target = base.car_charging_pending["commands"][0]["target_soc"]
        _set_entity(base, "select.combined_test_program_1_charging", "Grid", attributes={"options": ["Disabled", "Grid", "Generator", "Both"]})

        def dispatch_then_drift(inverter, target_soc, **kwargs):
            """Perform the real template dispatch, then model a concurrent HA observation change."""
            observed = dispatch_template(inverter, target_soc, **kwargs)
            _set_entity(base, changed_entity, changed_state)
            return observed

        with (
            patch("car_charging_plan._observation_clock", return_value=base.now_utc),
            patch("car_charging_policy.household_reason", wraps=household_reason) as fallback_reason,
            patch("inverter_service_control.dispatch_template", side_effect=dispatch_then_drift) as shared_dispatch,
        ):
            fallback_reason.reset_mock()
            outcome = execute_car_charging_plan(base)
            if changed_entity == "switch.combined_test_grid_support":
                assert [call.args[1] for call in shared_dispatch.call_args_list] == [candidate_target, 0]
            else:
                assert shared_dispatch.call_count == 1
            assert fallback_reason.call_count == 0
            base.publish_car_plan()
            assert fallback_reason.call_count == 0

        assert writes
        assert (base.car_charging_execution is None) == (changed_entity == "switch.combined_test_grid_support")
        assert base.car_charging_report["status"] == expected_status
        if changed_entity == "switch.combined_test_grid_support":
            assert base.car_charging_pending is None
            assert outcome[0] == "Household conflict", outcome
            assert base.car_charging_report["household_demand_handback"] is True
            assert base.car_charging_report["status"] == "safety_economics_conflict"
        else:
            assert outcome[0] == ("Charging" if candidate_target else "Demand") and base.car_charging_execution["domestic_only"], outcome
        signal = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
        assert signal["state"] == "off" and signal["attributes"]["planned"] == []


def test_household_cancellation_failure_reports_unobserved_hardware_stop(base):
    """A failed zero-target handback blocks and cannot resume native charging."""
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    _household_template_fixture(base)
    reset_rates(base, 10, 0)
    base.rate_import.update({base.minutes_now + minute: 40 for minute in range(120, 360)})
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate", report
    _set_entity(base, "select.combined_test_program_1_charging", "Grid", attributes={"options": ["Disabled", "Grid", "Generator", "Both"]})
    targets = []

    def fail_zero_target(inverter, target, **kwargs):
        """Allow the initial intent, then fail the explicit zero-target cancellation."""
        targets.append(target)
        if len(targets) > 1 and target == 0:
            return False
        observed = dispatch_template(inverter, target, **kwargs)
        _set_entity(base, "switch.combined_test_grid_support", "off")
        return observed

    with (
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        patch("inverter_service_control.dispatch_template", side_effect=fail_zero_target),
    ):
        outcome = execute_car_charging_plan(base)

    assert len(targets) == 2 and targets[-1] == 0, f"expected one intent and one failed cancellation, got {targets}"
    assert outcome[0] == "EV blocked", outcome
    assert base.car_charging_report["execution_reason"] == "hardware_stop_not_observed"
    assert base.car_charging_execution is None and base.car_charging_pending is None
    assert base.isCharging is False and base.isExporting is False


def test_domestic_economic_fallback_remains_default_false(base):
    """The existing native household handback does not become an arbitrage plan by default."""
    _household_template_fixture(base, economic_fallback=False)

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "household_fallback", report
    assert "demand_comparison" not in report
    assert base.car_charging_pending is None


def test_household_fallback_keeps_demand_when_arbitrage_does_not_save(base):
    """Zero-price paired outcomes cannot manufacture a positive improvement over native."""
    _household_template_fixture(base)
    reset_rates(base, 0, 0)
    base.soc_kw = 20
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "household_fallback", report
    assert report["native_comparison"]["status"] == "not_componentwise_cheaper"
    assert report["native_comparison"]["componentwise_rejected_candidates"]
    assert base.car_charging_pending is None


def test_household_fallback_waits_for_relay_off_and_enabled_grid_support(base):
    """Support loss blocks new charge; relay status cannot veto a domestic decision."""
    from car_charging_execute import execute_car_charging_plan
    from inverter_service_control import dispatch_template

    for support_state, limit_state in (("off", "6000"), ("unknown", "6000"), ("on", "unknown")):
        _, writes = _household_template_fixture(base, minutes=60)
        _set_entity(base, "switch.combined_test_grid_support", support_state)
        _set_entity(base, "number.combined_test_grid_support", limit_state)
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "household_fallback", (support_state, limit_state, report)
        assert base.car_charging_pending is None
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("inverter_service_control.dispatch_template", wraps=dispatch_template) as handback:
            outcome = execute_car_charging_plan(base)
        assert outcome[0] == "Household conflict", (support_state, limit_state, outcome)
        assert handback.call_count == 0
        assert base.car_charging_report["status"] == "safety_economics_conflict"

    for relay_state in ("on", "unknown", "unavailable"):
        _, writes = _household_template_fixture(base, minutes=60)
        _set_entity(base, "binary_sensor.combined_test_relay", relay_state)
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate" and report["domestic_only"], (relay_state, report)
        assert report["proposed_ev_windows"] == []
        _set_entity(base, "select.combined_test_program_1_charging", "Grid", attributes={"options": ["Disabled", "Grid", "Generator", "Both"]})
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            outcome = execute_car_charging_plan(base)
        assert outcome[0] == "Demand", (relay_state, outcome)
        assert writes and base.ha_interface.get_state("select.combined_test_program_1_charging") == "Disabled"
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"


def run_car_planning_grid_support_tests(base):
    """Run deterministic dispatch and authority-boundary regressions."""
    for test in (test_grid_support_recorded_charge_request, test_grid_support_headroom_and_exhaustion, test_grid_support_continuous_ev_before_solar):
        test()
    test_grid_support_options_fail_closed(base)
    test_grid_support_continuous_candidate_is_paired(base)
    test_joint_native_reference_reuses_identical_ev_pattern_and_native_battery_windows(base)
    test_native_plan_snapshot_clips_only_to_replay_horizon_and_preserves_provenance(base)
    test_native_plan_snapshot_accepts_empty_plan_and_rejects_unsafe_shapes(base)
    test_generated_low_rates_reference_replays_fixed_ev_and_normalises_reserve(base)
    test_generated_low_rates_reference_fails_closed_for_manual_overrides_and_ev_mismatch(base)
    test_generated_reference_bounds_more_than_three_low_rate_windows(base)
    test_generated_reference_retains_safe_result_when_refinement_budget_ends(base)
    test_generated_reference_refines_native_targets_between_coarse_levels(base)
    test_generated_reference_retains_only_bounded_complete_trial_payloads(base)
    test_generated_reference_targets_are_executable_with_and_without_shared_support(base)
    test_unsafe_ordinary_native_reference_uses_generated_alternative_without_savings(base)
    test_joint_cost_improvement_uses_raw_paired_vectors_and_switch_floor()
    test_flat_cost_replan_preserves_only_accepted_active_charging()
    test_active_cost_search_replays_delayed_and_current_windows(base)
    test_joint_cost_search_keeps_configured_and_continuous_candidates_when_512_fails(base)
    test_joint_cost_search_retains_equal_native_battery_plan_for_ev_delivery(base)
    test_cost_priority_shortlist_retains_baseline_and_samples_ties()
    test_cost_priority_shortlist_keeps_cheaper_starts_and_other_priorities()
    test_active_ev_session_keeps_safe_current_step_across_replan(base)
    test_cost_priority_tie_search_samples_late_candidate()
    test_cost_priority_compares_safe_initial_demand_with_ordinary_candidate()
    test_apply_cost_refines_representative_starts_even_after_a_feasible_result()
    test_grid_support_replay_rejects_hidden_reserve_tail(base)
    test_grid_support_capped_plan_replays_without_pv_and_with_solar(base)
    test_incident_shaped_early_100_at_19_1_is_rejected_for_native_88_at_8_1(base)
    test_unsafe_configured_battery_candidate_can_select_safe_native_reference(base)
    test_failed_continuous_battery_replay_is_retained_for_native_alternative_only(base)
    test_initial_demand_is_a_scoped_search_constraint()
    test_self_consumption_preference_is_paired_and_explicit(base)
    test_household_demand_comparison_uses_an_all_demand_baseline(base)
    test_household_direct_demand_replay_runs_when_solver_finds_no_candidate(base)
    test_household_authorized_metered_route_does_not_require_ev_reads(base)
    test_household_fallback_refuses_to_stage_without_a_valid_native_plan(base)
    test_household_native_baseline_replays_the_pre_fallback_plan_snapshot(base)
    test_household_baseline_uses_native_schedule_after_current_cycle_recompute(base)
    test_household_economic_gate_rejects_nominal_regression_hidden_by_pv10_savings(base)
    test_household_fallback_requires_live_ha_transport_for_cached_controls(base)
    test_household_fallback_rechecks_controls_from_live_ha_state_api(base)
    test_household_fallback_blocks_when_live_control_request_raises(base)
    test_joint_search_miss_attempts_opted_in_household_fallback(base)
    test_household_native_cost_refinement_runs_both_beams_and_includes_cycle_and_terminal_value(base)
    test_household_native_cost_refinement_discards_scenario_regression_before_ranking(base)
    test_household_direct_demand_counterfactual_can_fail_cap_without_blocking_candidate(base)
    test_household_failed_economic_gate_resumes_paired_safe_native_plan(base)
    test_household_rejected_candidate_reports_conflict_when_native_replay_fails(base)
    test_household_handoff_failure_retains_original_planner_reason(base)
    test_household_prior_temporary_authority_is_cancelled_before_native_handoff(base)
    test_household_fallback_validates_48h_and_displays_only_24h(base)
    test_household_fallback_plans_cheaper_than_demand_without_ev_evidence(base)
    test_household_execution_rechecks_relay_and_support_before_dispatch(base)
    test_household_execution_rechecks_relay_and_support_after_dispatch(base)
    test_household_cancellation_failure_reports_unobserved_hardware_stop(base)
    test_domestic_economic_fallback_remains_default_false(base)
    test_household_fallback_keeps_demand_when_arbitrage_does_not_save(base)
    test_household_fallback_waits_for_relay_off_and_enabled_grid_support(base)
    return False
