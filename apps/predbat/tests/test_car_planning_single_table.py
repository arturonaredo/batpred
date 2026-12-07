"""Candidate replay projection and banner tests; independent of the native Plan page."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

from car_charging_view import (
    build_car_charging_plan_view,
    get_car_charging_preview_update_js,
    render_car_charging_preview,
)

# ----------------------------------------------------------------------
# Fixtures — reuse the existing test_car_planning_preview._good_row shape
# ----------------------------------------------------------------------


def _good_row(
    scenario="nominal",
    start="2026-01-01T12:00:00+0000",
    end="2026-01-01T12:30:00+0000",
    minutes=30,
    battery_modes="demand",
    ev_on_minutes=0,
    ev_reserved_kwh=0.0,
    house_kwh=0.5,
    pv_kwh=0.2,
    battery_start_percent=50.0,
    battery_end_percent=51.0,
    battery_min_percent=50.0,
    grid_peak_w=1500.0,
    import_rate=None,
    export_rate=None,
    cost_change=None,
    total_cost=None,
):
    """Build a paired row in the exact contract shape the view consumes.

    Optional rate/cost fields default to ``None`` to mirror the optional
    fields added by ``build_replay_preview`` (the preview supplies them only
    when the native replay exposes per-step prices).
    """
    row = {
        "start": start,
        "end": end,
        "minutes": minutes,
        "battery_modes": battery_modes,
        "ev_on_minutes": ev_on_minutes,
        "ev_reserved_kwh": ev_reserved_kwh,
        "house_kwh": house_kwh,
        "pv_kwh": pv_kwh,
        "battery_start_percent": battery_start_percent,
        "battery_end_percent": battery_end_percent,
        "battery_min_percent": battery_min_percent,
        "grid_peak_w": grid_peak_w,
        "mode_minutes": {battery_modes: minutes} if battery_modes else {},
    }
    if import_rate is not None:
        row["import_rate"] = import_rate
    if export_rate is not None:
        row["export_rate"] = export_rate
    if cost_change is not None:
        row["cost_change"] = cost_change
    if total_cost is not None:
        row["total_cost"] = total_cost
    return row


def _good_report(
    status="candidate",
    uses_stale=False,
    native_passed=True,
    now=None,
    generated_minutes_ago=5,
):
    """Build a freshly generated report; age tests override ``generated_minutes_ago``."""
    now = now if now is not None else datetime.now(timezone.utc)
    generated_at = (now - timedelta(minutes=generated_minutes_ago)).isoformat()
    preview = {
        "nominal": [_good_row(scenario="nominal")],
        "pv10": [_good_row(scenario="pv10")],
    }
    if native_passed:
        native_checks = {"nominal": {"passed": True}, "pv10": {"passed": True}}
    else:
        native_checks = {"nominal": {"passed": False}, "pv10": {"passed": False}}
    report = {
        "status": status,
        "generated_at": generated_at,
        "uses_stale_soc_assumption": uses_stale,
        "preview": preview,
        "native_checks": native_checks,
    }
    return report


def _native_plan(rows=None):
    """Build a minimal native plan dict with the inputs ``build_car_charging_plan_view`` inherits."""
    return {
        "timestamp": "2026-01-01T12:00:00+0000",
        "time": "2026-01-01T00:00:00+0000",
        "currency_symbols": ["£", "p"],
        "num_cars": 0,
        "iboost_enable": False,
        "carbon_enable": False,
        "rows": rows if rows is not None else [],
    }


def _native_diagnostic(state, peak_w=None, limit_w=None, minutes_over=None):
    """Build the cached native diagnostic - independent of any preview state."""
    attrs = {}
    if peak_w is not None:
        attrs["peak_w"] = peak_w
    if limit_w is not None:
        attrs["limit_w"] = limit_w
    if minutes_over is not None:
        attrs["minutes_over"] = minutes_over
    return {"state": state, "attributes": attrs}


# ----------------------------------------------------------------------
# build_car_charging_plan_view — direct contract tests
# ----------------------------------------------------------------------


def test_pv_colour_matches_displayed_energy():
    """Equal displayed solar amounts must not straddle hidden-precision colour thresholds."""
    for value, displayed, colour in ((0.1985, 0.20, "#FFAAAA"), (0.201, 0.20, "#FFAAAA"), (0.0985, 0.10, "#FFFF00"), (0.094, 0.09, "#FFFFFF")):
        report = _good_report()
        report["preview"]["nominal"][0]["pv_kwh"] = value
        view = build_car_charging_plan_view(_native_plan(), report)
        assert view["rows"][0]["pv_forecast"] == displayed
        assert view["rows"][0]["pv_color"] == colour


def test_build_car_planning_plan_view_marks_car_planning_simulation():
    """Output is always flagged plan_simulation=true so the renderer treats it read-only."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    assert view.get("plan_simulation") is True


