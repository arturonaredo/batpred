"""Power-readiness policy regressions using real native shared-support prediction."""

from copy import deepcopy
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch


def _inputs(base, minutes=720):
    """Prepare a six-hour cheap band and a usable ten-percent safety reserve."""
    from tests.test_car_planning_grid_support import _generated_reference_inputs

    options, slots, candidate, checks = _generated_reference_inputs(base, minutes=minutes)
    base.args["battery_power_readiness"] = {"enabled": True, "cheap_price_ceiling": 12.0}
    base.soc_max = 32.154
    base.reserve = base.soc_max * 0.1
    base.soc_kw = base.reserve
    base.car_charging_limit[0] = 0
    options.update(grid_charge_support_w=6000, import_limit_w=6000, house_only=True, terminal_min=base.reserve)
    for minute in range(base.minutes_now - 360, base.minutes_now + minutes):
        base.rate_import[minute] = 8.1 if minute < base.minutes_now + 360 else 20.0
    from car_charging_plan import build_native_slots

    slots = build_native_slots(base, options)
    actions = tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for slot in slots)
    result = SimpleNamespace(status="feasible", total_cost=0, actions=actions, battery_soc_trace=tuple(base.reserve for _ in range(len(slots) + 1)))
    return options, slots, result


def _daily_margin_inputs(base, margin=2.0):
    """Build two tariff-published cheap bands around a six-hour expensive interval."""
    from car_charging_plan import build_native_slots

    options, _slots, _result = _inputs(base, minutes=1200)
    settings = base.args["battery_power_readiness"]
    settings.update(target_soc_percent=35, maximum_soc_percent=80, daily_energy_margin_kwh=margin)
    for minute in range(base.minutes_now - 360, base.minutes_now + 1200):
        offset = minute - base.minutes_now
        price = 8.1 if offset < 480 or 840 <= offset < 1200 else 20.0
        base.rate_import[minute] = price
        base.rate_import_base[minute] = price
    base.rate_import_replicated = {}
    base.rate_import_base_replicated = {}
    for offset in range(0, 1200, 5):
        if offset < 480:
            load, load10, pv, pv10 = 0.5, 0.5, 0.0, 0.0
        elif offset < 840:
            load, load10, pv, pv10 = 2.0, 2.5, 0.5, 0.25
        else:
            load, load10, pv, pv10 = 0.5, 0.5, 0.0, 0.0
        base.load_minutes_step[offset] = load * 5 / 60
        base.load_minutes_step10[offset] = load10 * 5 / 60
        base.pv_forecast_minute_step[offset] = pv * 5 / 60
        base.pv_forecast_minute10_step[offset] = pv10 * 5 / 60
    slots = build_native_slots(base, options)
    actions = tuple(SimpleNamespace(slot_index=slot.index, battery_mode="demand", ev_action="off", discharge_limit_kw=None) for slot in slots)
    result = SimpleNamespace(status="feasible", total_cost=0, actions=actions)
    return options, slots, result


def test_daily_energy_margin_uses_next_published_cheap_start_and_conservative_net_load(base):
    """Useful AC margins lift the target by tariff-derived net demand, PV10, and conversion losses."""
    from power_readiness import prepare_candidate
    from car_charging_plan import _replay_candidate

    targets = []
    expected_forecast_draw = 6 * (2.5 - 0.25 * 0.95) / (0.95 * 0.96)
    for margin in (2.0, 3.0, 4.0):
        options, slots, seed = _daily_margin_inputs(base, margin)
        prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
        period = prepared.power_readiness["periods"][0]
        targets.append(period["target_soc_percent"])
        assert period["daily_energy_margin_status"] == "published"
        assert period["next_cheap_start_minute"] == base.minutes_now + 840
        assert abs(period["forecast_energy_to_next_cheap_kwh"] - expected_forecast_draw) < 1e-6
        assert abs(period["daily_energy_margin_stored_kwh"] - margin / (0.95 * 0.96)) < 1e-6
        expected_required = max(base.reserve + expected_forecast_draw * 1.1, base.soc_max * 0.35) + margin / (0.95 * 0.96)
        assert abs(period["required_soc_kwh"] - expected_required) < 1e-6
        assert abs(period["daily_energy_margin_shortfall_kwh"]) < 1e-9
        assert abs(period["daily_energy_margin_applied_kwh"] + period["daily_energy_margin_shortfall_kwh"] - margin) < 1e-6
        assert all(action.battery_mode == "charge" for action in prepared.actions[:96])
        assert all(action.battery_mode == "demand" for action in prepared.actions[96:168])
        assert all(action.battery_mode == "charge" for action in prepared.actions[168:])
        assert abs(base.reserve - base.soc_max * 0.1) < 1e-9
        _windows, checks = _replay_candidate(base, options, prepared, slots)
        assert all(check["passed"] for check in checks.values()), checks
        assert all(check["readiness_target_shortfall_kwh"] >= 0 for check in checks.values()), checks
    assert targets == sorted(set(targets)), targets


def test_daily_energy_margin_preserves_peak_debt_before_later_solar_recharge(base):
    """Later PV10 recovery cannot erase a larger earlier battery draw before the next cheap band."""
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    for offset in range(480, 660, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 10.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    for offset in range(660, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 1.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 5.0 * 5 / 60
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    expected_peak = 3 * 10.0 / (0.95 * 0.96)
    expected_required = max(base.reserve + expected_peak * 1.1, base.soc_max * 0.35) + 2.0 / (0.95 * 0.96)
    assert period["daily_energy_margin_status"] == "published"
    assert abs(period["forecast_energy_to_next_cheap_kwh"] - expected_peak) < 1e-6
    assert abs(period["required_soc_kwh"] - expected_required) < 1e-6, period
    assert period["target_soc_percent"] > 35


def test_daily_energy_margin_never_invents_a_next_cheap_start_from_gaps_or_copied_rates(base):
    """Only a clean publication boundary permits a bounded forecast without a next cheap start."""
    from car_charging_plan import _replay_candidate
    from power_readiness import prepare_candidate

    for boundary in (780, 840):
        options, slots, seed = _daily_margin_inputs(base, 3.0)
        for minute in range(base.minutes_now + boundary, base.minutes_now + 1200):
            base.rate_import_base_replicated[minute] = "copy"
        prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
        period = prepared.power_readiness["periods"][0]
        assert period["daily_energy_margin_status"] == "published_prefix", period
        assert period["next_cheap_start_minute"] is None
        assert period["daily_energy_end_minute"] == base.minutes_now + boundary
        expected = (boundary - 480) / 60 * (2.5 - 0.25 * 0.95) / (0.95 * 0.96)
        assert abs(period["forecast_energy_to_next_cheap_kwh"] - expected) < 1e-6
        assert period["target_soc_percent"] > 35
        assert period["daily_energy_margin_applied_kwh"] == 3.0
        _, checks = _replay_candidate(base, options, prepared, slots)
        assert all(check["passed"] for check in checks.values()), checks
        for check in checks.values():
            if not check["readiness_target_achieved"]:
                assert check["readiness_target_shortfall_kwh"] > 0

    for fault in ("missing", "copied", "overridden_copy", "partial_cheap"):
        options, slots, seed = _daily_margin_inputs(base, 3.0)
        minute = base.minutes_now + (850 if fault == "copied" else 600)
        if fault == "partial_cheap":
            base.rate_import_base_replicated = {base.minutes_now + offset: "copy" for offset in range(900, 1200)}
        elif fault == "missing":
            base.rate_import_base.pop(minute)
        elif fault == "copied":
            base.rate_import_replicated[minute] = "copy"
        else:
            base.rate_import_replicated[minute] = "user"
        prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
        period = prepared.power_readiness["periods"][0]
        assert period["daily_energy_margin_status"] == "published_coverage_gap", (fault, period)
        assert period["next_cheap_start_minute"] is None
        assert period["daily_energy_margin_applied_kwh"] == 0
        assert abs(period["daily_energy_margin_shortfall_kwh"] - 3.0) < 1e-9
        assert period["target_soc_percent"] == 35


def test_daily_energy_margin_accepts_packed_rates_and_checks_both_provenance_maps(base):
    """Packed published tariffs work while either source of replicated minutes still fails closed."""
    from types import MappingProxyType

    from power_readiness import prepare_candidate
    from utils import PackedRates

    for replicated_map in (None, "base", "import"):
        options, slots, seed = _daily_margin_inputs(base, 3.0)
        base.rate_import_base = PackedRates.pack(base.rate_import_base)
        base.rate_import_base_replicated = MappingProxyType({base.minutes_now + 850: "copy"} if replicated_map == "base" else {})
        base.rate_import_replicated = MappingProxyType({base.minutes_now + 850: "user"} if replicated_map == "import" else {})
        prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
        period = prepared.power_readiness["periods"][0]
        if replicated_map is None:
            assert period["daily_energy_margin_status"] == "published", period
            assert period["daily_energy_margin_applied_kwh"] == 3.0, period
            assert period["target_soc_percent"] > 35, period
        else:
            assert period["daily_energy_margin_status"] == "published_coverage_gap", (replicated_map, period)
            assert period["daily_energy_margin_applied_kwh"] == 0, (replicated_map, period)


def test_daily_margin_native_replay_reports_shared_power_target_shortfall(base):
    """An infeasible daily-energy request reports its deficit without rejecting a paired-safe plan."""
    from power_readiness import stage_household_readiness

    options, slots, _seed = _daily_margin_inputs(base, 2.0)
    base.soc_kw = base.soc_max * 0.55
    for offset in range(0, 480, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 7.0 * 5 / 60
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 5.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    report = stage_household_readiness(base, options, slots, "test_unreachable_daily_margin")
    assert report["status"] == "candidate", report
    attempt = report["power_readiness_target_attempts"][0]
    assert attempt["paired_safe"] is True, attempt
    assert attempt["target_achieved"] is False, attempt
    assert attempt["target_shortfall_kwh"] > 0.1, attempt
    assert all(check["passed"] for check in report["native_checks"].values()), report
    assert all("readiness_target_unmet" not in check["reasons"] for check in report["native_checks"].values()), report
    assert base.car_charging_pending["commands"], report
    assert all(not command["ev_on"] for command in base.car_charging_pending["commands"])


def test_daily_margin_replay_reports_shortfall_against_a_raised_service_target(base):
    """A safe-target search reports its raised SOC target as unmet when replay cannot reach it."""
    from car_charging_plan import _replay_candidate
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    options["grid_charge_support_w"] = 3500
    base.soc_kw = 6.0
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []), service_target_percent=95)
    _windows, checks = _replay_candidate(base, options, prepared, slots)
    assert all(check["passed"] for check in checks.values()), checks
    assert all(check["readiness_target_achieved"] is False for check in checks.values()), checks
    assert all(check["readiness_target_shortfall_kwh"] > 0 for check in checks.values()), checks


def test_daily_margin_capacity_cap_is_not_mistaken_for_achieved_energy(base):
    """A target beyond physical capacity is capped at full SOC and remains an honest shortfall."""
    from car_charging_plan import _replay_candidate
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 4.0)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 35
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 4.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    assert period["target_capped"] is True
    assert period["target_soc_percent"] == 100
    assert period["daily_energy_margin_shortfall_kwh"] > 0
    assert period["target_shortfall_kwh"] > 0
    assert period["daily_energy_margin_applied_kwh"] == 0
    _windows, checks = _replay_candidate(base, options, prepared, slots)
    assert all(check["passed"] for check in checks.values()), checks
    assert all(check["readiness_target_achieved"] is False for check in checks.values()), checks
    assert all(check["readiness_target_shortfall_kwh"] > 0.1 for check in checks.values()), checks


def test_daily_energy_demand_counts_load_below_shared_import_limit(base):
    """Daily energy coverage includes modest household consumption, not only import-cap excess."""
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 2.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    expected_daily_draw = 6 * 2.0 / (0.95 * 0.96)
    expected_daily_requirement = base.reserve + expected_daily_draw * 1.1
    expected_required = max(base.soc_max * 0.35, expected_daily_requirement) + 2.0 / (0.95 * 0.96)
    assert 2.0 < options["grid_charge_support_w"] / 1000
    assert period["daily_energy_margin_status"] == "published"
    assert abs(period["forecast_energy_to_next_cheap_kwh"] - expected_daily_draw) < 1e-6
    assert abs(period["daily_energy_requirement_kwh"] - expected_daily_requirement) < 1e-6
    assert abs(period["required_soc_kwh"] - expected_required) < 1e-6