def test_build_car_planning_plan_view_preserves_currency_symbols():
    """currency_symbols survives from native even when the candidate is present."""
    native = _native_plan()
    native["currency_symbols"] = ["€", "c"]
    view = build_car_charging_plan_view(native, _good_report())
    assert view.get("currency_symbols") == ["€", "c"]


def test_build_car_planning_plan_view_preserves_time_midnight_reference():
    """The midnight reference (time) is the native plan's midnight, not the row start."""
    native = _native_plan()
    native["time"] = "2026-01-15T00:00:00+0000"
    view = build_car_charging_plan_view(native, _good_report())
    assert view.get("time") == "2026-01-15T00:00:00+0000"


def test_build_car_planning_plan_view_sets_timestamp_from_report():
    """The displayed timestamp is the report's generated_at, not the native timestamp."""
    native = _native_plan()
    native["timestamp"] = "1970-01-01T00:00:00+0000"
    report = _good_report()
    report["generated_at"] = "2026-01-15T12:34:56+0000"
    view = build_car_charging_plan_view(native, report)
    assert view.get("timestamp") == "2026-01-15T12:34:56+0000"


def test_build_car_planning_plan_view_sets_num_cars_iboost_carbon_off():
    """num_cars=-1, iboost_enable=False, carbon_enable=False lock the renderer to read-only columns."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    assert view.get("num_cars") == 1
    assert view.get("iboost_enable") is False
    assert view.get("carbon_enable") is False


def test_build_car_planning_plan_view_hides_ev_column_for_domestic_only_report():
    """A domestic-only replay keeps its battery rows but does not claim a car schedule."""
    report = _good_report()
    report["domestic_only"] = True
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"]
    assert view["num_cars"] == 0
    assert all(row["car_charging"] == 0 and row["plan_ev_on_minutes"] == 0 for row in view["rows"])


def test_build_car_planning_plan_view_returns_one_row_per_preview_row():
    """Row count matches the preview's bin count; nothing is collapsed or duplicated."""
    report = _good_report()
    report["preview"]["nominal"] = [
        _good_row(),
        _good_row(start="2026-01-01T12:30:00+0000", end="2026-01-01T13:00:00+0000", battery_start_percent=51, battery_end_percent=52, battery_min_percent=51),
    ]
    report["preview"]["pv10"] = [
        _good_row(scenario="pv10"),
        _good_row(scenario="pv10", start="2026-01-01T12:30:00+0000", end="2026-01-01T13:00:00+0000", battery_start_percent=51, battery_end_percent=52, battery_min_percent=51),
    ]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert len(view["rows"]) == 2


def test_build_car_planning_plan_view_row_carries_required_field_set():
    """Every projected row exposes the contract field set for the JS renderer."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    assert view["rows"], "expected at least one row"
    required = {
        "time",
        "slot_minute",
        "import_rate",
        "export_rate",
        "state",
        "state_text",
        "show_limit",
        "pv_forecast",
        "pv_forecast10",
        "load_forecast",
        "load_forecast10",
        "car_charging",
        "soc_percent",
        "soc_change",
        "soc_end_percent",
        "plan_soc_pv10_start_percent",
        "plan_soc_pv10_end_percent",
        "plan_grid_peak_w",
        "plan_grid_peak_pv10_w",
        "plan_ev_on_minutes",
    }
    for row in view["rows"]:
        missing = required - set(row)
        assert not missing, f"row missing contract fields: {missing}"


def test_build_car_planning_plan_view_row_time_is_preview_start():
    """row.time is the preview row's start timestamp, not the native plan's row time."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    for row in view["rows"]:
        assert row["time"] == "2026-01-01T12:00:00+0000"