def test_daily_margin_target_can_exceed_peak_readiness_cap(base):
    """The peak percentage cap does not cap a verified daily-energy target below battery capacity."""
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 70
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 2.5 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    expected_daily_draw = 6 * 2.5 / (0.95 * 0.96)
    expected_required = max(base.soc_max * 0.35, base.reserve + expected_daily_draw * 1.1) + 2.0 / (0.95 * 0.96)
    assert period["peak_target_soc_percent"] == 35
    assert period["target_soc_percent"] > 70, period
    assert period["target_soc_percent"] < 100, period
    assert period["target_capped"] is False
    assert abs(period["required_soc_kwh"] - expected_required) < 1e-6


def test_daily_demand_is_independent_of_cheap_peak_support_debt(base):
    """The next-window load debt starts at zero and is maxed with peak readiness, never added to it."""
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    for offset in range(0, 480, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 7.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 1.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    peak_debt = 8.0 / (0.95 * 0.96)
    daily_debt = 6.0 / (0.95 * 0.96)
    peak_requirement = base.reserve + peak_debt * 1.1
    daily_requirement = base.reserve + daily_debt * 1.1
    expected_required = max(base.soc_max * 0.35, peak_requirement, daily_requirement) + 2.0 / (0.95 * 0.96)
    assert abs(period["forecast_peak_energy_kwh"] - peak_debt) < 1e-6
    assert abs(period["forecast_energy_to_next_cheap_kwh"] - daily_debt) < 1e-6
    assert abs(period["daily_energy_requirement_kwh"] - daily_requirement) < 1e-6
    assert abs(period["required_soc_kwh"] - expected_required) < 1e-6, period


def test_infeasible_daily_target_reports_shortfall_without_rejecting_safe_candidate(base):
    """A safe EV plan remains eligible when daily load demand exceeds physical capacity."""
    from car_charging_plan import _replay_candidate
    from power_readiness import prepare_candidate
    from car_charging_plan import _native_windows

    options, slots, seed = _daily_margin_inputs(base, 4.0)
    options["house_only"] = False
    base.soc_kw = base.soc_max * 0.7
    seed.actions[0].ev_action = "on"
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 4.0 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    prepared = prepare_candidate(base, options, seed, slots, _native_windows(base, seed, slots))
    period = prepared.power_readiness["periods"][0]
    assert period["target_soc_percent"] == 100, period
    assert period["target_capped"] is True
    assert period["target_shortfall_kwh"] > 0.1
    assert period["daily_energy_margin_shortfall_kwh"] > 0.1
    assert prepared.actions[0].ev_action == "on"
    _windows, checks = _replay_candidate(base, options, prepared, slots)
    assert all(check["passed"] for check in checks.values()), checks
    assert all(not check["readiness_target_achieved"] for check in checks.values()), checks
    assert all(check["readiness_target_shortfall_kwh"] > 0.1 for check in checks.values()), checks
    assert all(check["final_ev_kwh"] >= base.car_charging_limit[0] - 0.002 for check in checks.values()), checks


def test_daily_margin_preserves_a_higher_native_charge_target(base):
    """A daily service overlay can raise native targets but never lowers an existing higher charge target."""
    from car_charging_plan import _native_windows
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    for offset in range(480, 840, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 1.5 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    native_windows = _native_windows(base, seed, slots)
    native_windows = (native_windows[0], [{"start": base.minutes_now, "end": base.minutes_now + 480, "average": 8.1}], [base.soc_max * 0.9])
    prepared = prepare_candidate(base, options, seed, slots, native_windows)
    assert prepared.power_readiness["target_soc_percent"] < 90
    assert prepared.native_policy_windows[2][0] >= base.soc_max * 0.9
    first_charge = prepared.native_policy_windows[2][0]
    assert first_charge >= base.soc_max * prepared.power_readiness["target_soc_percent"] / 100


def test_next_published_cheap_start_requires_a_complete_minimum_window(base):
    """The next interval is not labelled qualifying unless its full minimum duration is observed."""
    from power_readiness import prepare_candidate

    options, slots, seed = _daily_margin_inputs(base, 2.0)
    for minute in range(base.minutes_now + 840, base.minutes_now + 1200):
        price = 8.1 if minute < base.minutes_now + 1195 else 20.0
        base.rate_import[minute] = price
        base.rate_import_base[minute] = price
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    period = prepared.power_readiness["periods"][0]
    assert period["daily_energy_margin_status"] == "next_cheap_not_in_horizon"
    assert period["next_cheap_start_minute"] is None
    assert period["daily_energy_margin_applied_kwh"] == 0
    for minute in range(base.minutes_now + 840, base.minutes_now + 1200):
        base.rate_import[minute] = base.rate_import_base[minute] = 20.0
    period = prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]
    assert period["daily_energy_margin_status"] == "published_horizon", period
    assert period["next_cheap_start_minute"] is None and period["daily_energy_end_minute"] == base.minutes_now + 1200
    assert period["daily_energy_requirement_kwh"] > base.reserve
    base.rate_import[base.minutes_now + 1199] = 8.1
    assert prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]["daily_energy_margin_status"] != "published_horizon"

    from power_readiness import readiness_input_fingerprint
    from car_charging_plan import _replay_candidate

    base.args["battery_power_readiness"]["cheap_price_ceiling"] = 10.0
    boundary = base.minutes_now + 1200
    for minute in range(boundary - 125, boundary + 235):
        base.rate_import[minute] = base.rate_import_base[minute] = 8.1
    period = prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]
    assert period["next_cheap_start_minute"] == period["daily_energy_end_minute"] == boundary - 125, period
    fingerprint = readiness_input_fingerprint(base)
    for replicated in (base.rate_import_base_replicated, base.rate_import_replicated):
        replicated[boundary + 234] = "copy"
        assert readiness_input_fingerprint(base) != fingerprint
        assert prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]["next_cheap_start_minute"] is None
        replicated.clear()
    for rates in (base.rate_import, base.rate_import_base):
        for price in (None, 10.0):
            rates[boundary + 234] = price
            assert readiness_input_fingerprint(base) != fingerprint
            assert prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]["next_cheap_start_minute"] is None
        rates[boundary + 234] = 8.1

    options, slots, seed = _daily_margin_inputs(base, 0.0)
    base.args["battery_power_readiness"]["full_cheap_charge"] = True
    from car_charging_plan import build_native_slots

    base.load_minutes_step[360] = base.load_minutes_step10[360] = 8.0 * 5 / 60
    slots = build_native_slots(base, options)
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    assert all(period["target_soc_percent"] == 100 for period in prepared.power_readiness["periods"])
    assert all(action.battery_mode == "demand" for action in prepared.actions[96:168])
    _, checks = _replay_candidate(base, options, prepared, slots)
    assert set(checks) == {"nominal", "pv10"}
    assert all(check["passed"] and check["peak_import_w"] <= 6000.01 for check in checks.values()), checks
    fingerprint = readiness_input_fingerprint(base)
    base.rate_import_replicated[base.minutes_now] = "copy"
    assert readiness_input_fingerprint(base) != fingerprint
    assert prepare_candidate(base, options, seed, slots, ([], [], [])).power_readiness["periods"][0]["target_soc_percent"] < 100


def test_cheap_band_excludes_the_ten_cent_boundary(base):
    """A strict ten-cent ceiling excludes equality, dearer tails and dear prior history."""
    from power_readiness import cheap_readiness_periods, readiness_settings

    local = SimpleNamespace(args={"battery_power_readiness": {"enabled": True, "cheap_price_ceiling": 10.0}}, minutes_now=360, rate_import={})
    assert readiness_settings(SimpleNamespace(args={"battery_power_readiness": {"enabled": True}}))["cheap_price_ceiling"] == 10.0
    slots = [SimpleNamespace(start_min=minute, duration_min=5) for minute in range(0, 480, 5)]
    for price in (-1.0, 0.0, 8.1, 9.999999, 10.0, 11.2):
        local.rate_import = {minute: price if 360 <= minute < 720 else 11.2 for minute in range(0, 840)}
        periods = cheap_readiness_periods(local, slots)
        assert periods == ([{"first": 0, "stop": 72, "start": 360, "end": 720}] if price < 10 else []), (price, periods)
    short_slots = slots[:24]
    local.rate_import = {minute: 8.1 if minute >= 360 else 10.0 for minute in range(0, 840)}
    assert cheap_readiness_periods(local, short_slots) == [], "Exactly ten cents cannot extend a short cheap band through prior history"


def test_readiness_does_not_enable_economic_continuation_for_late_peak(base):
    """A failed cheap buffer must not silently authorise a full household economic continuation."""
    from car_charging_plan import _replay_candidate
    from power_readiness import prepare_candidate, stage_household_readiness

    options, slots, seed = _inputs(base)
    for minute in range(0, base.forecast_minutes + 30, 5):
        base.load_minutes_step[minute] = (2.0 if minute < 360 else 4.0) / 12
        base.load_minutes_step10[minute] = (2.0 if minute < 360 else 4.0) / 12
        base.pv_forecast_minute_step[minute] = 0
        base.pv_forecast_minute10_step[minute] = 0
    base.load_minutes_step10[650] = 8.0 / 12
    from car_charging_plan import build_native_slots

    slots = build_native_slots(base, options)
    fixed = prepare_candidate(base, options, seed, slots, ([], [], []))
    _, fixed_checks = _replay_candidate(base, options, fixed, slots)
    assert not fixed_checks["pv10"]["passed"], fixed_checks
    assert "site_import_exceeded" in fixed_checks["pv10"]["reasons"]
    base.car_charging_pending = None
    with patch("car_charging_plan.build_candidate") as economic_solver:
        report = stage_household_readiness(base, options, slots, "test_future_peak")
    economic_solver.assert_not_called()
    assert report["status"] != "candidate", report
    assert report["execution_reason"] == "power_readiness_native_replay_failed", report
    assert base.car_charging_pending is None
    base.load_minutes_step10[0] = 100.0 / 12
    base.car_charging_pending = None
    slots = build_native_slots(base, options)
    rejected = stage_household_readiness(base, options, slots, "test_impossible_peak")
    assert rejected["status"] != "candidate", rejected
    assert base.car_charging_pending is None


def test_cheap_only_peak_cover_uses_authorised_cap_without_economic_solver(base):
    """Raise only the cheap-band target to cover a later peak, never schedule non-cheap charging."""
    from car_charging_plan import build_native_slots
    from power_readiness import stage_household_readiness

    options, _slots, _seed = _inputs(base)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 70
    for minute in range(0, base.forecast_minutes + 30, 5):
        base.load_minutes_step[minute] = (2.0 if minute < 360 else 2.2) / 12
        base.load_minutes_step10[minute] = base.load_minutes_step[minute]
        base.pv_forecast_minute_step[minute] = 0
        base.pv_forecast_minute10_step[minute] = 0
    base.load_minutes_step[650] = base.load_minutes_step10[650] = 8.0 / 12
    before = deepcopy(base.args)
    slots = build_native_slots(base, options)
    with patch("car_charging_plan.build_candidate") as economic_solver:
        report = stage_household_readiness(base, options, slots, "test_later_peak")
    economic_solver.assert_not_called()
    assert report["status"] == "candidate", report
    assert 35 < report["power_readiness"]["target_soc_percent"] <= 70
    assert all(check["passed"] for check in report["native_checks"].values()), report
    for command in base.car_charging_pending["commands"]:
        assert command["ev_on"] is False
        if command["start"] >= base.minutes_now + 360:
            assert command["target_soc"] == 0, command
        else:
            assert 35 <= command["target_soc"] <= 70, command
    assert base.args == before


def test_full_first_night_does_not_exhaust_second_night_retries(base):
    """A second evening peak needs more than the second buffer, not more than a full first battery."""
    from car_charging_plan import _replay_candidate, build_native_slots
    from power_readiness import prepare_candidate, stage_household_readiness

    options, _, seed = _inputs(base, minutes=2880)
    base.args["battery_power_readiness"].update(target_soc_percent=35, maximum_soc_percent=70, daily_energy_margin_kwh=3.0)
    base.battery_rate_max_charge = base.battery_rate_max_charge_dc = 8 / 60
    base.rate_import_replicated = {}
    base.rate_import_base_replicated = {}
    for offset in range(2880):
        cheap = offset % 1440 < 480
        minute = base.minutes_now + offset
        base.rate_import[minute] = base.rate_import_base[minute] = 8.1 if cheap else 19.1
        if offset % 5 == 0:
            load = 0.5 if cheap else (2.0 if offset < 1440 else 1.2)
            base.load_minutes_step[offset] = base.load_minutes_step10[offset] = load / 12
            base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    peak = 1440 + 19 * 60 + 15
    base.load_minutes_step10 = base.load_minutes_step.copy()
    base.load_minutes_step10[peak] = 8.0928 / 12
    slots = build_native_slots(base, options)
    first = prepare_candidate(base, options, seed, slots, ([], [], []))
    assert [period["target_soc_percent"] for period in first.power_readiness["periods"]] == [100, 35]
    _, checks = _replay_candidate(base, options, first, slots)
    assert checks["nominal"]["passed"] and checks["pv10"]["reasons"] == ["site_import_exceeded"], checks

    report = stage_household_readiness(base, options, slots, "test_two_nights")
    assert report["status"] == "candidate", report["power_readiness_target_attempts"]
    attempts = report["power_readiness_target_attempts"]
    assert attempts[0]["period_targets"] == [100, 35] and not attempts[0]["paired_safe"]
    target = attempts[-1]["period_targets"][1]
    assert 35 < target <= 70 and attempts[-1]["paired_safe"]
    for check in report["native_checks"].values():
        assert check["passed"] and check["checked_minutes"] == 2880 and check["peak_import_w"] <= 6000 + 1e-6
    for command in base.car_charging_pending["commands"]:
        offset = command["start"] - base.minutes_now
        assert not command["ev_on"]
        assert command["target_soc"] == (100 if offset < 480 else target if 1440 <= offset < 1920 else 0)

    # A published first day must not give an unverified second day a 100% ceiling.
    base.car_charging_pending = None
    for offset in range(1920, peak, 5):
        base.load_minutes_step10[offset] = 2.0 / 12
    isolated = stage_household_readiness(base, options, build_native_slots(base, options), "test_peak_cap")
    assert isolated["power_readiness_target_attempts"][-2]["period_targets"] == [100, 70]
    assert isolated["future_import_warning"]["pv10"]["first_excess"] == base.minutes_now + peak
    assert all(not cmd["ev_on"] and cmd["target_soc"] == (100 if cmd["start"] < base.minutes_now + 480 else 0) for cmd in base.car_charging_pending["commands"])

    # A higher native target is not a buffer override. It must come from the
    # same cycle and cover the entire cheap band, and still pass both replays.
    from power_readiness import readiness_input_fingerprint

    now = base.minutes_now
    base.plan_valid = True
    base.plan_last_updated_minutes = now
    base.plan_last_updated = base.now_utc - timedelta(minutes=5)
    base.plan_made_by_version = base.running_version
    base.calculate_plan_every = 10
    base.export_window_best = []
    base.export_limits_best = []
    base.charge_window_best = [{"start": now, "end": now + 480}, {"start": now + 1440, "end": now + 1920}]
    base.charge_limit_best = [31.15, base.soc_max]
    slots = build_native_slots(base, options)
    stale = stage_household_readiness(base, options, slots, "test_stale")
    assert stale["power_readiness_target_attempts"][-1]["strategy"] == "current_cheap_band_only"
    assert all(window["end"] <= now + 480 for window in stale["proposed_charge_windows"])
    base.plan_last_updated = base.now_utc
    base.charge_window_best[1]["start"] += 5
    partial = stage_household_readiness(base, options, slots, "test_partial")
    assert partial["power_readiness_target_attempts"][-1]["strategy"] == "current_cheap_band_only"
    assert all(window["end"] <= now + 480 for window in partial["proposed_charge_windows"])
    base.charge_window_best[1]["start"] -= 5
    rescued = stage_household_readiness(base, options, slots, "test_native_target")
    assert rescued["status"] == "candidate", rescued["power_readiness_target_attempts"]
    last = rescued["power_readiness_target_attempts"][-1]
    assert last["strategy"] == "preserve_native_cheap_targets" and last["period_targets"] == [100, 100]
    assert all(check["passed"] and check["checked_minutes"] == 2880 and check["peak_import_w"] <= 6000 + 1e-6 for check in rescued["native_checks"].values())
    pending = base.car_charging_pending
    for command in pending["commands"]:
        assert not command["ev_on"] and command["target_soc"] == (100 if (command["start"] - now) % 1440 < 480 else 0)
    assert pending["readiness_input_fingerprint"] == readiness_input_fingerprint(base)
    base.charge_limit_best[1] = 25.15
    assert pending["readiness_input_fingerprint"] != readiness_input_fingerprint(base)

    # The joint planner reuses its still-valid domestic plan between refreshes.
    # Revalidate it with the current forecasts, never beyond its refresh deadline.
    base.charge_limit_best[1] = base.soc_max
    base.plan_last_updated_minutes = now - 5
    base.plan_last_updated = base.now_utc - timedelta(minutes=5)
    base.car_charging_pending = None
    reused = stage_household_readiness(base, options, slots, "test_reuse")
    assert reused["status"] == "candidate", reused["power_readiness_target_attempts"]
    assert reused["power_readiness_target_attempts"][-1]["period_targets"] == [100, 100]
    base.plan_last_updated_minutes = now - 10
    base.plan_last_updated = base.now_utc - timedelta(minutes=10)
    base.car_charging_pending = None
    expired = stage_household_readiness(base, options, slots, "test_expired")
    assert expired["power_readiness_target_attempts"][-1]["strategy"] == "current_cheap_band_only"
    assert all(window["end"] <= now + 480 for window in expired["proposed_charge_windows"])

    base.plan_last_updated_minutes = now
    base.plan_last_updated = base.now_utc
    base.car_charging_pending = None
    base.load_minutes_step10[peak] = 18 / 12
    unsafe = stage_household_readiness(base, options, build_native_slots(base, options), "test_overload")
    assert not unsafe["power_readiness_target_attempts"][-1]["paired_safe"]
    assert unsafe["execution_reason"] == "power_readiness_native_replay_failed"
    assert base.car_charging_pending is None


def test_peak_rescue_uses_a_bounded_precharge_after_cheap_only_replay_fails(base):
    """A narrowly timed OFF-EV precharge can resolve a real peak under paired native replay."""
    from car_charging_plan import _replay_candidate, build_native_slots
    from power_readiness import prepare_candidate, stage_household_readiness

    options, slots, seed = _inputs(base)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 35
    for minute in range(0, base.forecast_minutes + 30, 5):
        load_kw = 2.0 if minute < 360 else 4.0
        base.load_minutes_step[minute] = load_kw / 12
        base.load_minutes_step10[minute] = load_kw / 12
        base.pv_forecast_minute_step[minute] = 0
        base.pv_forecast_minute10_step[minute] = 0
    # The fixture initially shares its PV dictionaries. Only the low-solar
    # forecast needs battery support for the same 9 kW load and 6 kW grid.
    base.pv_forecast_minute10_step = dict(base.pv_forecast_minute_step)
    base.load_minutes_step[650] = base.load_minutes_step10[650] = 9.0 / 12
    base.pv_forecast_minute_step[650] = 4.0 / 12
    base.pv_forecast_minute10_step[650] = 1.0 / 12
    slots = build_native_slots(base, options)
    cheap_only = prepare_candidate(base, options, seed, slots, ([], [], []))
    _windows, cheap_checks = _replay_candidate(base, options, cheap_only, slots)
    assert cheap_checks["nominal"]["passed"], cheap_checks
    assert "site_import_exceeded" in cheap_checks["pv10"]["reasons"], cheap_checks

    base.car_charging_pending = None
    blocked = stage_household_readiness(base, options, slots, "test_default_cheap_only")
    assert blocked["status"] != "candidate" and base.car_charging_pending is None
    base.args["battery_power_readiness"]["peak_precharge_price_ceiling"] = 21.0
    base.rate_import_base = dict(base.rate_import)
    base.rate_import_base_replicated = {}
    base.rate_import_replicated = {}
    expensive_minute = base.minutes_now + 622
    base.rate_import[expensive_minute] = 21.0
    blocked = stage_household_readiness(base, options, build_native_slots(base, options), "test_peak_price_cap")
    assert blocked["status"] != "candidate" and base.car_charging_pending is None
    base.rate_import[expensive_minute] = 20.0
    base.rate_import_base[expensive_minute] = 21.0
    blocked = stage_household_readiness(base, options, slots, "test_peak_base_cap")
    assert blocked["status"] != "candidate" and base.car_charging_pending is None
    base.rate_import_base[expensive_minute] = 20.0
    for provenance in (base.rate_import_base_replicated, base.rate_import_replicated):
        provenance[expensive_minute] = "copy"
        blocked = stage_household_readiness(base, options, slots, "test_peak_price_gap")
        assert blocked["status"] != "candidate" and base.car_charging_pending is None
        provenance.clear()
    with patch("car_charging_plan.build_candidate") as economic_solver:
        report = stage_household_readiness(base, options, slots, "test_peak_precharge")
    economic_solver.assert_not_called()
    assert report["status"] == "candidate", report
    rescue = report["power_readiness_target_attempts"][-1]
    assert rescue.get("strategy") == "bounded_peak_precharge", rescue
    assert rescue["paired_safe"] is True, rescue
    assert rescue["precharge_windows"] == [
        {
            "start": base.minutes_now + 620,
            "end": base.minutes_now + 655,
            "target_soc_percent": 35,
        }
    ], rescue
    assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes and check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())
    assert report["battery_plan_improvement"] is False
    assert report["cost_convention"] == "explicit_power_availability_service_paired_native_cost_not_claimed_savings"
    commands = base.car_charging_pending["commands"]
    precharge = [command for command in commands if base.minutes_now + 620 <= command["start"] < base.minutes_now + 655]
    assert len(precharge) == 7, precharge
    assert all(command["target_soc"] == 35 and command["ev_on"] is False for command in precharge), precharge

    # An earlier load spike is already covered. The actual shortfall falls
    # inside an expensive band; carry forward energy bought before it.
    base.load_minutes_step[60] = base.load_minutes_step10[60] = 7 / 12
    for offset in range(640, 690):
        base.rate_import[base.minutes_now + offset] = base.rate_import_base[base.minutes_now + offset] = 25.0
    base.car_charging_pending = None
    report = stage_household_readiness(base, options, build_native_slots(base, options), "medium_before_peak")
    attempt = report["power_readiness_target_attempts"][-1]
    assert report["status"] == "candidate" and attempt["paired_safe"], attempt
    window = attempt["precharge_windows"][0]
    assert base.minutes_now + 580 <= window["start"] < window["end"] == base.minutes_now + 640, window
    assert attempt["first_peak_minute"] == base.minutes_now + 650
    assert all(check["passed"] and check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())
    assert all(not command["ev_on"] for command in base.car_charging_pending["commands"])
    base.rate_import_base_replicated[base.minutes_now + 639] = "copy"
    base.car_charging_pending = None
    report = stage_household_readiness(base, options, build_native_slots(base, options), "unpublished_medium")
    assert report["status"] != "candidate" and base.car_charging_pending is None
    base.rate_import_base_replicated.clear()
    for offset in range(640, 690):
        base.rate_import[base.minutes_now + offset] = base.rate_import_base[base.minutes_now + offset] = 20.0
    for offset, watts in zip((650, 660, 670, 680), (6573.6, 6546, 6336, 6143)):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = watts / 12000
        base.pv_forecast_minute10_step[offset] = 0
    report = stage_household_readiness(base, options, build_native_slots(base, options), "four_evening_peaks")
    attempt = report["power_readiness_target_attempts"][-1]
    assert report["status"] == "candidate" and attempt["paired_safe"], attempt
    window = attempt["precharge_windows"][0]
    assert window["end"] == base.minutes_now + 685 and window["end"] - window["start"] == 60
    assert all(check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())


def test_peak_precharge_rolling_reschedule(base):
    """Replan the remainder rather than dropping support five minutes into an approved run."""
    from car_charging_plan import build_native_slots
    from power_readiness import readiness_input_fingerprint, stage_household_readiness

    options, _slots, _seed = _inputs(base)
    base.args["battery_power_readiness"].update(maximum_soc_percent=35, peak_precharge_price_ceiling=21.0)
    for minute in range(base.forecast_minutes):
        base.rate_import[base.minutes_now + minute] = 20.0 if minute < 360 else 8.1
    base.rate_import_base = dict(base.rate_import)
    base.rate_import_base_replicated = {}
    base.rate_import_replicated = {}
    for remaining in (30, 25, 20, 15, 10):
        for offset in range(0, base.forecast_minutes, 5):
            base.load_minutes_step[offset] = base.load_minutes_step10[offset] = (8.0 if offset == remaining else 4.0) / 12
            base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
        # With 4 kW of load, 2 kW is left for charging with 90% efficiency.
        base.soc_kw = base.reserve + (30 - remaining) * 2 / 60 * 0.9
        report = stage_household_readiness(base, options, build_native_slots(base, options), "test_peak_replan")
        assert report["status"] == "candidate", (remaining, report["status"])
        attempt = report["power_readiness_target_attempts"][-1]
        assert attempt["paired_safe"] and attempt["precharge_windows"] == [{"start": base.minutes_now, "end": base.minutes_now + remaining + 5, "target_soc_percent": 35}]
        assert all(check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())
    fingerprint = base.car_charging_pending["readiness_input_fingerprint"]
    base.rate_import_base_replicated[base.minutes_now + 1] = "copy"
    assert readiness_input_fingerprint(base) != fingerprint