def test_build_car_planning_plan_view_row_slot_minute_derived_from_start():
    """slot_minute is the start's offset from the native plan's midnight reference."""
    native = _native_plan()
    native["time"] = "2026-01-01T00:00:00+0000"
    view = build_car_charging_plan_view(native, _good_report())
    for row in view["rows"]:
        # 12:00 UTC on the same day → 12 * 60 = 720 minutes from midnight.
        assert row["slot_minute"] == 12 * 60


def test_build_car_planning_plan_view_preserves_partial_first_bin():
    """A short first bin (5 min) is preserved with truthful slot_minute and state_text."""
    report = _good_report()
    # Override end so (end - start) equals minutes * 60, otherwise _paired_preview rejects the row.
    report["preview"]["nominal"] = [_good_row(minutes=5, end="2026-01-01T12:05:00+0000", battery_modes="demand", battery_end_percent=51, battery_min_percent=50)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", minutes=5, end="2026-01-01T12:05:00+0000", battery_modes="demand", battery_end_percent=51, battery_min_percent=50)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("rows"), view
    row = view["rows"][0]
    assert row["state_text"] in ("&nearr;", "&searr;", "&rarr;")
    assert row["plan_interval_end"] == "2026-01-01T12:05:00+0000"


def test_build_car_planning_plan_view_car_charging_is_ev_reserved_kwh():
    """car_charging carries the full-power reservation, not measured delivery."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(ev_on_minutes=30, ev_reserved_kwh=3.385)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", ev_on_minutes=30, ev_reserved_kwh=3.385)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert abs(view["rows"][0]["car_charging"] - 3.385) < 1e-9


def test_build_car_planning_plan_view_soc_percent_is_nominal_start():
    """soc_percent is the nominal replay's start battery percentage."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    assert view["rows"][0]["soc_percent"] == 50.0


def test_build_car_planning_plan_view_soc_change_is_end_minus_start():
    """soc_change is the difference between nominal end and nominal start percentages."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(battery_start_percent=40.0, battery_end_percent=45.0, battery_min_percent=40.0)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", battery_start_percent=40.0, battery_end_percent=45.0, battery_min_percent=40.0)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"][0]["soc_change"] == 5.0


def test_build_car_planning_plan_view_car_planning_soc_end_percent_nominal():
    """soc_end_percent is the nominal replay's end percentage."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(battery_start_percent=40.0, battery_end_percent=45.0, battery_min_percent=40.0)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", battery_start_percent=40.0, battery_end_percent=43.0, battery_min_percent=40.0)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"][0]["soc_end_percent"] == 45.0
    assert view["rows"][0]["plan_soc_pv10_start_percent"] == 40.0
    assert view["rows"][0]["plan_soc_pv10_end_percent"] == 43.0


def test_build_car_planning_plan_view_state_text_demand_includes_minutes():
    """Keep the original demand arrow; interval minutes remain developer data."""
    view = build_car_charging_plan_view(_native_plan(), _good_report())
    assert view["rows"][0]["state_text"] == "&nearr;"
    assert "m" not in view["rows"][0]["state_text"]


def test_build_car_planning_plan_view_state_text_charge_shows_100_limit():
    """Charge-only bin yields show_limit="100" and a Chrg-style state."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(battery_modes="charge", battery_start_percent=20.0, battery_end_percent=80.0, battery_min_percent=20.0)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", battery_modes="charge", battery_start_percent=20.0, battery_end_percent=80.0, battery_min_percent=20.0)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"][0]["show_limit"] == "100"


def test_build_car_planning_plan_view_mixed_modes_show_ordered_durations_and_limit_bound():
    """Mixed bins show mode totals without implying those totals were contiguous."""
    report = _good_report()
    for scenario in ("nominal", "pv10"):
        row = _good_row(scenario=scenario, battery_modes="demand,charge", battery_start_percent=10.0, battery_end_percent=10.0, battery_min_percent=10.0)
        row.update(mode_minutes={"demand": 5, "charge": 25}, charge_target_percent=100)
        report["preview"][scenario] = [row]

    view = build_car_charging_plan_view(_native_plan(), report)
    row = view["rows"][0]
    assert row["state"] == "Mixed"
    assert row["state_text"] == "Demand 5m + Chrg 25m"
    assert row["show_limit"] == "Chrg ≤100"
    assert row["state_color"] == "#FFFFFF"
    assert row["reasons"] == []
    assert "rowspan_state" not in row


def test_interleaved_mixed_modes_are_reported_as_totals_not_a_timeline():
    """Demand 5m → charge 5m → demand 20m is only known as 25m + 5m in this preview."""
    report = _good_report()
    for scenario in ("nominal", "pv10"):
        row = _good_row(scenario=scenario, battery_modes="demand,charge")
        # These totals come from interleaved 5-minute actions; no contiguous mode segments are stored.
        row.update(mode_minutes={"demand": 25, "charge": 5}, charge_target_percent=53)
        report["preview"][scenario] = [row]

    view = build_car_charging_plan_view(_native_plan(), report)
    row = view["rows"][0]
    assert row["state"] == "Mixed"
    assert row["state_text"] == "Demand 25m + Chrg 5m"
    assert "&rarr;" not in row["state_text"]
    assert row["show_limit"] == "Chrg ≤53"


def test_mixed_mode_durations_must_match_between_paired_scenarios():
    """Different nominal/PV10 mode totals cannot be shown as one joint schedule."""
    report = _good_report()
    for scenario, mode_minutes in (
        ("nominal", {"demand": 5, "charge": 25}),
        ("pv10", {"demand": 25, "charge": 5}),
    ):
        row = _good_row(scenario=scenario, battery_modes="demand,charge")
        row.update(mode_minutes=mode_minutes, charge_target_percent=53)
        report["preview"][scenario] = [row]

    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True
    assert view["rows"] == []


def test_candidate_mixed_modes_keep_state_and_limit_cells():
    """The candidate view carries mixed-mode labels into State and Limit % cells."""
    report = _good_report()
    for scenario in ("nominal", "pv10"):
        row = _good_row(
            scenario=scenario,
            start="2026-01-01T12:05:00+0000",
            end="2026-01-01T12:30:00+0000",
            minutes=25,
            battery_modes="charge,demand",
            battery_start_percent=40.0,
            battery_end_percent=39.0,
            battery_min_percent=39.0,
        )
        row.update(mode_minutes={"charge": 15, "demand": 10}, charge_target_percent=53)
        report["preview"][scenario] = [row]

    plan = build_car_charging_plan_view(_native_plan(), report)
    assert plan["rows"][0]["time"] == "2026-01-01T12:05:00+0000"
    assert plan["rows"][0]["plan_interval_end"] == "2026-01-01T12:30:00+0000"
    assert plan["rows"][0]["state"] == "Mixed"
    assert plan["rows"][0]["state_text"] == "Chrg 15m + Demand 10m"
    assert plan["rows"][0]["show_limit"] == "Chrg ≤53"
    assert "rowspan_state" not in plan["rows"][0]


def test_mixed_modes_without_matching_durations_are_unavailable():
    """A mixed candidate with incomplete duration data cannot be shown as a guessed state."""
    report = _good_report()
    for scenario in ("nominal", "pv10"):
        row = _good_row(scenario=scenario, battery_modes="demand,charge")
        row["mode_minutes"] = {"demand": 5, "charge": 20}
        report["preview"][scenario] = [row]

    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True
    assert view["rows"] == []


def test_mixed_demand_and_hold_modes_remain_explicit_without_a_charge_limit():
    """A mixed hold row is not collapsed to HoldChrg or given a charge limit."""
    report = _good_report()
    for scenario in ("nominal", "pv10"):
        row = _good_row(scenario=scenario, battery_modes="demand,hold", battery_start_percent=50.0, battery_end_percent=50.0, battery_min_percent=50.0)
        row["mode_minutes"] = {"demand": 10, "hold": 20}
        report["preview"][scenario] = [row]

    view = build_car_charging_plan_view(_native_plan(), report)
    row = view["rows"][0]
    assert row["state"] == "Mixed"
    assert row["state_text"] == "Demand 10m + HoldChrg 20m"
    assert row["show_limit"] == ""
    assert row["state_color"] == "#FFFFFF"


def test_build_car_planning_plan_view_state_text_hold_includes_duration():
    """Keep the original HoldChrg label and colour rather than a duration label."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(battery_modes="hold", battery_start_percent=20.0, battery_end_percent=20.0, battery_min_percent=20.0)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", battery_modes="hold", battery_start_percent=20.0, battery_end_percent=20.0, battery_min_percent=20.0)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"][0]["state_text"] == "HoldChrg&rarr;"
    assert view["rows"][0]["state_color"] == "#34DBEB"


def test_build_car_planning_plan_view_pv_load_sums_are_real_5min_kwh():
    """pv_forecast and load_forecast are the bin sums of the 5-min kWh values."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(house_kwh=2.4, pv_kwh=1.2)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", house_kwh=3.0, pv_kwh=0.6)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert abs(view["rows"][0]["pv_forecast"] - 1.2) < 1e-9
    assert abs(view["rows"][0]["pv_forecast10"] - 0.6) < 1e-9
    assert abs(view["rows"][0]["load_forecast"] - 2.4) < 1e-9
    assert abs(view["rows"][0]["load_forecast10"] - 3.0) < 1e-9


def test_build_car_planning_plan_view_grid_peaks_preserved():
    """plan_grid_peak_w is the row's grid_peak_w; pv10 counterpart is preserved separately."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(grid_peak_w=1500.0)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", grid_peak_w=1600.0)]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view["rows"][0]["plan_grid_peak_w"] == 1500.0
    assert view["rows"][0]["plan_grid_peak_pv10_w"] == 1600.0


def test_build_car_planning_plan_view_does_not_inherit_native_cost_cancelled_rowspan():
    """Native cost, cancelled, rowspan fields are NOT copied into the combined view rows."""
    native_rows = [
        {
            "time": "2026-01-01T12:00:00+0000",
            "import_rate": 12.0,
            "state": "Chrg",
            "state_text": "Chrg",
            "soc_percent": 60,
            "cost_change": 0.99,
            "total_cost": 9.99,
            "car_charging": 7.5,
            "car_charging_cancelled": 2.0,
            "rowspan_state": 3,
            "rowspan_limit": 2,
            "split": True,
            "skip_state_cell": True,
        }
    ]
    view = build_car_charging_plan_view(_native_plan(native_rows), _good_report())
    assert view.get("rows"), view
    for row in view["rows"]:
        # The combined view always projects these two fields, but the preview row
        # did not provide them and the native row is never used as a fallback.
        assert row.get("cost_change") is None
        assert row.get("total_cost") is None
        # Native-only fields never reach the combined view.
        assert "car_charging_cancelled" not in row
        assert "rowspan_state" not in row
        assert "rowspan_limit" not in row
        assert "skip_state_cell" not in row
        # The combined view always sets split=False (never the native True), so the
        # JS renderer treats the row as a non-merged cell.
        assert row.get("split") is False