def test_peak_precharge_does_not_spend_daily_margin_above_peak_cap(base):
    """A published daily margin cannot raise an expensive precharge above the peak cap."""
    from car_charging_plan import build_native_slots
    from power_readiness import _peak_precharge_candidate, prepare_candidate

    options, _slots, seed = _daily_margin_inputs(base, 4.0)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 35
    slots = build_native_slots(base, options)
    result = prepare_candidate(base, options, seed, slots, ([], [], []))
    assert result.power_readiness["target_soc_percent"] > 35

    candidate = _peak_precharge_candidate(
        base,
        result,
        slots,
        {"start": base.minutes_now + 620, "end": base.minutes_now + 655},
    )
    precharge_limit = next(limit for window, limit in zip(candidate.native_policy_windows[1], candidate.native_policy_windows[2]) if window["start"] <= base.minutes_now + 620 < window["end"])
    assert abs(precharge_limit - base.soc_max * 0.35) < 1e-9, precharge_limit
    overlap = _peak_precharge_candidate(base, result, slots, {"start": base.minutes_now + 470, "end": base.minutes_now + 505})
    assert overlap.native_policy_windows[2][0] == result.native_policy_windows[2][0] > precharge_limit


def test_peak_rescue_keeps_impossible_power_failure_rejected(base):
    """The peak rescue cannot turn a physically unsupported load into a staged service."""
    from car_charging_plan import build_native_slots
    from power_readiness import stage_household_readiness

    options, _slots, _seed = _inputs(base)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 35
    base.args["battery_power_readiness"]["peak_precharge_price_ceiling"] = 21.0
    base.rate_import_base = dict(base.rate_import)
    base.rate_import_base_replicated = {}
    base.rate_import_replicated = {}
    for minute in range(0, base.forecast_minutes + 30, 5):
        load_kw = 2.0 if minute < 360 else 4.0
        base.load_minutes_step[minute] = load_kw / 12
        base.load_minutes_step10[minute] = load_kw / 12
        base.pv_forecast_minute_step[minute] = 0
        base.pv_forecast_minute10_step[minute] = 0
    base.load_minutes_step[650] = base.load_minutes_step10[650] = 100.0 / 12
    base.car_charging_pending = None
    slots = build_native_slots(base, options)
    report = stage_household_readiness(base, options, slots, "test_impossible_peak")
    assert report["status"] != "candidate", report
    assert report["execution_reason"] == "power_readiness_native_replay_failed", report
    rescue = report["power_readiness_target_attempts"][-1]
    assert rescue.get("strategy") == "bounded_peak_precharge", rescue
    assert rescue["paired_safe"] is False, rescue
    assert any("site_import_exceeded" in check["reasons"] for check in report["native_checks"].values()), report
    assert base.car_charging_pending is None


def test_cheap_peak_cover_rejects_unapproved_targets_and_ev_authority(base):
    """A service replay target cannot exceed policy bounds or grant any EV-on schedule."""
    from power_readiness import prepare_candidate

    options, slots, seed = _inputs(base)
    base.args["battery_power_readiness"]["maximum_soc_percent"] = 70
    for target in (71, 34, True, 35.0):
        try:
            prepare_candidate(base, options, seed, slots, ([], [], []), service_target_percent=target)
        except ValueError:
            continue
        raise AssertionError("Unapproved service replay target accepted")
    for fault in ("not_household", "ev_on"):
        changed_options = {**options, "house_only": fault != "not_household"}
        changed_seed = deepcopy(seed)
        if fault == "ev_on":
            changed_seed.actions[0].ev_action = "on"
        try:
            prepare_candidate(base, changed_options, changed_seed, slots, ([], [], []), service_target_percent=70)
        except ValueError:
            continue
        raise AssertionError("Non-domestic replay target accepted")


def test_readiness_defaults_off_and_rejects_invalid_settings(base):
    """Explicit opt-in is required and invalid settings cannot silently become an enabled policy."""
    import power_readiness

    options, slots, result = _inputs(base)
    base.args.pop("battery_power_readiness")
    assert power_readiness.prepare_candidate(base, options, result, slots) is result
    base.args["battery_power_readiness"] = {"enabled": True}
    assert power_readiness.readiness_settings(base)["daily_energy_margin_kwh"] == 0.0
    assert power_readiness.readiness_settings(base)["peak_precharge_price_ceiling"] is None
    for invalid_cap in (True, "20", 1001, float("nan")):
        base.args["battery_power_readiness"] = {"enabled": True, "peak_precharge_price_ceiling": invalid_cap}
        try:
            power_readiness.readiness_settings(base)
        except ValueError:
            continue
        raise AssertionError("Invalid peak precharge price ceiling accepted")
    for invalid in (True, {"enabled": "true"}, {"enabled": True, "target_soc_percent": 100}, {"enabled": True, "minimum_cheap_minutes": 0}, {"enabled": True, "price_spread": float("nan")}):
        base.args["battery_power_readiness"] = invalid
        try:
            power_readiness.prepare_candidate(base, options, result, slots)
        except ValueError:
            continue
        raise AssertionError("Invalid readiness configuration accepted")
    for invalid_margin in (-0.1, 10.1, True, float("nan")):
        base.args["battery_power_readiness"] = {"enabled": True, "daily_energy_margin_kwh": invalid_margin}
        try:
            power_readiness.readiness_settings(base)
        except ValueError:
            continue
        raise AssertionError("Invalid daily energy margin accepted")


def test_flat_cheap_weekend_and_holiday_buffer_without_changing_reserve(base):
    """The same long cheap tariffs activate readiness on any weekday, including holidays."""
    import power_readiness
    from car_charging_plan import _replay_candidate, _replay

    options, slots, original = _inputs(base)
    before = deepcopy(base.args)
    for weekday in (0, 5, 6):
        base.midnight_utc = datetime(2026, 11, 9, tzinfo=timezone.utc) + timedelta(days=weekday)
        base.now_utc = base.midnight_utc + timedelta(minutes=base.minutes_now)
        prepared = power_readiness.prepare_candidate(base, options, original, slots)
        assert prepared is not original
        assert prepared.power_readiness["active"] is True
        assert prepared.power_readiness["target_soc_percent"] == 35
        assert prepared.actions[0].battery_mode == "charge"
        windows, checks = _replay_candidate(base, options, prepared, slots)
        assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes for check in checks.values()), checks
        assert all(limit >= base.soc_max * 0.35 for window, limit in zip(windows[1], windows[2]) if window["start"] == base.minutes_now)
        full = _replay(base, options, prepared, slots, windows, 0)
        assert max(full["_charge_peak_kwh"]) >= base.soc_max * 0.35 - 0.01
        assert base.reserve == base.soc_max * 0.1
        assert base.args == before
        assert all(action.battery_mode == "demand" for action in original.actions)


def test_expensive_flat_or_short_cheap_period_does_not_activate(base):
    """Flatness alone is not cheapness and a brief dip cannot authorise a standing buffer."""
    import power_readiness

    for cheap_minutes in (0, 60):
        options, slots, result = _inputs(base)
        for minute in base.rate_import:
            base.rate_import[minute] = 8.1 if base.minutes_now <= minute < base.minutes_now + cheap_minutes else 30.0
        assert power_readiness.prepare_candidate(base, options, result, slots) is result


def test_readiness_continues_near_end_of_long_cheap_period(base):
    """Earlier observed cheap hours prevent readiness switching off merely as the future interval shrinks."""
    import power_readiness

    options, slots, result = _inputs(base)
    for minute in base.rate_import:
        base.rate_import[minute] = 8.1 if base.minutes_now - 360 <= minute < base.minutes_now + 60 else 30.0
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    assert prepared.power_readiness["active"] is True
    assert prepared.actions[0].battery_mode == "charge"


def test_long_cheap_band_is_not_removed_by_a_brief_even_cheaper_future_dip(base):
    """A cheap weekend buffer cannot disappear just because one later short interval is cheaper still."""
    import power_readiness

    options, slots, result = _inputs(base)
    for minute in range(base.minutes_now + 400, base.minutes_now + 430):
        base.rate_import[minute] = 0.0
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    assert getattr(prepared, "power_readiness", {}).get("active") is True
    assert prepared.actions[0].battery_mode == "charge"


def test_real_solver_and_generated_reference_keep_the_same_readiness_service(base):
    """The optimizer and its independently generated native alternative cannot shed readiness to save money."""
    from car_charging_plan import build_candidate, _replay_candidate
    from car_charging_household import _generate_low_rates_native_reference

    options, _slots, _result = _inputs(base)
    result, slots = build_candidate(base, options)
    assert getattr(result, "power_readiness", {}).get("active") is True, "real solver output omitted the requested service"
    windows, checks = _replay_candidate(base, options, result, slots)
    assert all(check["passed"] for check in checks.values()), checks
    schedule = tuple((action.slot_index, action.ev_action) for action in result.actions)
    reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
    assert reference["status"] == "paired_safe", reference
    assert reference["provenance"]["power_readiness"]["active"] is True
    for candidate_windows in (windows, reference["windows"]):
        first = next(limit for window, limit in zip(candidate_windows[1], candidate_windows[2]) if window["start"] <= base.minutes_now < window["end"])
        assert first >= base.soc_max * 0.35
    assert all(action.battery_mode == "charge" for action in reference["result"].actions[:72])

    from car_charging_plan import build_native_slots

    base.args["battery_power_readiness"].update(peak_precharge_price_ceiling=15, maximum_soc_percent=70, cheap_price_ceiling=10)
    base.low_rates[0]["end"] = base.minutes_now + 360
    base.soc_max = 20
    base.soc_kw = base.reserve = options["terminal_min"] = 2
    options.update(manual_metered=True, house_only=False)
    for offset in range(360, base.forecast_minutes, 5):
        load = 9 if offset == 650 else 2 if 615 <= offset < 650 else 6
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = load / 12
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    for offset in range(615, 655):
        base.rate_import[base.minutes_now + offset] = 11.2
    base.rate_import_base = dict(base.rate_import)
    base.rate_import_replicated = {}
    base.rate_import_base_replicated = {}
    slots = build_native_slots(base, options)
    reference = _generate_low_rates_native_reference(base, options, schedule, checks, slots)
    assert reference["status"] == "paired_safe", reference.get("provenance")
    assert reference["provenance"]["peak_precharge"]["start"] == base.minutes_now + 620
    assert tuple((a.slot_index, a.ev_action) for a in reference["result"].actions) == schedule
    assert all(c["passed"] and c["peak_import_w"] <= 6000.01 for c in reference["checks"].values())
    base.rate_import_base_replicated[base.minutes_now + 622] = "copy"
    assert _generate_low_rates_native_reference(base, options, schedule, checks, slots)["status"] == "unsafe"


def test_buffer_is_spendable_for_ten_kw_burst_and_recovers(base):
    """A 35% target supplies a 10 kW burst above 6 kW and replenishes without raising reserve."""
    import power_readiness
    from car_charging_plan import _replay

    options, slots, result = _inputs(base)
    base.soc_kw = base.soc_max * 0.35
    for minute in range(60, 120, 5):
        base.load_minutes_step[minute] = base.load_minutes_step10[minute] = 10 * 5 / 60
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    check = _replay(base, options, prepared, slots, prepared.native_policy_windows, 0)
    assert check["passed"], check
    assert check["minimum_battery_kwh"] < base.soc_max * 0.35 - 1
    assert check["minimum_battery_kwh"] >= base.reserve - 0.002
    assert max(check["_charge_peak_kwh"]) >= base.soc_max * 0.35 - 0.01
    assert check["peak_import_w"] <= 6000 + 1e-6


def test_dynamic_buffer_and_impossible_power_never_hide_import_violation(base):
    """Long predicted deficits can increase readiness, but an impossible instantaneous deficit remains rejected."""
    import power_readiness
    from car_charging_plan import _replay

    options, slots, result = _inputs(base)
    base.soc_kw = base.soc_max * 0.6
    for minute in range(60, 240, 5):
        base.load_minutes_step[minute] = base.load_minutes_step10[minute] = 10 * 5 / 60
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    assert 35 < prepared.power_readiness["target_soc_percent"] <= 60
    for minute in range(60, 65, 5):
        base.load_minutes_step[minute] = base.load_minutes_step10[minute] = 20 * 5 / 60
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    check = _replay(base, options, prepared, slots, prepared.native_policy_windows, 0)
    assert check["passed"] is False and "site_import_exceeded" in check["reasons"]
    assert check["peak_import_w"] > 6000


def test_no_ev_readiness_stages_and_dispatches_without_economic_fallback_or_vehicle_reads(base):
    """Explicit readiness charges the house from reserve with the EV unavailable and ordinary economic fallback off."""
    from tests.test_car_planning_grid_support import _household_template_fixture
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    inverter, writes = _household_template_fixture(base, minutes=360, economic_fallback=False)
    reset_rates(base, 8.1, 0)
    base.args["battery_power_readiness"] = {"enabled": True}
    base.soc_kw = inverter.soc_kw = base.reserve
    inverter.soc_percent = 10
    reads = []
    original = base.ha_interface.api_call

    def observe_read(endpoint, **kwargs):
        """Record the live control reads; no vehicle energy or consent should be necessary."""
        reads.append(endpoint)
        return original(endpoint, **kwargs)

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc), patch.object(base.ha_interface, "api_call", side_effect=observe_read):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate", report
        assert report["power_readiness"]["active"] is True
        assert report["power_readiness_service"] is True
        assert report["battery_plan_improvement"] is False
        assert report["proposed_ev_windows"] == []
        assert base.car_charging_pending["commands"][0]["target_soc"] == 35
        assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
    assert base.car_charging_report["status"] == "applied"
    assert base.args["car_charging_household_economic_fallback"] is False
    assert all("ev_soc" not in item and "permission" not in item for item in reads)
    assert writes


def test_readiness_respects_mode_dwell(base):
    """Keep the most cheap minutes without clipping either side of a native mode run."""
    from battery_window import commands_respect_windows
    from car_charging_plan import _candidate_commands
    from power_readiness import prepare_candidate

    options, slots, seed = _inputs(base)
    options.update(initial_window_mode=None, initial_window_remaining_minutes=0, battery_min_window_minutes=30)
    # The cheap band ends at +360. Native Demand continues for only ten
    # more minutes before a separately planned half-hour charge to 80%.
    for action in seed.actions[74:80]:
        action.battery_mode = "charge"
    start = base.minutes_now + 370
    windows = ([], [{"start": start, "end": start + 30, "average": 20}], [base.soc_max * 0.8])
    prepared = prepare_candidate(base, options, seed, slots, windows)
    trace = prepared.power_readiness["window_adjustment"]
    assert (trace["from_mode"], trace["to_mode"], trace["offset_minutes"], trace["remaining_minutes"], trace["deferred_minutes"]) == ("demand", "charge", 370, 20, 20), trace
    commands = _candidate_commands(base, prepared, slots, prepared.native_policy_windows)
    assert commands_respect_windows(commands, 30)
    assert [c["target_soc"] for c in commands] == [35] * 68 + [0] * 6 + [80] * 6 + [0] * (len(slots) - 80)
    assert all(action.battery_mode == "demand" for action in seed.actions[:74])
    assert all(not c["ev_on"] for c in commands)

    # An already-committed Demand mode leaves too little time for a cheap
    # run. Never extend readiness into an expensive minute to fill the gap.
    for minute in range(base.minutes_now + 35, base.minutes_now + 360):
        base.rate_import[minute] = 20.0
    options.update(initial_window_mode="demand", initial_window_remaining_minutes=10)
    prepared = prepare_candidate(base, options, seed, slots, windows)
    assert all(action.battery_mode == "demand" for action in prepared.actions[:74])
    assert prepared.power_readiness["window_adjustment"]["deferred_minutes"] == 25
    assert prepared.native_policy_windows[2] == windows[2]

    # At the other edge, retain Demand for the first 30 minutes and then
    # enable readiness, not a blanket rejection of the entire band.
    options.update(initial_window_mode=None, initial_window_remaining_minutes=0)
    for minute in range(base.minutes_now, base.minutes_now + 390):
        base.rate_import[minute] = 20.0 if minute < base.minutes_now + 10 else 8.1
    prepared = prepare_candidate(base, options, seed, slots, windows)
    assert all(action.battery_mode == "demand" for action in prepared.actions[:6])
    assert all(action.battery_mode == "charge" for action in prepared.actions[6:80])
    assert prepared.power_readiness["window_adjustment"]["deferred_minutes"] == 20


def test_readiness_unrepairable_window(base):
    """Never relax a real observed commitment or edit inherited commands outside the band."""
    from power_readiness import prepare_candidate

    options, slots, seed = _inputs(base)
    options.update(initial_window_mode="charge", initial_window_remaining_minutes=30, battery_min_window_minutes=30)
    for minute in range(base.minutes_now, base.minutes_now + 390):
        base.rate_import[minute] = 20.0 if minute < base.minutes_now + 10 else 8.1
    try:
        prepare_candidate(base, options, seed, slots, ([], [], []))
    except ValueError as exc:
        assert exc.trace == {"from_mode": "charge", "to_mode": "demand", "offset_minutes": 0, "remaining_minutes": 30, "minimum_minutes": 30}
        assert str(exc) == "Power readiness violates battery mode commitment"
    else:
        raise AssertionError("A real mode commitment was ignored")


def test_mode_commitment_solar_ev_and_missing_forecast_are_not_overridden(base):
    """Readiness cannot override an existing Demand commitment, solar-only EV or incomplete physical inputs."""
    import power_readiness

    options, slots, result = _inputs(base)
    options.update(initial_window_mode="demand", initial_window_remaining_minutes=10, battery_min_window_minutes=5)
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    assert all(action.battery_mode == "demand" for action in prepared.actions[:2])
    assert prepared.actions[2].battery_mode == "charge"
    options.update(initial_window_remaining_minutes=0, ev_charging_priority="solar")
    result.actions[0].ev_action = "on"
    prepared = power_readiness.prepare_candidate(base, options, result, slots)
    assert prepared.actions[0].battery_mode == "demand" and prepared.actions[0].ev_action == "on"
    base.pv_forecast_minute10_step.pop(0)
    try:
        power_readiness.prepare_candidate(base, options, result, slots)
    except (ValueError, KeyError):
        return
    raise AssertionError("Missing PV10 physical evidence did not fail closed")


def test_readiness_charge_intent_is_retained_above_target_on_the_real_shared_template(base):
    """A ready battery above 35% retains the bounded Grid intent rather than a software overshoot stop."""
    from tests.test_car_planning_grid_support import _household_template_fixture
    from inverter_service_control import dispatch_template

    inverter, writes = _household_template_fixture(base)
    inverter.soc_percent = 60
    assert inverter.inv_has_target_soc is False
    assert dispatch_template(inverter, 35, charge_ceiling=True) is True
    assert writes
    for row in range(1, 7):
        assert base.get_state_wrapper(entity_id="select.combined_test_program_{}_charging".format(row)) == "Grid"
        assert float(base.get_state_wrapper(entity_id="number.combined_test_program_{}_soc".format(row))) == 35
    # The generic software-controlled overshoot stop remains unchanged elsewhere.
    inverter.inverter_type = "OtherServiceProfile"
    inverter.adjust_charge_immediate(35, freeze=False)
    assert all(base.get_state_wrapper(entity_id="select.combined_test_program_{}_charging".format(row)) == "Disabled" for row in range(1, 7))


def test_domestic_service_revokes_changed_tariff_or_disabled_policy_before_dispatch(base):
    """A stale price proof or removed service opt-in cannot retain domestic authority."""
    from tests.test_car_planning_grid_support import _household_template_fixture
    from tests.car_planning_fixtures import car_settings
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_household import execution_evidence, HouseholdFallbackBlocked

    for fault in ("tariff", "disabled"):
        _inverter, writes = _household_template_fixture(base, minutes=360, economic_fallback=False)
        reset_rates(base, 8.1, 0)
        base.args["battery_power_readiness"] = {"enabled": True}
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
            assert report["status"] == "candidate", report
            pending = base.car_charging_pending
            if fault == "tariff":
                base.rate_import[base.minutes_now] += 0.25
            else:
                base.args["battery_power_readiness"]["enabled"] = False
            try:
                execution_evidence(base, car_settings(base), pending)
            except HouseholdFallbackBlocked as exc:
                assert exc.reason == ("power_readiness_inputs_changed" if fault == "tariff" else "household_fallback_not_authorised")
            else:
                raise AssertionError("Stale readiness service retained authority")
        assert not writes


def test_ev_waits_when_house_peak_uses_the_available_battery_power(base):
    """The real solver delays the flexible EV rather than shedding the house or hiding a power shortage."""
    from car_charging_plan import build_candidate, _replay_candidate

    options, _slots, _result = _inputs(base, minutes=360)
    base.soc_kw = base.soc_max * 0.35
    base.car_charging_limit[0] = 1.0
    options.update(house_only=False, pause=20, restart=25, forecast_basis="envelope")
    for minute in range(0, 360, 5):
        base.load_minutes_step[minute] = base.load_minutes_step10[minute] = (8 if minute < 30 else 1) * 5 / 60
    result, slots = build_candidate(base, options)
    assert result.actions, result
    assert all(action.ev_action == "off" for action in result.actions[:6])
    assert any(action.ev_action == "on" for action in result.actions[6:])
    _windows, checks = _replay_candidate(base, options, result, slots)
    assert all(check["passed"] for check in checks.values()), checks


def test_inactive_domestic_readiness_leaves_ordinary_native_control_unchanged(base):
    """Enabling the policy must not block ordinary household control when no cheap interval qualifies."""
    from tests.test_car_planning_grid_support import _household_template_fixture
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    _inverter, writes = _household_template_fixture(base, minutes=360, economic_fallback=False)
    reset_rates(base, 30.0, 0)
    base.args["battery_power_readiness"] = {"enabled": True}
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "household_fallback", report
        assert report["power_readiness"]["active"] is False
        assert execute_car_charging_plan(base) is None, base.car_charging_report
    assert base.car_charging_pending is None and not writes


def test_readiness_setting_is_admitted_by_full_ev_configuration(base):
    """The real configuration entry point must accept readiness before any candidate overlay runs."""
    from tests.test_car_planning_grid_support import _support_fixture
    from tests.test_infra import reset_rates
    from car_charging_plan import _options, evaluate_car_charging

    _support_fixture(base)
    base.args["battery_power_readiness"] = {"enabled": True, "minimum_cheap_minutes": 30}
    base.export_limit = 0
    reset_rates(base, 8.1, 0)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("inverter_service_control.validate_template"):
        assert _options(base)["grid_charge_support_w"] == 6000
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] not in ("invalid_input", "error"), report
    assert report["control_model"] == "deye_solarman"
    assert report["power_readiness"]["active"] is True


def test_household_readiness_survives_native_memory_cleanup(base):
    """Ordinary debug-off cleanup cannot erase evidence needed by the next real lease refresh."""
    from tests.test_car_planning_actual import _set_entity
    from tests.test_car_planning_grid_support import _household_template_fixture
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease

    for invalidation in ("tariff", "expired", "logging_failure"):
        inverter, writes = _household_template_fixture(base, minutes=360, economic_fallback=False)
        reset_rates(base, 8.1, 0)
        base.args.update(battery_power_readiness={"enabled": True}, car_charging_recurring_session={"enabled": True})
        base.soc_kw = inverter.soc_kw = base.reserve
        inverter.soc_percent = 10
        base.debug_enable = False
        started = base.now_utc
        with patch("car_charging_plan._observation_clock", return_value=started), patch("car_charging_execute._clock", return_value=started):
            assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
            assert execute_car_charging_plan(base)[0] == "Charging"
        before = len(writes)
        base.release_plan_forecasts()
        if invalidation == "expired":
            _set_entity(base, "binary_sensor.combined_test_relay", "unavailable")
        for seconds in (3, 15, 60, 240):
            observed = started + timedelta(seconds=seconds)
            with patch("car_charging_plan._observation_clock", return_value=observed), patch("car_charging_execute._clock", return_value=observed):
                refresh_car_charging_lease(base)
            assert base.car_charging_execution is not None, base.car_charging_report
            assert base.car_charging_report["status"] == "applied", base.car_charging_report
            assert len(writes) == before, "A cache-only refresh rewrote the inverter"
        if invalidation in ("tariff", "logging_failure"):
            base.rate_import[base.minutes_now] += 0.25
        else:
            base.minutes_now += 5
        observed = started + timedelta(seconds=300 if invalidation == "expired" else 241)
        with (
            patch("car_charging_plan._observation_clock", return_value=observed),
            patch("car_charging_execute._clock", return_value=observed),
            patch.object(base, "log", side_effect=OSError("synthetic logging failure") if invalidation == "logging_failure" else None) as log,
        ):
            refresh_car_charging_lease(base)
        reason = "receipt_expired" if invalidation == "expired" else "power_readiness_inputs_changed"
        assert any(call.args == ("Info: EV/household authority withdrawn: " + reason,) for call in log.call_args_list), log.call_args_list
        assert base.car_charging_execution is None
        assert base.car_charging_report["status"] != "applied"
        if invalidation == "expired":
            assert base.car_charging_report["household_demand_handback"] is True
            assert len(writes) > before
        base.release_plan_forecasts()
        assert all(not getattr(base, name) for name in ("load_minutes_step", "load_minutes_step10", "pv_forecast_minute_step", "pv_forecast_minute10_step"))