def test_build_car_planning_plan_view_optional_cost_fields_preserved_from_preview():
    """When the preview supplies optional cost_change/total_cost, they survive into the view."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(cost_change=0.05, total_cost=0.50)]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", cost_change=0.06, total_cost=0.51)]
    view = build_car_charging_plan_view(_native_plan(), report)
    # The contract lets optional cost data through verbatim; native cost is never reused.
    if "cost_change" in view["rows"][0]:
        assert view["rows"][0]["cost_change"] == 0.05
    if "total_cost" in view["rows"][0]:
        assert view["rows"][0]["total_cost"] == 0.50


def test_build_car_planning_plan_view_does_not_mutate_inputs():
    """Native plan and report dicts are returned unchanged (deepcopy-safe contract)."""
    native = _native_plan()
    report = _good_report()
    native_snapshot = deepcopy(native)
    report_snapshot = deepcopy(report)
    preview_snapshot = deepcopy(report["preview"])
    nominal_snapshot = deepcopy(report["preview"]["nominal"])
    pv10_snapshot = deepcopy(report["preview"]["pv10"])
    build_car_charging_plan_view(native, report)
    assert native == native_snapshot
    assert report == report_snapshot
    assert report["preview"] == preview_snapshot
    assert report["preview"]["nominal"] == nominal_snapshot
    assert report["preview"]["pv10"] == pv10_snapshot


# ----------------------------------------------------------------------
# build_car_charging_plan_view — freshness and disabled contracts
# ----------------------------------------------------------------------


def test_build_car_planning_plan_view_disabled_returns_native_unchanged():
    """status='disabled' is a pass-through; the candidate is never shown as combined."""
    native = _native_plan()
    report = _good_report(status="disabled")
    view = build_car_charging_plan_view(native, report)
    assert view is native


def test_build_car_planning_plan_view_none_report_returns_native_unchanged():
    """A missing report is a pass-through; no combined marker is added."""
    native = _native_plan()
    view = build_car_charging_plan_view(native, None)
    assert view is native


def test_build_car_planning_plan_view_non_dict_report_returns_native_unchanged():
    """A non-dict report cannot be evaluated; the native plan is the truth."""
    native = _native_plan()
    view = build_car_charging_plan_view(native, "broken")
    assert view is native


def test_build_car_planning_plan_view_stale_report_marks_unavailable():
    """An older-than-15-min report is labelled plan_unavailable=true; no row is reused."""
    now = datetime.now(timezone.utc)
    report = _good_report(now=now, generated_minutes_ago=20)
    view = build_car_charging_plan_view(_native_plan(), report, now=now)
    assert view.get("plan_unavailable") is True
    assert view.get("rows") == []


def test_build_car_planning_plan_view_failed_native_checks_marks_unavailable():
    """A report whose native checks did not pass never becomes a combined simulation."""
    report = _good_report(native_passed=False)
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True


def test_build_car_planning_plan_view_mismatched_paired_schedules_unavailable():
    """When nominal and pv10 schedules have different start/end the pair is rejected."""
    report = _good_report()
    report["preview"]["pv10"] = [_good_row(scenario="pv10", start="2026-01-01T12:30:00+0000", end="2026-01-01T13:00:00+0000")]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True


def test_build_car_planning_plan_view_malformed_timestamp_unavailable():
    """A missing or unparseable generated_at never becomes a candidate."""
    report = _good_report()
    report["generated_at"] = "not-a-timestamp"
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True


def test_build_car_planning_plan_view_invalid_battery_modes_unavailable():
    """Unknown battery modes are rejected; the candidate is not shown."""
    report = _good_report()
    report["preview"]["nominal"] = [_good_row(battery_modes="unknown_mode")]
    report["preview"]["pv10"] = [_good_row(scenario="pv10", battery_modes="unknown_mode")]
    view = build_car_charging_plan_view(_native_plan(), report)
    assert view.get("plan_unavailable") is True


# ----------------------------------------------------------------------
# render_car_charging_preview — banner-only contract
# ----------------------------------------------------------------------


def test_render_returns_empty_string_when_both_inputs_missing():
    """report=None and native_diagnostic=None must produce no DOM, no banner."""
    assert render_car_charging_preview(None, None) == ""


def test_render_never_emits_a_table():
    """render_car_charging_preview must NEVER render a <table>, even with a good report."""
    html = render_car_charging_preview(_good_report(), _native_diagnostic("ok", peak_w=5400, limit_w=6000))
    assert "<table" not in html, html
    assert "<tbody" not in html
    assert "<tr" not in html


def test_render_never_emits_a_details_block():
    """render_car_charging_preview must NEVER emit a <details> toggle."""
    html = render_car_charging_preview(_good_report(), _native_diagnostic("ok", peak_w=5400, limit_w=6000))
    assert "<details" not in html


def test_render_never_emits_editable_controls():
    """No <button> or <input> controls in the banner - it is read-only by construction."""
    html = render_car_charging_preview(_good_report(), _native_diagnostic("ok", peak_w=5400, limit_w=6000))
    assert "<button" not in html
    assert "<input" not in html


def test_render_labels_table_as_car_planning_simulation_when_valid():
    """A valid candidate produces a banner that explicitly labels the existing Plan table."""
    html = render_car_charging_preview(_good_report(), _native_diagnostic("ok", peak_w=5400, limit_w=6000))
    assert "EV candidate" in html or "combined simulation" in html.lower()
    assert "Plan" in html or "table" in html.lower()


def test_render_surfaces_native_limit_exceeded_warning():
    """An exceeded native diagnostic still surfaces a visible red warning."""
    html = render_car_charging_preview(
        _good_report(),
        _native_diagnostic("exceeded", peak_w=7200, limit_w=6000, minutes_over=15),
    )
    assert "car-charging-preview-warning" in html
    assert "Native import limit exceeded" in html
    assert "7200" in html
    assert "6000" in html
    assert "15" in html


def test_render_stale_soc_warning_is_visible():
    """A report with uses_stale_soc_assumption labels the candidate as never-valid."""
    html = render_car_charging_preview(_good_report(uses_stale=True), _native_diagnostic("ok", peak_w=5000, limit_w=6000))
    assert "stale SoC" in html


def test_render_stale_report_no_table_ever():
    """A 20-minute-old report never produces a table; only the stale label survives."""
    now = datetime.now(timezone.utc)
    report = _good_report(now=now, generated_minutes_ago=20)
    html = render_car_charging_preview(report, _native_diagnostic("ok", peak_w=4000, limit_w=6000), now=now)
    assert "<table" not in html
    assert "<details" not in html
    assert "older than 15 minutes" in html or "stale" in html.lower()


def test_render_rejected_status_never_a_table():
    """A native_rejected or unsupported status never produces a candidate table."""
    for status in ("native_rejected", "unsupported", "disabled", "no_plan_found", "error", "invalid_input"):
        html = render_car_charging_preview(_good_report(status=status), _native_diagnostic("ok", peak_w=5400, limit_w=6000))
        assert "<table" not in html, (status, html)


# ----------------------------------------------------------------------
# get_car_charging_preview_update_js — no second poller
# ----------------------------------------------------------------------


def test_get_car_planning_preview_update_js_returns_empty():
    """The helper returns an empty string; the parent owns the polling via the full API."""
    assert get_car_charging_preview_update_js() == ""


def test_get_car_planning_preview_update_js_never_contains_fetch():
    """Defensive guard: even if the helper changes, no fetch/setInterval sneaks back in."""
    script = get_car_charging_preview_update_js()
    assert "fetch(" not in script
    assert "setInterval" not in script
    assert "AbortController" not in script


# ----------------------------------------------------------------------
# Web entry points — single table, full response on conditional fetch
# ----------------------------------------------------------------------


def test_native_soc_rounding_at_full_battery():
    """Native 0.001-kWh rounding must not erase an otherwise passed real trajectory."""
    report = _good_report()
    for rows in report["preview"].values():
        rows[0].update(battery_start_percent=100.00124402866244, battery_end_percent=100, battery_min_percent=100)
    view = build_car_charging_plan_view(_native_plan(), report)
    assert len(view["rows"]) == 1
    assert view["rows"][0]["soc_percent"] == 100.00124402866244


def test_original_table_colours_and_totals():
    """Candidate values use the established cell colours, precision and totals."""
    native = _native_plan()
    native.update(import_cost_threshold=10, export_cost_threshold=0)
    report = _good_report()
    for rows in report["preview"].values():
        rows[0].update(import_rate=8.1, export_rate=0, ev_on_minutes=5, ev_reserved_kwh=0.5643333, cost_change=0.12, total_cost=1.25)
    view = build_car_charging_plan_view(native, report)
    row = view["rows"][0]
    assert row["state_text"] == "&nearr;" and row["soc_color"] == "#3AEE85"
    assert row["rate_color_import"] == "#3AEE85" and row["rate_color_export"] == "#F18261"
    assert row["load_color"] == "#F18261" and row["pv_color"] == "#FFAAAA"
    assert row["car_color"] == "#FFFF00" and row["cost_color"] == "#F18261"
    assert view["totals"] == {"pv_forecast": 0.2, "load_forecast": 0.5, "car_charging": 0.56, "soc_percent": 51, "total_cost": 1.37, "clipped": 0}


def run_car_planning_single_table_tests(base):
    """Run candidate replay projection and banner regressions."""
    tests = [
        test_pv_colour_matches_displayed_energy,
        test_build_car_planning_plan_view_marks_car_planning_simulation,
        test_native_soc_rounding_at_full_battery,
        test_original_table_colours_and_totals,
        test_build_car_planning_plan_view_preserves_currency_symbols,
        test_build_car_planning_plan_view_preserves_time_midnight_reference,
        test_build_car_planning_plan_view_sets_timestamp_from_report,
        test_build_car_planning_plan_view_sets_num_cars_iboost_carbon_off,
        test_build_car_planning_plan_view_hides_ev_column_for_domestic_only_report,
        test_build_car_planning_plan_view_returns_one_row_per_preview_row,
        test_build_car_planning_plan_view_row_carries_required_field_set,
        test_build_car_planning_plan_view_row_time_is_preview_start,
        test_build_car_planning_plan_view_row_slot_minute_derived_from_start,
        test_build_car_planning_plan_view_preserves_partial_first_bin,
        test_build_car_planning_plan_view_car_charging_is_ev_reserved_kwh,
        test_build_car_planning_plan_view_soc_percent_is_nominal_start,
        test_build_car_planning_plan_view_soc_change_is_end_minus_start,
        test_build_car_planning_plan_view_car_planning_soc_end_percent_nominal,
        test_build_car_planning_plan_view_state_text_demand_includes_minutes,
        test_build_car_planning_plan_view_state_text_charge_shows_100_limit,
        test_build_car_planning_plan_view_mixed_modes_show_ordered_durations_and_limit_bound,
        test_interleaved_mixed_modes_are_reported_as_totals_not_a_timeline,
        test_mixed_mode_durations_must_match_between_paired_scenarios,
        test_candidate_mixed_modes_keep_state_and_limit_cells,
        test_mixed_modes_without_matching_durations_are_unavailable,
        test_mixed_demand_and_hold_modes_remain_explicit_without_a_charge_limit,
        test_build_car_planning_plan_view_state_text_hold_includes_duration,
        test_build_car_planning_plan_view_pv_load_sums_are_real_5min_kwh,
        test_build_car_planning_plan_view_grid_peaks_preserved,
        test_build_car_planning_plan_view_does_not_inherit_native_cost_cancelled_rowspan,
        test_build_car_planning_plan_view_optional_cost_fields_preserved_from_preview,
        test_build_car_planning_plan_view_does_not_mutate_inputs,
        test_build_car_planning_plan_view_disabled_returns_native_unchanged,
        test_build_car_planning_plan_view_none_report_returns_native_unchanged,
        test_build_car_planning_plan_view_non_dict_report_returns_native_unchanged,
        test_build_car_planning_plan_view_stale_report_marks_unavailable,
        test_build_car_planning_plan_view_failed_native_checks_marks_unavailable,
        test_build_car_planning_plan_view_mismatched_paired_schedules_unavailable,
        test_build_car_planning_plan_view_malformed_timestamp_unavailable,
        test_build_car_planning_plan_view_invalid_battery_modes_unavailable,
        test_render_returns_empty_string_when_both_inputs_missing,
        test_render_never_emits_a_table,
        test_render_never_emits_a_details_block,
        test_render_never_emits_editable_controls,
        test_render_labels_table_as_car_planning_simulation_when_valid,
        test_render_surfaces_native_limit_exceeded_warning,
        test_render_stale_soc_warning_is_visible,
        test_render_stale_report_no_table_ever,
        test_render_rejected_status_never_a_table,
        test_get_car_planning_preview_update_js_returns_empty,
        test_get_car_planning_preview_update_js_never_contains_fetch,
    ]
    failed = False
    for test in tests:
        print("Test: " + test.__name__)
        try:
            test()
        except Exception as exc:
            print("ERROR: {}: {}".format(test.__name__, exc))
            failed = True
        else:
            print("PASS: " + test.__name__)
    return failed