def test_automatic_now_is_current_band_only_and_restores_requested_priority(base):
    """Automatic NOW uses real long cheap bands, never writes the selector or overrides solar."""
    from power_readiness import readiness_ev_priority

    _inputs(base)
    base.args["battery_power_readiness"] = {"enabled": True, "auto_ev_now": True}
    before = deepcopy(base.args)
    for minutes in (359, 360):
        for minute in base.rate_import:
            base.rate_import[minute] = 8.1 if base.minutes_now <= minute < base.minutes_now + minutes else 30.0
        assert readiness_ev_priority(base, "cost", "apply", base.now_utc) == ("now" if minutes == 360 else "cost")
    assert readiness_ev_priority(base, "solar", "apply", base.now_utc) == "solar"
    assert readiness_ev_priority(base, "cost", "shadow", base.now_utc) == "cost"
    assert readiness_ev_priority(base, "cost", "apply", base.now_utc + timedelta(minutes=360)) == "cost"
    for minute in base.rate_import:
        base.rate_import[minute] = 8.1 if base.minutes_now + 60 <= minute < base.minutes_now + 420 else 30.0
    assert readiness_ev_priority(base, "cost", "apply", base.now_utc) == "cost"
    for minute in base.rate_import:
        base.rate_import[minute] = 8.1 if base.minutes_now - 300 <= minute < base.minutes_now + 60 else 30.0
    assert readiness_ev_priority(base, "asap", "apply", base.now_utc) == "now"
    base.rate_import.pop(base.minutes_now)
    assert readiness_ev_priority(base, "cost", "apply", base.now_utc) == "cost"
    assert base.args == before


def _readiness_ev_fixture(base):
    """Keep real session/Storage checks and mirror only mocked live HA control-state reads."""
    from tests.test_car_planning_session import session_inputs

    result = session_inputs(base)
    base.ha_interface.is_alive = lambda: True

    def live_state(endpoint, **_kwargs):
        """Return the synthetic current-state REST contract without consulting any real service."""
        entity = endpoint.removeprefix("/api/states/")
        payload = base.ha_interface.get_state(entity_id=entity, raw=True)
        if not isinstance(payload, dict):
            return None
        return {**payload, "entity_id": entity, **{key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in payload.items() if key in ("last_changed", "last_updated")}}

    base.ha_interface.api_call = live_state
    return result


def test_full_ev_automatic_now_is_revalidated_before_dispatch(base):
    """A new EV start cannot retain an automatic NOW proof after its current cheap band disappears."""
    from tests.car_planning_fixtures import car_settings
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    for changed in (False, True):
        _inverter, writes, _sources, _targets = _readiness_ev_fixture(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority="cost", household_fallback=True, household_economic_fallback=False)
        base.args["battery_power_readiness"] = {"enabled": True, "auto_ev_now": True}
        reset_rates(base, 8.1, 0)
        for minute in range(base.minutes_now - 360, base.minutes_now):
            base.rate_import[minute] = 8.1
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
            assert report["status"] == "candidate", report
            assert report["ev_charging_priority"] == "cost"
            assert report["effective_ev_charging_priority"] == "now"
            assert base.car_charging_pending["commands"][0]["ev_on"] is True
            if changed:
                base.rate_import[base.minutes_now] = 30.0
            executed = execute_car_charging_plan(base)
        if changed:
            assert not writes and base.car_charging_execution is None, base.car_charging_report
        else:
            assert executed[0] == "Charging", base.car_charging_report
            assert base.car_charging_report["status"] == "applied"
        assert car_settings(base)["ev_charging_priority"] == "cost"


def test_now_with_empty_home_battery_prepares_house_instead_of_deadlocking(base):
    """A fully authorised EV session below restart SOC can prepare domestic energy without starting the EV."""
    from tests.car_planning_fixtures import car_settings
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    for requested in ("now", "cost"):
        inverter, writes, _sources, _targets = _readiness_ev_fixture(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority=requested, household_fallback=True, household_economic_fallback=False)
        base.args["battery_power_readiness"] = {"enabled": True, "auto_ev_now": True}
        base.all_active_keep = {}
        base.soc_kw = inverter.soc_kw = base.reserve
        inverter.soc_percent = 10
        reset_rates(base, 8.1, 0)
        for minute in range(base.minutes_now - 360, base.minutes_now):
            base.rate_import[minute] = 8.1
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
            assert report["status"] == "candidate" and report["power_readiness_service"] is True, report
            assert report["domestic_only"] is True and report["proposed_ev_windows"] == []
            assert all(not command["ev_on"] for command in base.car_charging_pending["commands"])
            assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
        assert writes and not any(service.startswith("switch") for service, _data in writes)
        assert base.car_charging_execution["domestic_only"] is True
        assert settings["household_economic_fallback"] is False


def _future_cheap_readiness_ev_inputs(base, priority, future_cheap):
    """Keep EV consent real while varying only whether a qualifying cheap band is forecast."""
    from tests.car_planning_fixtures import car_settings
    from tests.test_infra import reset_rates

    inverter, writes, _sources, _targets = _readiness_ev_fixture(base)
    settings = car_settings(base)
    settings.update(ev_charging_priority=priority, household_fallback=True, household_economic_fallback=False, beam_width=128)
    base.args["battery_power_readiness"] = {"enabled": True, "auto_ev_now": False, "target_soc_percent": 35, "maximum_soc_percent": 60}
    base.all_active_keep = {}
    base.soc_kw = inverter.soc_kw = base.reserve
    base.forecast_minutes = 600
    reset_rates(base, 30, 0)
    for offset in range(base.forecast_minutes):
        price = 8.1 if future_cheap and 120 <= offset < 480 else 30.0
        base.rate_import[base.minutes_now + offset] = price
    for offset in range(0, base.forecast_minutes, 5):
        base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 0.5 * 5 / 60
        base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0.0
    return settings, writes


def _night_now_readiness_inputs(base, *, household_fallback=True, readiness_enabled=True, cheap_band=True):
    """Build the integrated 23% NOW case while independently varying its eligibility gates."""
    from tests.car_planning_fixtures import car_settings
    from tests.test_car_planning_actual import _set_entity
    from tests.test_infra import reset_rates

    inverter, writes, _sources, _targets = _readiness_ev_fixture(base)
    settings = car_settings(base)
    departure = (base.now_utc + timedelta(minutes=60)).isoformat()
    settings.update(
        ev_charging_priority="now",
        household_fallback=household_fallback,
        household_economic_fallback=False,
        ev_pause_percent=20,
        ev_restart_percent=25,
        import_limit_w=6000,
    )
    settings["session"] = {**settings["session"], "departure": departure}
    settings["confirmed_session"] = {**settings["confirmed_session"], "departure": departure}
    base.args["battery_power_readiness"] = {
        "enabled": readiness_enabled,
        "auto_ev_now": False,
        "target_soc_percent": 35,
        "maximum_soc_percent": 60,
    }
    base.import_limit = 6000
    base.all_active_keep = {}
    base.soc_kw = inverter.soc_kw = base.soc_max * 0.23
    inverter.soc_percent = 23
    _set_entity(base, settings["grid_charge_support"]["limit_entity"], "6000")
    reset_rates(base, 8.1 if cheap_band else 30.0, 0)
    for minute in range(base.minutes_now - 360, base.minutes_now + base.forecast_minutes):
        base.rate_import[minute] = 8.1 if cheap_band else 30.0
    return settings, writes


def test_now_stages_safe_deferred_ev_from_first_readiness_rejection(base):
    """A first NOW rejection can use a validated future band without report or SOC-growth history."""
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    _settings, writes = _night_now_readiness_inputs(base)
    target = base.car_charging_limit[0]
    assert base.soc_kw == base.soc_max * 0.23 and base.car_charging_report is None

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)

        assert report["status"] == "candidate" and report.get("domestic_only") is not True, report
        assert report["deferred_ev_fallback_attempted"] is True, report
        assert report["deferred_ev_fallback"]["requested_priority"] == "now"
        assert report["requested_ev_target_kwh"] == target and report["requested_ev_target_met"] is True
        assert report["proposed_ev_windows"] and report["proposed_ev_windows"][0]["start"] >= base.minutes_now + 5
        assert max(window["end"] for window in report["proposed_ev_windows"]) <= base.minutes_now + 60
        assert all(check["passed"] and check["final_ev_kwh"] >= target - 0.002 for check in report["native_checks"].values())
        assert not base.car_charging_pending["commands"][0]["ev_on"]
        executed = execute_car_charging_plan(base)

    assert executed[0] == "Charging" and base.car_charging_execution["command"]["ev_on"] is False
    assert not any(service.startswith("switch") for service, _data in writes)


def test_now_deferred_ev_requires_household_readiness_opt_in_and_cheap_band(base):
    """Fallback/readiness opt-out or a missing cheap band never stages a deferred EV plan."""
    from unit_test import create_predbat
    from car_charging_plan import evaluate_car_charging

    for case in ("household_opt_out", "readiness_disabled", "no_cheap_band"):
        fresh = create_predbat()
        _night_now_readiness_inputs(
            fresh,
            household_fallback=case != "household_opt_out",
            readiness_enabled=case != "readiness_disabled",
            cheap_band=case != "no_cheap_band",
        )
        with patch("car_charging_plan._observation_clock", return_value=fresh.now_utc):
            report = evaluate_car_charging(fresh, publish=False)

        assert not report.get("deferred_ev_fallback_attempted"), (case, report)
        assert report.get("proposed_ev_windows") == [], (case, report)
        assert fresh.car_charging_pending is None, (case, report)


def test_failed_now_and_asap_keep_future_household_readiness(base):
    """Failed EV starts still stage safe house charging at the next qualifying cheap band."""
    from car_charging_plan import _current_household_readiness, build_native_slots, evaluate_car_charging

    for priority in ("now", "asap"):
        settings, writes = _future_cheap_readiness_ev_inputs(base, priority, future_cheap=True)
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
            eligible = _current_household_readiness(base, settings)
        assert eligible, (base.minutes_now, base.forecast_minutes, settings.get("household_fallback"), base.args.get("battery_power_readiness"))

        def no_ev_candidate(observed_base, options):
            """Keep the EV solver outcome deterministically infeasible while retaining native slots."""
            return SimpleNamespace(status="no_plan_found", actions=()), build_native_slots(observed_base, options)

        with (
            patch("car_charging_plan._continuous_grid_support_shadow", return_value=(None, [])),
            patch("car_charging_plan.build_candidate", side_effect=no_ev_candidate),
            patch("car_charging_plan._observation_clock", return_value=base.now_utc),
        ):
            report = evaluate_car_charging(base, publish=False)

        assert report["status"] == "candidate" and report["domestic_only"] and report["power_readiness_service"], report
        assert report["joint_candidate_rejection"]["status"] == "no_plan_found"
        assert report["ev_priority_attempt"] == {"requested": priority, "effective": priority}
        assert report["proposed_ev_windows"] == []
        assert report["proposed_charge_windows"][0]["start"] == base.minutes_now + 120
        assert base.car_charging_pending["commands"] and all(not command["ev_on"] for command in base.car_charging_pending["commands"])
        assert [attempt["beam_width"] for attempt in report["joint_candidate_rejection"]["search_beam_attempts"]] == [settings["beam_width"], 512]
        assert not writes


def test_ev_failure_does_not_stage_readiness_without_a_qualifying_cheap_band(base):
    """A missing future cheap band remains a fail-closed EV rejection, not a domestic charge request."""
    from car_charging_plan import build_native_slots, evaluate_car_charging

    _settings, writes = _future_cheap_readiness_ev_inputs(base, "now", future_cheap=False)

    def no_ev_candidate(observed_base, options):
        """Keep the EV solver outcome deterministically infeasible while retaining native slots."""
        return SimpleNamespace(status="no_plan_found", actions=()), build_native_slots(observed_base, options)

    with (
        patch("car_charging_plan._continuous_grid_support_shadow", return_value=(None, [])),
        patch("car_charging_plan.build_candidate", side_effect=no_ev_candidate),
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
    ):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "no_plan_found" and "immediate_start_not_validated" in report["execution_blockers"], report
    assert base.car_charging_pending is None
    assert not writes


def test_failed_cost_candidate_keeps_future_household_readiness(base):
    """A rejected joint COST proposal can hand back to an upcoming cheap-band service."""
    from car_charging_plan import build_native_slots, evaluate_car_charging

    settings, writes = _future_cheap_readiness_ev_inputs(base, "cost", future_cheap=True)

    def no_ev_candidate(observed_base, options):
        """Keep the EV solver outcome deterministically infeasible while retaining native slots."""
        return SimpleNamespace(status="no_plan_found", actions=()), build_native_slots(observed_base, options)

    with (
        patch("car_charging_plan._continuous_grid_support_shadow", return_value=(None, [])),
        patch("car_charging_plan._search_joint_cost_candidates", return_value=(None, [])),
        patch("car_charging_plan.build_candidate", side_effect=no_ev_candidate),
        patch("car_charging_plan._observation_clock", return_value=base.now_utc),
    ):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "candidate" and report["domestic_only"] and report["power_readiness_service"], report
    assert report["joint_candidate_rejection"]["status"] == "economic_rejected"
    assert report["ev_priority_attempt"] == {"requested": "cost", "effective": "cost"}
    assert report["proposed_ev_windows"] == []
    assert report["proposed_charge_windows"][0]["start"] == base.minutes_now + 120
    assert base.car_charging_pending["commands"] and all(not command["ev_on"] for command in base.car_charging_pending["commands"])
    assert [attempt["beam_width"] for attempt in report["joint_candidate_rejection"]["search_beam_attempts"]] == [settings["beam_width"]]
    assert not writes


def test_cost_rejection_keeps_the_cheap_household_buffer(base):
    """A connected car needing every remaining step must not strand the house below restart SOC."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging
    from tests.car_planning_fixtures import car_settings
    from tests.test_car_planning_actual import _set_entity
    from tests.test_infra import reset_rates

    for case in ("reserve", "interrupted", "expensive", "disabled", "opt_out", "relay_changed", "price_changed"):
        inverter, writes, sources, targets = _readiness_ev_fixture(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority="cost", household_fallback=case != "opt_out", import_limit_w=6000, ev_pause_percent=20)
        settings.pop("household_economic_fallback", None)
        base.import_limit = 6000
        _set_entity(base, settings["grid_charge_support"]["limit_entity"], "6000")
        base.args["battery_power_readiness"] = {"enabled": case != "disabled", "auto_ev_now": False, "target_soc_percent": 35, "cheap_price_ceiling": 10}
        base.all_active_keep = {}
        inverter.soc_percent = 19 if case == "interrupted" else 10
        base.soc_kw = inverter.soc_kw = base.soc_max * 0.19 if case == "interrupted" else base.reserve
        price = 10.0 if case == "expensive" else 8.1
        reset_rates(base, price, 0)
        for minute in range(base.minutes_now - 360, base.minutes_now):
            base.rate_import[minute] = price
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
            report = evaluate_car_charging(base, publish=False)
            if case in ("expensive", "disabled", "opt_out"):
                assert report["status"] == "economic_rejected" and base.car_charging_pending is None, (case, report)
                continue
            assert report["status"] == "candidate" and report["domestic_only"] and report["power_readiness_service"], (case, report)
            assert report["joint_candidate_rejection"]["status"] == "economic_rejected"
            assert report["ev_priority_attempt"] == {"requested": "cost", "effective": "cost"}
            assert report["proposed_ev_windows"] == [] and all(not item["ev_on"] for item in base.car_charging_pending["commands"])
            assert all(report["native_checks"][name]["passed"] and report["native_checks"][name]["peak_import_w"] <= 6000.001 for name in ("nominal", "pv10"))
            if case == "relay_changed":
                _set_entity(base, settings["relay_entity"], "on")
            elif case == "price_changed":
                base.rate_import[base.minutes_now] = 19.1
            executed = execute_car_charging_plan(base)
            if case == "price_changed":
                assert not writes and base.car_charging_execution is None, (case, writes)
                continue
            assert executed[0] == "Charging" and base.car_charging_execution["domestic_only"] is True
            assert all(base.ha_interface.get_state(entity) == "Grid" for entity in sources)
            assert all(float(base.ha_interface.get_state(entity)) == 35 for entity in targets)
            assert publish_car_charging_slot(base) and base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
        assert writes and not any(service.startswith("switch") for service, _ in writes)
        assert car_settings(base)["ev_charging_priority"] == "cost" and "household_economic_fallback" not in car_settings(base)


def test_empty_battery_readiness_keeps_live_safety_checks(base):
    """Domestic preparation needs authority and support but does not control the EV relay."""
    from tests.car_planning_fixtures import car_settings
    from tests.test_car_planning_actual import _set_entity
    from tests.test_infra import reset_rates
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    for fault in ("authority", "relay_on", "support_off", "read_only"):
        inverter, writes, _sources, _targets = _readiness_ev_fixture(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority="now", household_economic_fallback=False)
        base.args["battery_power_readiness"] = {"enabled": True, "auto_ev_now": True}
        base.all_active_keep = {}
        base.soc_kw = inverter.soc_kw = base.reserve
        inverter.soc_percent = 10
        reset_rates(base, 8.1, 0)
        for minute in range(base.minutes_now - 360, base.minutes_now):
            base.rate_import[minute] = 8.1
        if fault == "authority":
            settings.update(apply_verified=False, execution_authorised=False)
        elif fault == "relay_on":
            _set_entity(base, settings["relay_entity"], "on")
        elif fault == "support_off":
            _set_entity(base, settings["grid_charge_support"]["enabled_entity"], "off")
        else:
            base.set_read_only = True
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
            evaluate_car_charging(base, publish=False)
            execute_car_charging_plan(base)
        if fault == "relay_on":
            assert writes and base.car_charging_execution["domestic_only"]
            assert not any(service.startswith("switch") for service, _ in writes)
            continue
        assert not writes, (fault, writes)
        assert base.car_charging_execution is None, (fault, base.car_charging_report)


def test_continuous_targets_keep_ev_prices_and_policy_boundaries(base):
    """Only consolidate declining targets inside a same-price eligible readiness run."""
    from power_readiness import prepare_candidate, continuous_charge_windows

    options, slots, seed = _inputs(base)
    options["ev_charging_priority"] = "cost"
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    original = deepcopy(prepared.native_policy_windows)
    # Use explicit alternating native targets, not a modified SOC drawing.
    windows = ([], [{"start": base.minutes_now + s.start_min, "end": base.minutes_now + s.start_min + s.duration_min, "average": s.import_price} for s in slots[:72]], [base.soc_max * (0.35 if i % 2 == 0 else 0.56) for i in range(72)])
    before = deepcopy(windows)
    joined, evidence = continuous_charge_windows(base, options, prepared, slots, windows)
    assert joined[0] == windows[0] and windows == before
    assert joined[1] == [{"start": windows[1][0]["start"], "end": windows[1][-1]["end"], "average": windows[1][0]["average"]}]
    assert joined[2] == [base.soc_max * 0.56]
    assert evidence["target_changes_after"] < evidence["target_changes_before"]
    assert prepared.native_policy_windows == original
    for priority in ("now", "solar", "asap"):
        joined, proof = continuous_charge_windows(base, {**options, "ev_charging_priority": priority}, prepared, slots, windows)
        assert joined[0] == windows[0] and joined[2] == [base.soc_max * 0.56] and proof["changed"] is True
    # A missing interval, tariff boundary or explicit non-charge mode is not bridged.
    gap_slots = list(slots)
    gap_slots.pop(5)
    unchanged, proof = continuous_charge_windows(base, options, prepared, gap_slots, windows)
    assert unchanged == windows and proof["changed"] is False
    from dataclasses import replace

    priced_slots = [replace(slot, import_price=9.0) if 30 <= i < 72 else slot for i, slot in enumerate(slots)]
    priced_windows = deepcopy(windows)
    for window in priced_windows[1][30:]:
        window["average"] = 9.0
    joined, _ = continuous_charge_windows(base, options, prepared, priced_slots, priced_windows)
    assert len(joined[1]) == 2 and joined[1][0]["average"] == 8.1 and joined[1][1]["average"] == 9.0
    dear_slots = [replace(slot, import_price=10.0) for slot in slots]
    unchanged, proof = continuous_charge_windows(base, options, prepared, dear_slots, windows)
    assert unchanged == windows and not proof["changed"]
    manual = deepcopy(prepared)
    manual.actions[35].battery_mode = "demand"
    manual_windows = deepcopy(windows)
    manual_windows[2][35] = base.soc_max * 0.35
    joined, _ = continuous_charge_windows(base, options, manual, slots, manual_windows)
    boundary = base.minutes_now + slots[35].start_min
    assert not any(w["start"] < boundary < w["end"] for w in joined[1])


def test_continuous_targets_require_real_paired_non_regression(base):
    """A real native replay must remove charge pulses without buying a worse plan."""
    from car_charging_plan import _continuous_charge_alternative, _replay_candidate
    from car_charging_household import _native_adjusted_cost
    from power_readiness import prepare_candidate

    options, slots, seed = _inputs(base)
    options.update(ev_charging_priority="cost")
    base.soc_kw = base.soc_max * 0.45
    prepared = prepare_candidate(base, options, seed, slots, ([], [], []))
    windows = ([], [{"start": base.minutes_now + s.start_min, "end": base.minutes_now + s.start_min + s.duration_min, "average": s.import_price} for s in slots[:72]], [base.soc_max * (0.35 if i % 2 == 0 else 0.56) for i in range(72)])
    prepared.native_policy_windows = deepcopy(windows)
    windows, checks = _replay_candidate(base, options, prepared, slots)
    assert all(check["passed"] for check in checks.values()), checks
    costs = _native_adjusted_cost(base, checks)
    chosen = {
        "result": prepared,
        "slots": slots,
        "windows": windows,
        "checks": checks,
        "options": options,
        "commands": [],
        "sort_costs": costs,
        "economic_comparison": {"status": "native_reference_alternative", "reference_costs": costs, "candidate_costs": costs, "battery_plan_improvement": False},
    }
    alternative, proof = _continuous_charge_alternative(base, chosen)
    assert proof["accepted"] is True, proof
    assert len(alternative["windows"][1]) < len(windows[1])
    assert alternative["result"].actions == prepared.actions
    assert alternative["windows"][0] == windows[0]
    assert all(alternative["sort_costs"][name] <= costs[name] + 0.002 for name in ("nominal", "pv10"))
    assert chosen["windows"] == windows and chosen["checks"] == checks
    for priority in ("now", "asap", "solar"):
        stable, certified = _replay_candidate(base, {**options, "ev_charging_priority": priority}, prepared, slots)
        assert len(stable[1]) < len(windows[1]), priority
        assert stable[0] == windows[0] and prepared.actions == chosen["result"].actions
        assert all(check["passed"] for check in certified.values())
    from car_charging_plan import _replay

    for fault in ("unsafe", "incomplete", "ev_delivery", "expensive"):

        def reject(*args, **kwargs):
            """Alter only one native replay certificate after executing the real forecast."""
            check = _replay(*args, **kwargs)
            if fault == "unsafe":
                check["passed"] = False
            elif fault == "incomplete":
                check["checked_minutes"] -= 5
            elif fault == "ev_delivery":
                check["final_ev_kwh"] += 1
            else:
                check["horizon_energy_cost"] += 1000
            return check

        with patch("car_charging_plan._replay", side_effect=reject):
            rejected, evidence = _continuous_charge_alternative(base, chosen)
        assert rejected is chosen and evidence["accepted"] is False, (fault, evidence)
    strict = deepcopy(chosen)
    strict["economic_comparison"].update(status="componentwise_improvement", reference_battery_mode_switches=0)
    with patch("car_charging_household._joint_cost_improvement", return_value=False) as gate:
        rejected, evidence = _continuous_charge_alternative(base, strict)
    gate.assert_called_once()
    assert rejected is strict and evidence["reason"] == "continuity_material_improvement_lost"


def test_later_peak_comparison_rejects_worse_or_missing_evidence():
    """Neither a smaller global maximum nor an equal peak can hide an aggravated interval."""
    from power_readiness import _later_excess

    reference = {0: (600, 600), 5: (6500, 7000), 10: (7700, 8000), 15: (10, 10)}
    same = {**reference, 0: (5900, 6000), 10: (4000, 4000)}
    assert _later_excess(same, reference, 6000, 0, 5, 15, 20)["minutes_over"] == 5
    for changed in ({0: (6001, 6001)}, {5: (6800, 7000)}, {5: (6400, 7100)}, {10: (math.nan, 7700)}, {15: (7000, 7000)}):
        assert _later_excess({**same, **changed}, reference, 6000, 0, 5, 15, 20) is None
    assert _later_excess(same, {**reference, 5: (6000, 6000)}, 6000, 0, 5, 15, 20) is None
    assert _later_excess(same, reference, 6000, 0, 10, 15, 20) is None
    assert _later_excess(same, reference, 6000, 0, 5, 15, 25) is None


def test_current_cheap_charge_does_not_worsen_later_household_peak(base):
    """Keep the live cheap command, not EV permission or an all-clear for a later overload."""
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease
    from tests.test_car_planning_grid_support import _household_template_fixture
    from tests.test_infra import reset_rates

    inverter, writes = _household_template_fixture(base, minutes=2880, economic_fallback=False)
    reset_rates(base, 8.1, 0)
    base.soc_kw = inverter.soc_kw = base.reserve = base.soc_max * 0.1
    inverter.soc_percent = 10
    base.args["battery_power_readiness"] = {"enabled": True, "target_soc_percent": 35, "maximum_soc_percent": 70, "minimum_cheap_minutes": 360, "cheap_price_ceiling": 10, "daily_energy_margin_kwh": 3}
    base.args["inverter_limit_charge"] = [8192]
    inverter.battery_rate_max_charge = inverter.battery_rate_max_charge_dc = base.battery_rate_max_charge = base.battery_rate_max_charge_dc = 8.192 / 60
    base.rate_import_base_replicated = base.rate_import_replicated = {}
    start = base.minutes_now
    stamp = base.now_utc
    base.load_minutes_step10 = base.load_minutes_step.copy()
    for offset in range(2880):
        cheap = offset < 480 or offset >= 1440
        base.rate_import[start + offset] = base.rate_import_base[start + offset] = 8.1 if cheap else 19.1
        if offset % 5 == 0:
            base.load_minutes_step[offset] = base.load_minutes_step10[offset] = (0.5 if cheap else 3.5) / 12
            base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    base.load_minutes_step10[1155] = 6.7404 / 12
    with patch("car_charging_plan._observation_clock", return_value=stamp), patch("car_charging_execute._clock", return_value=stamp):
        plan = evaluate_car_charging(base, publish=False)
        assert plan["status"] == "candidate", (plan["status"], plan.get("execution_reason"), plan.get("power_readiness_target_attempts"))
        assert plan["native_checks"]["nominal"]["passed"]
        assert not plan["native_checks"]["pv10"]["passed"]
        warning = plan["future_import_warning"]
        assert warning["charge_until"] == start + 480
        assert warning["pv10"]["first_excess"] == start + 1155 and warning["pv10"]["minutes_over"] == 5
        assert warning["pv10"]["charge_peak_w"] <= 6000.000001 and warning["nominal"]["minutes_over"] == 0
        assert all(not cmd["ev_on"] and not cmd["freeze"] and (not cmd["target_soc"] or base.rate_import[cmd["start"]] == 8.1) for cmd in base.car_charging_pending["commands"])
        assert not writes
        base.car_charging_pending["report"]["future_import_warning"]["charge_until"] += 5
        assert execute_car_charging_plan(base)[0] != "Charging" and not writes
        # A fully priced expensive tail needs no invented next cheap start.
        for offset in range(1440, 2880):
            base.rate_import[start + offset] = base.rate_import_base[start + offset] = 19.1
        horizon_plan = evaluate_car_charging(base, publish=False)
        assert horizon_plan["status"] != "candidate" and not horizon_plan.get("future_import_warning")
        base.load_minutes_step10[1155] = 3.5 / 12
        horizon_plan = evaluate_car_charging(base, publish=False)
        assert horizon_plan["status"] == "candidate", horizon_plan.get("execution_reason")
        assert all(check["passed"] for check in horizon_plan["native_checks"].values())
        assert horizon_plan["power_readiness"]["periods"][0]["target_soc_percent"] == 100
        assert not horizon_plan["proposed_ev_windows"]
        base.rate_import_base_replicated[start + 2879] = "copy"
        assert execute_car_charging_plan(base)[0] != "Charging" and not writes
        base.rate_import_base_replicated.clear()
        base.load_minutes_step10[1155] = 6.7404 / 12
        for offset in range(1440, 1920):
            base.rate_import[start + offset] = base.rate_import_base[start + offset] = 8.1
        # A second evening may also overload on Demand. Prove night one alone.
        for offset in range(1920, 2880):
            base.rate_import[start + offset] = base.rate_import_base[start + offset] = 19.1
            if offset % 5 == 0:
                base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 3.5 / 12
        base.load_minutes_step10[2700] = 7.1304 / 12
        isolated = evaluate_car_charging(base, publish=False)
        assert isolated["status"] == "candidate", isolated.get("execution_reason")
        warning = isolated["future_import_warning"]
        assert warning["pv10"]["minutes_over"] == 10 and warning["pv10"]["charge_peak_w"] <= 6000.000001
        assert all(window["end"] <= start + 480 for window in isolated["proposed_charge_windows"])
        assert all(not cmd["ev_on"] and (cmd["start"] < start + 480 or not cmd["target_soc"]) for cmd in base.car_charging_pending["commands"])
        base.load_minutes_step10[0] = 7.5 / 12
        blocked = evaluate_car_charging(base, publish=False)
        assert blocked["status"] != "candidate" and not blocked.get("future_import_warning")
        base.load_minutes_step10[0] = 0.5 / 12
        evaluate_car_charging(base, publish=False)
        assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report.get("execution_reason")
        assert writes and base.car_charging_report["future_import_warning"] == warning
        assert base.get_state_wrapper(entity_id="binary_sensor.combined_test_relay") == "off"
    count = len(writes)
    later = stamp + timedelta(seconds=240)
    with patch("car_charging_plan._observation_clock", return_value=later), patch("car_charging_execute._clock", return_value=later):
        refresh_car_charging_lease(base)
        assert base.car_charging_report["status"] == "applied" and len(writes) == count

    # Two pre-midnight PV10 peaks, with the battery already at reserve.
    inverter, writes = _household_template_fixture(base, minutes=2880, economic_fallback=False)
    reset_rates(base, 8.1, 0)
    start = base.minutes_now
    base.soc_kw = inverter.soc_kw = base.reserve = base.soc_max * 0.1
    inverter.soc_percent = 10
    base.args["battery_power_readiness"] = {"enabled": True, "full_cheap_charge": True, "daily_energy_margin_kwh": 3, "cheap_price_ceiling": 10}
    base.rate_import_base_replicated = base.rate_import_replicated = {}
    for offset in range(2880):
        base.rate_import[start + offset] = base.rate_import_base[start + offset] = 8.1 if 450 <= offset % 1440 < 930 else 19.1
        if offset % 5 == 0:
            base.load_minutes_step[offset] = base.load_minutes_step10[offset] = 1 / 12
            base.pv_forecast_minute_step[offset] = base.pv_forecast_minute10_step[offset] = 0
    base.load_minutes_step10[265] = 0.5034
    base.load_minutes_step10[275] = 0.5004
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch("car_charging_execute._clock", return_value=base.now_utc):
        plan = evaluate_car_charging(base, publish=False)
        assert plan["status"] == "candidate", plan.get("execution_reason")
        assert plan["future_import_warning"]["pv10"]["minutes_over"] == 10
        assert not plan["native_checks"]["pv10"]["passed"] and not plan["proposed_ev_windows"]
        assert execute_car_charging_plan(base)[0] == "Demand" and not writes
        base.load_minutes_step10[450] = 0.5034
        unsafe = evaluate_car_charging(base, publish=False)
        assert unsafe["execution_reason"] == "power_readiness_native_replay_failed" and not unsafe.get("future_import_warning")
        base.load_minutes_step10[450] = 1 / 12
        base.load_minutes_step10[0] = 0.5034
        blocked = evaluate_car_charging(base, publish=False)
        assert blocked["execution_reason"] == "power_readiness_native_replay_failed"
        assert blocked["native_comparison"]["baseline_passed"] is False
        assert execute_car_charging_plan(base)[0] == "Household conflict"
        assert base.car_charging_report["execution_reason"] == "native_baseline_safety_failed"


def run_power_readiness_tests(base):
    """Run service-policy and complete native numerical regressions."""
    test_daily_energy_margin_uses_next_published_cheap_start_and_conservative_net_load(base)
    test_daily_energy_margin_preserves_peak_debt_before_later_solar_recharge(base)
    test_daily_energy_margin_never_invents_a_next_cheap_start_from_gaps_or_copied_rates(base)
    test_daily_energy_margin_accepts_packed_rates_and_checks_both_provenance_maps(base)
    test_daily_margin_native_replay_reports_shared_power_target_shortfall(base)
    test_daily_margin_replay_reports_shortfall_against_a_raised_service_target(base)
    test_daily_margin_capacity_cap_is_not_mistaken_for_achieved_energy(base)
    test_daily_energy_demand_counts_load_below_shared_import_limit(base)
    test_daily_margin_target_can_exceed_peak_readiness_cap(base)
    test_daily_demand_is_independent_of_cheap_peak_support_debt(base)
    test_infeasible_daily_target_reports_shortfall_without_rejecting_safe_candidate(base)
    test_daily_margin_preserves_a_higher_native_charge_target(base)
    test_next_published_cheap_start_requires_a_complete_minimum_window(base)
    test_continuous_targets_keep_ev_prices_and_policy_boundaries(base)
    test_continuous_targets_require_real_paired_non_regression(base)
    test_cheap_peak_cover_rejects_unapproved_targets_and_ev_authority(base)
    test_cheap_only_peak_cover_uses_authorised_cap_without_economic_solver(base)
    test_full_first_night_does_not_exhaust_second_night_retries(base)
    test_later_peak_comparison_rejects_worse_or_missing_evidence()
    test_current_cheap_charge_does_not_worsen_later_household_peak(base)
    test_peak_rescue_uses_a_bounded_precharge_after_cheap_only_replay_fails(base)
    test_peak_precharge_rolling_reschedule(base)
    test_peak_precharge_does_not_spend_daily_margin_above_peak_cap(base)
    test_peak_rescue_keeps_impossible_power_failure_rejected(base)
    test_readiness_does_not_enable_economic_continuation_for_late_peak(base)
    test_readiness_defaults_off_and_rejects_invalid_settings(base)
    test_flat_cheap_weekend_and_holiday_buffer_without_changing_reserve(base)
    test_expensive_flat_or_short_cheap_period_does_not_activate(base)
    test_readiness_continues_near_end_of_long_cheap_period(base)
    test_long_cheap_band_is_not_removed_by_a_brief_even_cheaper_future_dip(base)
    test_real_solver_and_generated_reference_keep_the_same_readiness_service(base)
    test_buffer_is_spendable_for_ten_kw_burst_and_recovers(base)
    test_dynamic_buffer_and_impossible_power_never_hide_import_violation(base)
    test_no_ev_readiness_stages_and_dispatches_without_economic_fallback_or_vehicle_reads(base)
    test_mode_commitment_solar_ev_and_missing_forecast_are_not_overridden(base)
    test_readiness_respects_mode_dwell(base)
    test_readiness_unrepairable_window(base)
    test_readiness_charge_intent_is_retained_above_target_on_the_real_shared_template(base)
    test_domestic_service_revokes_changed_tariff_or_disabled_policy_before_dispatch(base)
    test_ev_waits_when_house_peak_uses_the_available_battery_power(base)
    test_inactive_domestic_readiness_leaves_ordinary_native_control_unchanged(base)
    test_readiness_setting_is_admitted_by_full_ev_configuration(base)
    test_household_readiness_survives_native_memory_cleanup(base)
    test_automatic_now_is_current_band_only_and_restores_requested_priority(base)
    test_full_ev_automatic_now_is_revalidated_before_dispatch(base)
    test_now_with_empty_home_battery_prepares_house_instead_of_deadlocking(base)
    test_now_stages_safe_deferred_ev_from_first_readiness_rejection(base)
    test_now_deferred_ev_requires_household_readiness_opt_in_and_cheap_band(base)
    test_failed_now_and_asap_keep_future_household_readiness(base)
    test_ev_failure_does_not_stage_readiness_without_a_qualifying_cheap_band(base)
    test_failed_cost_candidate_keeps_future_household_readiness(base)
    test_cost_rejection_keeps_the_cheap_household_buffer(base)
    test_empty_battery_readiness_keeps_live_safety_checks(base)
    return False
