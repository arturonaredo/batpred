"""Standing EV intent through real Storage methods and the native control seams."""

from tests.car_planning_fixtures import car_settings

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from car_charging_consent import grant_manual_consent, revoke_manual_consent
from car_charging_recurring import next_departure, resolve_recurring_session
from tests.test_car_planning_actual import _set_entity as publish_state
from tests.test_car_planning_session import session_inputs


class RecurringStorage:
    """Async Storage contract with detached data, deliberately without a public data dict."""

    def __init__(self):
        """Keep saved records private so only the production contract can persist them."""
        self.records = {}
        self.fail_save = False

    async def load(self, module, filename):
        """Return a detached durable record across fresh runtime instances."""
        assert module == "car_charging" and (filename in ("confirmed_session_guard", "recurring_session", "manual_metered_session", "manual_consent") or filename.startswith(("manual_metered_batch_", "manual_metered_start_")))
        return deepcopy(self.records.get((module, filename)))

    async def load_checked(self, module, filename):
        """Match strict reads; the filesystem integration case separately exercises corruption."""
        return await self.load(module, filename)

    async def save(self, module, filename, data, **kwargs):
        """Require explicit JSON/no-expiry persistence and model rejected writes."""
        assert module == "car_charging" and (filename in ("confirmed_session_guard", "recurring_session", "manual_metered_session", "manual_consent") or filename.startswith(("manual_metered_batch_", "manual_metered_start_")))
        assert kwargs == {"format": "json", "expiry": None}
        if self.fail_save:
            return False
        self.records[(module, filename)] = deepcopy(data)
        return True


def _set_entity(base, entity, state, attributes=None, **kwargs):
    """Keep actual meter publications for the Recorder double as well as the cache."""
    publish_state(base, entity, state, attributes=attributes, **kwargs)
    if entity == "sensor.test_ev_energy" and hasattr(base, "test_meter_history"):
        payload = base.ha_interface.dummy_items[entity]
        base.test_meter_history.append({"entity_id": entity, "state": state, "attributes": deepcopy(attributes or {}), **{key: payload[key].isoformat() for key in ("last_changed", "last_updated")}})


def recurring_inputs(base):
    """Use the actual template fixture with a standing policy, not a renewed confirmation."""
    fixture = session_inputs(base)
    settings = car_settings(base)
    settings.pop("confirmed_session")
    settings.pop("session")
    settings.update(apply_verified=False, execution_authorised=True, ev_charging_priority="asap")
    settings["recurring_session"] = {
        "enabled": True,
        "policy_authorised_at": (base.now_utc - timedelta(minutes=30)).isoformat(),
        "energy_entity": "sensor.test_ev_energy",
        "power_entity": "sensor.test_ev_power",
    }
    energy = settings["recurring_session"]["energy_entity"]
    base.test_meter_history = []
    initial = base.now_utc - timedelta(hours=12)
    _set_entity(base, energy, "100", attributes={"unit_of_measurement": "kWh"}, last_changed=initial, last_updated=initial)

    def recorder(entity, start, end, *, significant_changes_only=True):
        """Return the initial state plus actual fixture updates in the requested interval."""
        if entity != energy:
            return None
        prior = [row for row in base.test_meter_history if datetime.fromisoformat(row["last_updated"]) <= start]
        following = [row for row in base.test_meter_history if start < datetime.fromisoformat(row["last_updated"]) <= end]
        return [prior[-1:] + following]

    base.ha_interface.get_history_window = recorder
    base.args["timezone"] = "UTC"
    base.car_charging_plan_time = [(base.now_utc + timedelta(minutes=30)).astimezone(timezone.utc).strftime("%H:%M:%S")]
    store = RecurringStorage()
    base.components = SimpleNamespace(get_component=lambda name: store if name == "storage" else None)
    return fixture, store


def manual_metered_inputs(base, consent_minutes=60, target_kwh=5):
    """Select the isolated AC-meter route and grant one non-durable operator token."""
    _, store = recurring_inputs(base)
    settings = car_settings(base)
    settings["recurring_session"]["manual_metered"] = True
    base.config_index["car_charging_ac_energy_kwh"]["value"] = target_kwh
    base.car_charging_plan_time = [(base.now_utc + timedelta(minutes=60)).strftime("%H:%M:%S")]
    token = grant_manual_consent(base, consent_minutes, now=base.now_utc)
    return settings, store, token


def manual_metered_idle_history(base, settings, now, include_lease=True):
    """Build clipped idle anchors plus renewed off-lease and breaker witness history."""
    start = (now - timedelta(minutes=20)).replace(microsecond=0)
    old = now - timedelta(hours=2)
    energy = settings["recurring_session"]["energy_entity"]
    power = settings["recurring_session"]["power_entity"]
    relay = settings["relay_entity"]
    voltage, current, fault = "sensor.test_voltage", "sensor.test_current", "binary_sensor.test_fault"
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    settings["breaker_witness"] = {
        "voltage_entity": voltage,
        "current_entity": current,
        "fault_entity": fault,
    }

    def row(entity, state, attributes, changed, updated):
        """Return one detached Recorder row."""
        return {
            "entity_id": entity,
            "state": state,
            "attributes": deepcopy(attributes),
            "last_changed": changed.isoformat(),
            "last_updated": updated.isoformat(),
        }

    histories = {}
    stable = (
        (relay, "off", {}),
        (energy, "1489.85", {"unit_of_measurement": "kWh"}),
        (power, "0", {"unit_of_measurement": "kW"}),
        (current, "0", {"unit_of_measurement": "A"}),
        (fault, "off", {}),
    )
    for entity, state, attributes in stable:
        _set_entity(base, entity, state, attributes=attributes, last_changed=old, last_updated=old)
        histories[entity] = [[row(entity, state, attributes, start, start)]]

    lease_rows = [row(lease, "off", {}, old, start)]
    for index in range(1, 22):
        updated = start + timedelta(seconds=(now - start).total_seconds() * index / 21)
        lease_rows.append(row(lease, "off", {}, old, updated))
    _set_entity(base, lease, "off", last_changed=old, last_updated=now)
    if include_lease:
        histories[lease] = [lease_rows]

    voltage_rows = [row(voltage, "230", {"unit_of_measurement": "V"}, start, start)]
    for index in range(1, 22):
        updated = start + timedelta(seconds=(now - start).total_seconds() * index / 21)
        voltage_rows.append(
            row(
                voltage,
                "231" if index % 2 else "230",
                {"unit_of_measurement": "V"},
                updated,
                updated,
            )
        )
    _set_entity(base, voltage, "231", attributes={"unit_of_measurement": "V"}, last_changed=now, last_updated=now)
    histories[voltage] = [voltage_rows]
    return histories


def test_manual_metered_route_does_not_read_vehicle_soc(base):
    """A fresh consent and AC meter create a session estimate without consulting vehicle SoC."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    settings, store, token = manual_metered_inputs(base)
    original = base.get_state_wrapper

    def no_soc(entity_id=None, *args, **kwargs):
        """Fail if the AC-only route attempts to read a vehicle SoC entity."""
        assert entity_id != settings["soc_entity"], entity_id
        return original(entity_id=entity_id, *args, **kwargs)

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch.object(base, "get_state_wrapper", side_effect=no_soc):
        result = resolve_recurring_session(base, now=base.now_utc)
        report = evaluate_car_charging(base, publish=False)
        execution = execute_car_charging_plan(base)

    assert result["status"] == "ready", result
    assert result["session"]["soc_kwh"] == 0
    assert result["session"]["soc_observed_at"] is None
    assert result["observation"]["ev_soc"] == 0
    assert result["observation"]["ev_soc_is_estimate"] is True
    assert result["observation"]["ev_soc_source"] == "manual_metered_ac_estimate"
    assert result["observation"]["soc_observed_at"] is None
    assert result["observation"]["ev_metered_ac_kwh"] == 0
    assert result["observation"]["ev_ac_target_kwh"] == 5
    assert report["status"] == "candidate", report
    assert report["soc_observed_at"] is None
    assert report["ev_initial_state"]["ev_soc_source"] == "manual_metered_ac_estimate"
    assert report["requested_ev_ac_target_kwh"] == 5
    assert abs(report["planning_ev_target_kwh"] - 5 * base.car_charging_loss) < 1e-8
    assert execution[0] == "Charging", (execution, base.car_charging_report)
    assert base.car_charging_report["status"] == "applied"
    saved = store.records[("car_charging", "manual_metered_session")]
    assert saved["session"]["consent_id"] == token


def test_manual_metered_reconsent_does_not_replace_changed_policy_record(base):
    """A fresh token cannot erase the prior AC ledger when the meter mapping changes."""
    settings, store, _ = manual_metered_inputs(base)
    assert resolve_recurring_session(base, settings, now=base.now_utc)["status"] == "ready"
    key = ("car_charging", "manual_metered_session")
    original = deepcopy(store.records[key])
    original_meter_entity = settings["recurring_session"]["energy_entity"]

    settings["recurring_session"]["energy_entity"] = "sensor.other_ev_energy"
    _set_entity(
        base,
        "sensor.other_ev_energy",
        "250",
        attributes={"unit_of_measurement": "kWh"},
        last_changed=base.now_utc,
        last_updated=base.now_utc,
    )
    revoke_manual_consent(base)
    grant_manual_consent(base, 60, now=base.now_utc)

    blocked = resolve_recurring_session(base, settings, now=base.now_utc)

    assert blocked["status"] == "blocked", blocked
    assert blocked["reason"] == "recurring_policy_changed_requires_reconsent", blocked
    assert store.records[key] == original
    assert not hasattr(base, "_car_charging_manual_consent")

    settings["recurring_session"]["energy_entity"] = original_meter_entity
    replacement_token = grant_manual_consent(base, 60, now=base.now_utc)
    resumed = resolve_recurring_session(base, settings, now=base.now_utc)
    assert resumed["status"] == "ready" and resumed["identity"] != original["session"]["identity"], resumed
    assert store.records[key]["session"]["consent_id"] == replacement_token


def test_manual_metered_accepts_stale_idle_only_with_recorder_corroboration(base):
    """A clipped stale zero is usable only with stable meter/relay and renewed off lease."""
    from unit_test import create_predbat

    settings, store, _ = manual_metered_inputs(base)
    now = base.now_utc
    histories = manual_metered_idle_history(base, settings, now)

    def recorder(entity, since, end, *, significant_changes_only=True):
        """Return the requested real-history-shaped window, including all renewals."""
        assert significant_changes_only is False
        assert since == now - timedelta(minutes=20)
        assert end == now
        return histories.get(entity, [])

    with patch("car_charging_plan._observation_clock", return_value=now), patch.object(base.ha_interface, "get_history_window", side_effect=recorder):
        voltage = histories["sensor.test_voltage"][0]
        for rows in (voltage[:-2], voltage):
            histories["sensor.test_voltage"][0] = rows
            row = rows[-1]
            stamp = datetime.fromisoformat(row["last_updated"])
            _set_entity(base, "sensor.test_voltage", row["state"], attributes=row["attributes"], last_changed=stamp, last_updated=stamp)
            if rows is not voltage:
                waiting = resolve_recurring_session(base, settings)
                assert waiting["status"] == "blocked" and waiting["reason"] == "recurring_voltage_pending", waiting
                assert hasattr(base, "_car_charging_manual_consent") and not store.records
        accepted = resolve_recurring_session(base, settings)

    assert accepted["status"] == "ready", accepted
    assert accepted["observation"]["ev_metered_ac_kwh"] == 0
    assert accepted["observation"]["soc_observed_at"] is None
    saved = store.records[("car_charging", "manual_metered_session")]
    assert saved["session"]["meter_baseline"] == 1489.85
    assert len(histories["sensor.test_voltage"][0]) == 22
    assert len(histories["binary_sensor." + base.prefix + "_car_charging_slot"][0]) == 22

    from car_charging_execute import execution_fingerprint

    with patch("car_charging_recurring.resolve_recurring_session", side_effect=AssertionError("domestic dispatch queried EV telemetry")):
        domestic = execution_fingerprint(base, domestic_only=True)
        assert domestic == execution_fingerprint(base, domestic_only=True)
        with patch.object(base, "reserve", base.reserve + 1):
            assert domestic != execution_fingerprint(base, domestic_only=True)

    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    lagging = deepcopy(histories[lease])
    lagging[0].pop()
    reads = []

    def delayed(entity, *args, **kwargs):
        """Recorder commits the just-published OFF attributes after the first read."""
        if entity == lease:
            reads.append(entity)
            if len(reads) == 1:
                return lagging
        return histories[entity]

    with patch.object(base.ha_interface, "get_history_window", side_effect=delayed), patch("time.sleep"):
        resumed = resolve_recurring_session(base, settings, now=now)
        assert resumed["status"] == "ready" and len(reads) == 2, resumed
        histories[lease] = lagging
        assert resolve_recurring_session(base, settings, now=now)["reason"] == "recurring_measurement_invalid"

    candidate = create_predbat()
    settings, _, _ = manual_metered_inputs(candidate)
    now = candidate.now_utc
    histories = manual_metered_idle_history(candidate, settings, now, include_lease=False)

    def voltage_only_recorder(entity, since, end, *, significant_changes_only=True):
        """Keep voltage/current evidence but omit the independent off-lease renewals."""
        assert significant_changes_only is False
        return histories.get(entity, [])

    with patch("car_charging_plan._observation_clock", return_value=now), patch.object(candidate.ha_interface, "get_history_window", side_effect=voltage_only_recorder):
        rejected = resolve_recurring_session(candidate, settings)

    assert rejected["status"] == "blocked" and rejected["reason"] == "recurring_measurement_invalid", rejected
    assert not hasattr(candidate, "_car_charging_manual_consent")


def test_manual_metered_invalid_observation_clock_revokes_consent(base):
    """A naive observation clock is rejected and cannot leave temporary authority armed."""
    settings, _, _ = manual_metered_inputs(base)
    invalid_clock = base.now_utc.replace(tzinfo=None)

    with patch("car_charging_plan._observation_clock", return_value=invalid_clock):
        blocked = resolve_recurring_session(base, settings)

    assert blocked["status"] == "blocked" and blocked["reason"] == "recurring_clock_invalid", blocked
    assert not hasattr(base, "_car_charging_manual_consent")


def test_manual_metered_now_start_window(base):
    """Do not spend a cold start on a single residual step, even in a partial search."""
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for partial in (False, True):
        local = create_predbat()
        settings, _, _ = manual_metered_inputs(local, target_kwh=3)
        settings.update(ev_charging_priority="now", ev_partial_target_authorised=partial)
        local.import_limit = settings["import_limit_w"] = 6000.0
        _set_entity(local, "number.test_support", "6000")
        # Household demand alone fits. Adding the car in the second step would
        # exceed grid plus battery power, so the first step cannot start a run.
        local.load_minutes_step[5] = local.load_minutes_step10[5] = 9 / 12
        with patch("car_charging_plan._observation_clock", return_value=local.now_utc):
            report = evaluate_car_charging(local, publish=False)
        windows = report.get("proposed_ev_windows", [])
        assert not windows or windows[0]["start"] > local.minutes_now, (partial, windows)
        assert report["status"] in ("candidate", "partial_candidate", "no_plan_found"), report["status"]


def test_manual_metered_now_dispatch_window(base):
    """Reject a late isolated step, but allow a full run and a final fraction."""
    from car_charging_execute import command_fingerprint, execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for target, interrupt in ((3, "before"), (3, "during"), (3, None), (1, None)):
        local = create_predbat()
        settings, _, _ = manual_metered_inputs(local, target_kwh=target)
        settings["ev_charging_priority"] = "now"
        if target == 1:
            local.car_charging_rate = [12.0]
            settings["load_port_limit_w"] = 15000
        with patch("car_charging_plan._observation_clock", return_value=local.now_utc) as clock:
            report = evaluate_car_charging(local, publish=False)
            assert report["status"] == "candidate", report["status"]
            pending = local.car_charging_pending
            commands = pending["commands"]
            assert commands[0]["ev_on"] and commands[1]["ev_on"] == (target == 3)
            if interrupt:
                # Inject the single-slot plan separately from the solver regression.
                commands[1]["ev_on"] = False
                pending["command_fingerprint"] = command_fingerprint(commands)
            if interrupt != "during":
                clock.return_value += timedelta(seconds=12)

            def settle(*args, **kwargs):
                """Spend part of the only step while waiting for the inverter."""
                clock.return_value += timedelta(seconds=1)
                return True

            with patch("inverter_service_control.dispatch_template", side_effect=settle) as adapter:
                execute_car_charging_plan(local)
            if interrupt:
                assert local.car_charging_execution is None and adapter.called == (interrupt == "during")
                assert local.car_charging_report["execution_reason"] == "ev_start_window_too_short"
            else:
                assert adapter.called and local.car_charging_execution["command"]["ev_on"]


def test_manual_metered_now_start_boundary(base):
    """Preserve a compatible domestic handoff and bound it by both departures."""
    from car_charging_execute import CarChargingBlocked, _check_start_window, execute_car_charging_plan
    from car_charging_plan import build_candidate, evaluate_car_charging, needs_now_start_window

    settings, _, _ = manual_metered_inputs(base, target_kwh=3)
    settings["ev_charging_priority"] = "now"
    base.rate_import.update({base.minutes_now + minute: 1 if minute < 5 else 10 for minute in range(base.forecast_minutes)})
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc) as clock:
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
        pending = base.car_charging_pending
        staged = pending["options"]
        first, second = pending["commands"][:2]
        assert first["ev_on"] and second["ev_on"] and first["target_soc"] != second["target_soc"]
        assert needs_now_start_window(base, staged)
        for change in ({"initially_on": True}, {"ev_charging_priority": "asap"}, {"requested_ev_charging_priority": "cost"}, {"house_only": True}):
            assert not needs_now_start_window(base, {**staged, **change})
        assert not build_candidate(base, {**staged, "deadline": 5})[0].actions

        clock.return_value += timedelta(seconds=12)
        shortened = deepcopy(staged)
        shortened["settings"]["session"]["departure"] = (base.now_utc + timedelta(minutes=5)).isoformat()
        for previous, live in ((staged, shortened), (shortened, staged)):
            evidence = {**pending, "options": previous}
            _check_start_window(base, evidence, live, {"state": "on"}, first, clock.return_value)
            try:
                _check_start_window(base, evidence, live, {"state": "off"}, first, clock.return_value)
            except CarChargingBlocked as error:
                assert str(error) == "ev_start_window_too_short"
            else:
                raise AssertionError("A shortened departure cannot cover a fresh start")
        with patch("inverter_service_control.dispatch_template", return_value=True):
            execute_car_charging_plan(base)
        receipt = base.car_charging_execution
        assert receipt["command"] == first
        assert receipt["ev_handoff_until"] == (base.now_utc + timedelta(minutes=5, seconds=30)).isoformat()
        assert receipt["expires_at"] == (clock.return_value + timedelta(minutes=5)).isoformat()


def test_manual_metered_cost_and_now_keep_their_schedule_semantics(base):
    """COST waits for the cheaper slot while NOW requests the current slot regardless of price."""
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    starts = {}
    for priority in ("cost", "now"):
        local = create_predbat()
        manual_metered_inputs(local, target_kwh=1)
        settings = car_settings(local)
        settings["ev_charging_priority"] = priority
        local.car_charging_plan_time = [(local.now_utc + timedelta(minutes=60)).strftime("%H:%M:%S")]
        for offset in range(0, local.forecast_minutes, 5):
            local.rate_import[local.minutes_now + offset] = 90 if offset < 20 else 2
            local.rate_export[local.minutes_now + offset] = 0

        with patch("car_charging_plan._observation_clock", return_value=local.now_utc):
            report = evaluate_car_charging(local, publish=False)

        assert report["status"] == "candidate", (priority, report)
        starts[priority] = report["proposed_ev_windows"][0]["start"]

    assert starts["cost"] > local.minutes_now, starts
    assert starts["now"] == local.minutes_now, starts

    from car_charging_execute import execute_car_charging_plan
    from tests.test_car_planning_combined import _template_inputs

    for priority, short, cheap_start in (("now", False, 60), ("cost", False, 60), ("cost", True, 60), ("cost", True, 0)):
        local = create_predbat()
        with patch("tests.test_car_planning_actual._template_inputs", side_effect=lambda base, pv: _template_inputs(base, minutes=360, pv=pv)):
            settings, _, _ = manual_metered_inputs(local, 480, 22)
        local.car_charging_battery_size = [19.53]
        local.car_charging_limit = [19.53]
        local.car_charging_loss = 0.92
        local.car_charging_rate = [6.77]
        local.car_charging_plan_max_price = [9.0]
        local.soc_kw = local.inverters[0].soc_kw = local.soc_max * 0.90
        local.inverters[0].soc_percent = 90
        local.car_charging_plan_time = [(local.now_utc + timedelta(minutes=150 if short else 340)).strftime("%H:%M:%S")]
        settings["ev_charging_priority"] = priority
        local.import_limit = settings["import_limit_w"] = 6000.0
        _set_entity(local, "number.test_support", "6000")
        for offset in range(360):
            local.rate_import[local.minutes_now + offset] = 19.1 if offset < 60 else 8.1
        from car_charging_execute import _price_deadline

        opts = {"manual_metered": True, "ev_charging_priority": priority}
        edge = local.midnight_utc + timedelta(minutes=local.minutes_now + 60)
        local.rate_import[local.minutes_now + 62] = 19.1
        assert _price_deadline(local, opts, edge, edge + timedelta(minutes=5)) == edge + timedelta(minutes=2 if priority == "cost" else 5)
        local.rate_import[local.minutes_now + 62] = 8.1
        assert _price_deadline(local, opts, local.now_utc, edge) == (local.now_utc if priority == "cost" else edge)
        old = local.now_utc - timedelta(days=5)
        _set_entity(local, settings["connection_entity"], "disconnected", last_changed=old, last_updated=old, attributes={"retrievalstatus": "VALID"})
        histories = manual_metered_idle_history(local, settings, local.now_utc)
        with patch("car_charging_plan._observation_clock", return_value=local.now_utc), patch.object(local.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: histories.get(entity, [])):
            if priority == "cost":
                local.low_rates = []
                assert evaluate_car_charging(local, publish=False)["status"] == "economic_rejected"
            if not cheap_start:
                for minute in range(local.minutes_now, local.minutes_now + 60):
                    local.rate_import[minute] = 8.1
            local.low_rates = [{"start": local.minutes_now + cheap_start, "end": local.minutes_now + 360, "average": 8.1}]
            if short:
                settings["ev_partial_target_authorised"] = False
                assert not evaluate_car_charging(local, publish=False).get("proposed_ev_windows")
                settings["ev_partial_target_authorised"] = True
            if priority == "cost":
                local.car_charging_plan_max_price = [8.0]
                refused = evaluate_car_charging(local, publish=False)
                assert not refused.get("proposed_ev_windows"), refused
                local.car_charging_plan_max_price = [9.0]
            report = evaluate_car_charging(local, publish=False)
            assert report["status"] == ("partial_candidate" if short else "candidate"), report
            if short:
                assert report["economic_comparison"]["accepted"] and report["ev_target_shortfall_kwh"] > 0
                assert report["requested_ev_target_kwh"] == 22 * 0.92
                assert report["proposed_ev_windows"][-1]["end"] <= local.minutes_now + 150
            assert report["requested_ev_ac_target_kwh"] == 22
            assert set(report["native_checks"]) == {"nominal", "pv10"}
            assert all(check["passed"] and check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())
            start = report["proposed_ev_windows"][0]["start"]
            assert start == local.minutes_now if priority == "now" or not cheap_start else start >= local.minutes_now + 60
            lease = "binary_sensor." + local.prefix + "_car_charging_slot"
            dashboard = local.dashboard_item

            def publish(entity, state, attributes):
                """Mirror ON publications back into HA without changing the state edge on renewal."""
                old = local.ha_interface.dummy_items[lease].copy()
                dashboard(entity, state=state, attributes=attributes)
                if entity == lease and state == "on":
                    stamp = datetime.fromisoformat(attributes["valid_from"]) + timedelta(milliseconds=40)
                    changed = stamp if old["state"] == "off" else old["last_changed"]
                    _set_entity(local, entity, state, attributes=attributes, last_changed=changed, last_updated=stamp)

            with patch.object(local, "dashboard_item", side_effect=publish):
                execute_car_charging_plan(local)
            assert local.car_charging_report["status"] == "applied", local.car_charging_report
            assert bool(local.car_charging_slots[0]) == (priority == "now" or not cheap_start)
            if local.car_charging_slots[0]:
                from car_charging_execute import refresh_car_charging_lease

                slot = local.car_charging_slots[0][0]
                assert 0 < slot["end"] - slot["start"] <= 0.5, slot
                origin = local.now_utc
                cutoff = origin + timedelta(seconds=30)
                _breaker_event(local, settings["relay_entity"], "on", origin + timedelta(milliseconds=415))
                with patch.object(local, "dashboard_item", side_effect=publish), patch("car_charging_plan._observation_clock", return_value=origin + timedelta(seconds=1.7)):
                    refresh_car_charging_lease(local)
                assert local.dashboard_values[lease]["state"] == "on", local.car_charging_report.get("execution_reason")
                assert local.dashboard_values[lease]["attributes"]["valid_until"] == cutoff.isoformat()
                if priority == "now":
                    _breaker_event(local, settings["breaker_witness"]["current_entity"], "0.037", origin + timedelta(seconds=2.68))
                    _breaker_event(local, settings["recurring_session"]["power_entity"], "0.003", origin + timedelta(seconds=2.69))
                    with patch.object(local, "dashboard_item", side_effect=publish), patch.object(local.ha_interface, "api_call", create=True) as api:
                        for elapsed in range(15, 316, 15):
                            tick = origin + timedelta(seconds=elapsed)
                            last_report = origin + timedelta(seconds=4 + (elapsed - 4) // 35 * 35)
                            api.return_value = _breaker_reports(local, settings, last_report)
                            with patch("car_charging_plan._observation_clock", return_value=tick):
                                refresh_car_charging_lease(local)
                            assert local.dashboard_values[lease]["state"] == "on", (elapsed, local.car_charging_report.get("execution_reason"))
                            expires = datetime.fromisoformat(local.dashboard_values[lease]["attributes"]["valid_until"])
                            assert expires > max(cutoff, tick)
                            if elapsed > 185:
                                assert expires <= last_report + timedelta(seconds=60)
                        api.return_value = None
                        with patch("car_charging_plan._observation_clock", return_value=tick + timedelta(seconds=15)):
                            refresh_car_charging_lease(local)
                        assert local.dashboard_values[lease]["state"] == "off" and not local.car_charging_slots[0]
                else:
                    with patch("car_charging_plan._observation_clock", return_value=cutoff):
                        refresh_car_charging_lease(local)
                    assert local.dashboard_values[lease]["state"] == "off" and not local.car_charging_slots[0]
            assert local.car_charging_battery_size == local.car_charging_limit == [19.53]


def test_manual_metered_consent_revocation_hands_back_without_soc(base):
    """Missing manual consent withdraws EV authority and preserves the independent household route."""
    from car_charging_plan import evaluate_car_charging

    settings, _, _ = manual_metered_inputs(base)
    revoke_manual_consent(base)
    original = base.get_state_wrapper

    def no_soc(entity_id=None, *args, **kwargs):
        """Fail if household handback consults the vehicle SoC entity."""
        assert entity_id != settings["soc_entity"], entity_id
        return original(entity_id=entity_id, *args, **kwargs)

    with patch("car_charging_plan._observation_clock", return_value=base.now_utc), patch.object(base, "get_state_wrapper", side_effect=no_soc):
        report = evaluate_car_charging(base, publish=False)

    assert report["status"] == "household_fallback", report
    assert report["execution_reason"] == "recurring_consent_missing", report
    assert report["ev_soc_not_required"] is True, report
    assert base.car_charging_pending is None


def test_manual_metered_allows_only_stale_connection_override(base):
    """Manual consent may override an old disconnected value, never a fresh disconnect."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    settings, _, _ = manual_metered_inputs(base)
    old = base.now_utc - timedelta(hours=12)
    _set_entity(base, settings["connection_entity"], "disconnected", last_changed=old, last_updated=old, attributes={"retrievalstatus": "VALID"})
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate", report
        assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report

    settings, _, _ = manual_metered_inputs(base)
    fresh = base.now_utc - timedelta(seconds=10)
    _set_entity(base, settings["connection_entity"], "disconnected", last_changed=fresh, last_updated=fresh, attributes={"retrievalstatus": "VALID"})
    result = resolve_recurring_session(base, now=base.now_utc)
    assert result["status"] == "blocked" and result["reason"] == "connection_not_confirmed", result
    assert not hasattr(base, "_car_charging_manual_consent")


def test_manual_metered_revokes_for_permission_fault_and_meter_reset(base):
    """Permission loss, configured telemetry fault or counter reversal revoke the same token."""
    for fault in ("permission", "quality", "meter_reset", "invalid_power", "invalid_energy_unit", "stale_power"):
        settings, _, _ = manual_metered_inputs(base)
        if fault == "permission":
            _set_entity(base, settings["permission_entity"], "off")
        elif fault == "quality":
            _set_entity(base, settings["connection_entity"], "connected", attributes={"retrievalstatus": "INVALID"})
        elif fault == "meter_reset":
            assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
            _set_entity(base, "sensor.test_ev_energy", "99", attributes={"unit_of_measurement": "kWh"})
        elif fault == "invalid_energy_unit":
            _set_entity(base, "sensor.test_ev_energy", "100", attributes={"unit_of_measurement": "J"})
        elif fault == "stale_power":
            old = base.now_utc - timedelta(hours=1)
            _set_entity(base, "sensor.test_ev_power", "0", attributes={"unit_of_measurement": "kW"}, last_changed=old, last_updated=old)
        else:
            _set_entity(base, "sensor.test_ev_power", "NaN", attributes={"unit_of_measurement": "kW"})

        result = resolve_recurring_session(base, now=base.now_utc)
        assert result["status"] == "blocked", (fault, result)
        assert not hasattr(base, "_car_charging_manual_consent"), fault


def test_manual_metered_restart_expiry_and_stall_notification(base):
    """Persistent grants roll the deadline, not the budget; legacy grants still expire."""
    from car_charging_consent import current_manual_consent

    settings, store, token = manual_metered_inputs(base, consent_minutes=None)
    start = base.now_utc
    first = resolve_recurring_session(base, settings, now=start)
    assert first["status"] == "ready", first
    later = start + timedelta(days=2)
    _set_entity(base, "sensor.test_ev_power", "0", attributes={"unit_of_measurement": "kW"}, last_changed=later, last_updated=later)
    rolled = resolve_recurring_session(base, settings, now=later)
    assert rolled["status"] == "ready" and rolled["identity"] == first["identity"] and rolled["ready_at"] != first["ready_at"], rolled
    assert current_manual_consent(base, later)["id"] == token
    settings["soc_entity_unit"] = "%"
    settings["soc_observed_at_entity"] = "sensor.test_soc_time"
    _set_entity(base, settings["soc_entity"], "100", attributes={"retrievalstatus": "VALID"}, last_changed=later, last_updated=later)
    _set_entity(base, "sensor.test_soc_time", start.isoformat(), last_changed=later, last_updated=later)
    assert resolve_recurring_session(base, settings, now=later)["status"] == "ready"
    _set_entity(base, "sensor.test_soc_time", later.isoformat(), last_changed=later, last_updated=later)
    assert resolve_recurring_session(base, settings, now=later)["reason"] == "recurring_target_met"
    assert current_manual_consent(base, later) is None

    settings, _, token = manual_metered_inputs(base, consent_minutes=None)
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    settings["connection_observed_at_entity"] = "sensor.test_connection_time"
    _set_entity(base, settings["connection_entity"], "disconnected", last_changed=start, last_updated=start, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, "sensor.test_connection_time", start.isoformat(), last_changed=start, last_updated=start)
    assert resolve_recurring_session(base, settings, now=start)["status"] == "blocked"
    assert current_manual_consent(base, start)["id"] == token
    _set_entity(base, "sensor.test_connection_time", later.isoformat(), last_changed=later, last_updated=later)
    assert resolve_recurring_session(base, settings, now=later)["reason"] == "connection_not_confirmed"
    assert current_manual_consent(base, later) is None

    _, store, _ = manual_metered_inputs(base, consent_minutes=5)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    expired = resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=5))
    assert expired["status"] == "blocked" and expired["reason"] == "recurring_consent_missing", expired
    assert not hasattr(base, "_car_charging_manual_consent")

    manual_metered_inputs(base, consent_minutes=60)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    revoke_manual_consent(base)
    restarted = resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=1))
    assert restarted["status"] == "blocked" and restarted["reason"] == "recurring_consent_missing", restarted

    settings, _, _ = manual_metered_inputs(base, consent_minutes=60)
    start = base.now_utc
    assert resolve_recurring_session(base, now=start)["status"] == "ready"
    _set_entity(base, settings["relay_entity"], "on", last_changed=start)
    later = start + timedelta(seconds=601)
    _set_entity(base, "sensor.test_ev_power", "0", last_updated=later, last_changed=later, attributes={"unit_of_measurement": "kW"})
    notices = []

    async def notify(message):
        """Capture the user-facing stop notice without external notification I/O."""
        notices.append(message)

    base.async_call_notify = notify
    stopped = resolve_recurring_session(base, now=later)
    assert stopped["status"] == "blocked" and stopped["reason"] == "recurring_meter_stopped", stopped
    assert len(notices) == 1 and "no AC energy delivery" in notices[0]
    assert not hasattr(base, "_car_charging_manual_consent")
    assert resolve_recurring_session(base, now=later + timedelta(minutes=1))["reason"] == "recurring_consent_missing"
    assert len(notices) == 1


def test_persistent_manual_metered_session_plans_past_scheduled_departure(base):
    """A permanent manual grant plans past departure but stops at an expensive COST minute."""
    from car_charging_execute import execution_fingerprint
    from car_charging_recurring import next_departure
    from car_charging_plan import evaluate_car_charging
    from tests.test_car_planning_combined import _template_inputs
    from unit_test import create_predbat

    local = create_predbat()
    with patch("tests.test_car_planning_actual._template_inputs", side_effect=lambda pred, pv: _template_inputs(pred, minutes=360, pv=pv)):
        settings, store, _ = manual_metered_inputs(local, consent_minutes=None, target_kwh=22)
    start = local.now_utc
    local.car_charging_plan_time = [(start + timedelta(minutes=30)).strftime("%H:%M:%S")]
    expected_departure = next_departure(local, start)
    local.car_charging_rate = [6.77]
    local.car_charging_loss = 0.92
    local.car_charging_plan_max_price = [9.0]
    local.soc_kw = local.inverters[0].soc_kw = local.soc_max * 0.90
    local.inverters[0].soc_percent = 90
    settings["import_limit_w"] = local.import_limit = 6000.0
    _set_entity(local, "number.test_support", "6000")
    for offset in range(360):
        local.rate_import[local.minutes_now + offset] = 8.1 if offset < 200 else 19.1
        local.rate_export[local.minutes_now + offset] = 0
    local.low_rates = [{"start": local.minutes_now, "end": local.minutes_now + 360, "average": 8.1}]
    histories = manual_metered_idle_history(local, settings, start)

    with patch("car_charging_plan._observation_clock", return_value=start), patch.object(local.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: histories.get(entity, [])):
        report = evaluate_car_charging(local, publish=False)

    assert report["status"] in ("candidate", "partial_candidate"), report
    expected_horizon = start + timedelta(minutes=local.forecast_minutes)
    assert expected_horizon > expected_departure
    assert report["proposed_ev_windows"], report
    assert report["proposed_ev_windows"][-1]["end"] > local.minutes_now + 30
    assert report["proposed_ev_windows"][-1]["end"] <= local.minutes_now + 200
    assert all(check["passed"] and check["peak_import_w"] <= 6000.01 for check in report["native_checks"].values())
    assert report["requested_ev_ac_target_kwh"] == 22
    assert store.records[("car_charging", "manual_metered_session")]["session"]["departure"] == expected_departure.isoformat()

    # Advancing the five-minute forecast clock must not invalidate an unchanged
    # grant. A different ready time, grant or forecast length must still do so.
    for priority in ("now", "cost"):
        local = create_predbat()
        settings, _, _ = manual_metered_inputs(local, consent_minutes=None)
        settings["ev_charging_priority"] = priority
        with patch("car_charging_plan._observation_clock", side_effect=lambda: local.now_utc):
            original = execution_fingerprint(local)
            local.now_utc += timedelta(minutes=5)
            _set_entity(local, settings["recurring_session"]["power_entity"], "0", attributes={"unit_of_measurement": "kW"}, last_changed=local.now_utc, last_updated=local.now_utc)
            assert resolve_recurring_session(local)["status"] == "ready"
            assert execution_fingerprint(local) == original, priority
            with patch.object(local, "car_charging_plan_time", ["01:23:00"]):
                assert execution_fingerprint(local) != original
            with patch.object(local, "forecast_minutes", local.forecast_minutes + 5):
                assert execution_fingerprint(local) != original
            grant_manual_consent(local, None, now=local.now_utc)
            assert execution_fingerprint(local) != original


def test_manual_metered_ac_target_default_boundaries_and_completion(base):
    """The AC target defaults to 22 kWh, accepts 1 kWh, and stops on measured AC delivery."""
    settings, store, _ = manual_metered_inputs(base, target_kwh=1)
    start = base.now_utc
    first = resolve_recurring_session(base, now=start)
    assert first["status"] == "ready" and first["observation"]["ev_ac_target_kwh"] == 1, first

    relay_on = start + timedelta(minutes=1)
    delivered_at = start + timedelta(minutes=10)
    _set_entity(base, settings["relay_entity"], "on", last_changed=relay_on, last_updated=relay_on)
    _set_entity(base, settings["recurring_session"]["power_entity"], "6.77", attributes={"unit_of_measurement": "kW"}, last_changed=delivered_at, last_updated=delivered_at)
    _breaker_event(base, settings["recurring_session"]["energy_entity"], "101", delivered_at)
    completed = resolve_recurring_session(base, now=delivered_at)
    assert completed["status"] == "ready" and completed["observation"]["session_complete"] is True, completed
    assert completed["observation"]["ev_metered_ac_kwh"] == 1
    assert not hasattr(base, "_car_charging_manual_consent")
    saved = store.records[("car_charging", "manual_metered_session")]
    assert saved["active"] is False and saved["invalid"] == "recurring_target_met"
    assert resolve_recurring_session(base, now=delivered_at + timedelta(minutes=1))["reason"] == "recurring_consent_missing"

    settings, _, _ = manual_metered_inputs(base, target_kwh=22)
    base.car_charging_battery_size = [19.53]
    base.car_charging_limit = [19.53]
    base.car_charging_loss = 0.92
    default_target = resolve_recurring_session(base, now=start)
    assert default_target["status"] == "ready" and default_target["observation"]["ev_ac_target_kwh"] == 22, default_target
    from car_charging_plan import _options

    with patch("car_charging_plan._observation_clock", return_value=start):
        assert abs(_options(base)["ev_target_kwh"] - 20.24) < 1e-6
    assert base.car_charging_battery_size == base.car_charging_limit == [19.53]
    base.config_index["car_charging_ac_energy_kwh"]["value"] = 4
    assert resolve_recurring_session(base, now=start)["status"] == "blocked"
    grant_manual_consent(base, 60, now=start)
    assert resolve_recurring_session(base, now=start)["observation"]["ev_ac_target_kwh"] == 4


def test_manual_metered_staged_lease_dies_with_consent(base):
    """Execution cannot renew a staged EV command after the one-session token is revoked."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    manual_metered_inputs(base, consent_minutes=45, target_kwh=1)
    assert datetime.fromisoformat(resolve_recurring_session(base, now=base.now_utc)["session"]["departure"]) == base.now_utc + timedelta(minutes=45)
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate", report
        revoke_manual_consent(base)
        grant_manual_consent(base, 45, now=base.now_utc)
        result = execute_car_charging_plan(base)

    assert result is None or result[0] != "Charging", (result, base.car_charging_report)
    assert base.car_charging_execution is None


def test_recurring_native_ready_and_dst(base):
    """Daily deadlines use the chosen native clock and real 23/25-hour calendar days."""
    recurring_inputs(base)
    base.args["timezone"] = "Europe/Madrid"
    base.car_charging_plan_time = ["07:30:00"]
    zone = ZoneInfo("Europe/Madrid")
    for date, hours in (("2026-03-28T07:30:00+01:00", 23), ("2026-10-24T07:30:00+02:00", 25)):
        now = datetime.fromisoformat(date)
        deadline = next_departure(base, now)
        assert (deadline - now.astimezone(timezone.utc)).total_seconds() == hours * 3600
        assert deadline.astimezone(zone).strftime("%H:%M:%S") == "07:30:00"
    base.car_charging_plan_time = ["08:15:00"]
    assert next_departure(base, now).astimezone(zone).strftime("%H:%M:%S") == "08:15:00"


def test_recurring_stored_baseline_and_real_timestamps(base):
    """An idle old energy timestamp is valid; timestamps and user config remain untouched."""
    (_, writes, _, _), store = recurring_inputs(base)
    before = deepcopy(base.args)
    entities = deepcopy(base.ha_interface.dummy_items)
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    assert first["observation"]["ev_soc_is_estimate"]
    assert first["observation"]["soc_observation_age_minutes"] == 720
    assert "operator_confirmed_at" not in first["observation"]
    assert base.args == before and base.ha_interface.dummy_items == entities and not writes
    saved = store.records[("car_charging", "recurring_session")]["session"]
    assert saved["meter_baseline"] == 100
    later = base.now_utc + timedelta(minutes=20)
    _set_entity(base, "sensor.test_ev_energy", "101", last_updated=later, last_changed=later, attributes={"unit_of_measurement": "kWh"})
    value = resolve_recurring_session(base, now=later)
    assert value["identity"] == first["identity"] and abs(value["observation"]["ev_soc"] - base.car_charging_loss) < 1e-9, value
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100


def test_recurring_absence_and_reconnection(base):
    """Every absent entry point avoids SOC/meter and a real return needs no operator edit."""
    recurring_inputs(base)
    settings = car_settings(base)
    sink = cache_sink()
    entity = settings["connection_entity"]
    old = cache_event(sink, entity, "connected", base.now_utc - timedelta(hours=1))
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready"
    later = base.now_utc + timedelta(minutes=1)
    old = cache_event(sink, entity, "disconnected", later, old)
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    getter = base.get_state_wrapper

    def guard(*args, **kwargs):
        """Make a forbidden unavailable-vehicle energy read a hard assertion."""
        entity = kwargs.get("entity_id", args[0] if args else None)
        assert entity not in (settings["soc_entity"], "sensor.test_ev_energy", "sensor.test_ev_power"), entity
        return getter(*args, **kwargs)

    with patch.object(base, "get_state_wrapper", side_effect=guard):
        assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "connection_not_confirmed"
    later = base.now_utc + timedelta(minutes=2)
    cache_event(sink, entity, "connected", later, old)
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    second = resolve_recurring_session(base, now=later)
    assert second["status"] == "ready" and second["identity"] != first["identity"], second
    assert settings["recurring_session"]["policy_authorised_at"] == first["observation"]["policy_authorised_at"]


def test_recurring_counter_failure_survives_restart_and_rollover(base):
    """Neither restart, clock advancement nor plausible-looking data erases a contradiction."""
    _, store = recurring_inputs(base)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    _set_entity(base, "sensor.test_ev_energy", "99", attributes={"unit_of_measurement": "kWh"})
    value = resolve_recurring_session(base, now=base.now_utc)
    assert value["reason"] == "recurring_meter_contradiction", value
    _set_entity(base, "sensor.test_ev_energy", "100", attributes={"unit_of_measurement": "kWh"})
    restored = RecurringStorage()
    restored.records = deepcopy(store.records)
    base.components = SimpleNamespace(get_component=lambda name: restored)
    for hours in (1, 25, 49):
        assert resolve_recurring_session(base, now=base.now_utc + timedelta(hours=hours))["reason"] == "recurring_meter_contradiction"


def test_recurring_meter_epoch_survives_restart(base):
    """Only energy from the original meter cycle may advance a resumed session's estimate."""
    (_, writes, _, _), store = recurring_inputs(base)
    key = ("car_charging", "recurring_session")
    entity = "sensor.test_ev_energy"
    now = base.now_utc
    old = (now - timedelta(days=1)).isoformat()
    later = now + timedelta(minutes=10)
    reset = (later - timedelta(minutes=1)).isoformat()

    def publish(total, marker, at):
        """Publish cached meter metadata without sending a command."""
        attrs = {"unit_of_measurement": "kWh"}
        if marker is not None:
            attrs["last_reset"] = marker
        _set_entity(base, entity, total, attributes=attrs, last_changed=at, last_updated=at)

    for baseline, current, total, allowed in (
        (old, reset, "100", False),
        (old, reset, "100.25", False),
        (old, None, "100.25", False),
        (None, reset, "100.25", False),
        (old, "unknown", "100", False),
        (old, (later + timedelta(minutes=1)).isoformat(), "100", False),
        (old, datetime.fromisoformat(old).astimezone(ZoneInfo("Europe/Madrid")).isoformat(), "100.25", True),
        (None, None, "100.25", True),
    ):
        store.records.clear()
        base.components = SimpleNamespace(get_component=lambda name: store)
        base.test_meter_history.clear()
        publish("100", baseline, now)
        first = resolve_recurring_session(base, now=now)
        assert first["status"] == "ready", first
        restored = RecurringStorage()
        restored.records = deepcopy(store.records)
        base.components = SimpleNamespace(get_component=lambda name: restored)
        publish(total, current, later)
        result = resolve_recurring_session(base, now=later)
        if allowed:
            assert result["identity"] == first["identity"] and result["observation"]["ev_metered_ac_kwh"] == 0.25
        else:
            assert result.get("reason") == "recurring_meter_contradiction", (baseline, current, total, result["status"])
            assert restored.records[key]["session"] == store.records[key]["session"]
            publish("100", baseline, later)
            assert resolve_recurring_session(base, now=later + timedelta(days=1)).get("reason") == "recurring_meter_contradiction"
        assert not writes


def test_recurring_unmarked_counter_requires_interval_evidence(base):
    """A later plausible total cannot hide a recorded reset between two accepted meter samples."""
    (_, writes, _, _), store = recurring_inputs(base)
    key = ("car_charging", "recurring_session")
    entity = "sensor.test_ev_energy"
    start = base.now_utc + timedelta(minutes=5)
    middle, end = (start + timedelta(minutes=m) for m in (5, 10))
    units = {"unit_of_measurement": "kWh"}

    def row(at, value):
        """Create a real-shaped Recorder publication."""
        return {"entity_id": entity, "state": value, "attributes": units, "last_updated": at.isoformat(), "last_changed": at.isoformat()}

    for intermediate, expected in (("0", "recurring_meter_contradiction"), ("unavailable", "recurring_meter_cycle_unproven"), ("0.45", None), (None, "recurring_meter_cycle_unproven")):
        store.records.clear()
        base.components = SimpleNamespace(get_component=lambda name: store)
        earlier = start - timedelta(minutes=5)
        _set_entity(base, entity, "0", attributes=units, last_changed=earlier, last_updated=earlier)
        assert resolve_recurring_session(base, now=earlier)["status"] == "ready"
        _set_entity(base, entity, "0.4", attributes=units, last_changed=start, last_updated=start)
        with patch.object(base.ha_interface, "get_history_window", return_value=[[row(earlier, "0"), row(start, "0.4")]]):
            first = resolve_recurring_session(base, now=start + timedelta(minutes=1))
        assert first["status"] == "ready", first
        before = deepcopy(store.records[key])
        restored = RecurringStorage()
        restored.records = deepcopy(store.records)
        base.components = SimpleNamespace(get_component=lambda name: restored)
        _set_entity(base, entity, "0.5", attributes=units, last_changed=end, last_updated=end)
        rows = [row(start, "0.4"), row(middle, intermediate), row(end, "0.5")] if intermediate is not None else [row(end, "0.5")]
        with patch.object(base.ha_interface, "get_history_window", return_value=[rows]) as reader:
            decision = resolve_recurring_session(base, now=end)
        reader.assert_called_once_with(entity, start, end, significant_changes_only=False)
        assert decision.get("reason") == expected, (intermediate, expected, decision["status"])
        if expected is None:
            assert decision["identity"] == first["identity"] and decision["observation"]["ev_metered_ac_kwh"] == 0.5
        else:
            assert restored.records[key]["session"] == before["session"] and restored.records[key]["meter_cycle"] == before["meter_cycle"]
            with patch.object(base.ha_interface, "get_history_window", return_value=[[row(start, "0.4"), row(end, "0.5")]]):
                retry = resolve_recurring_session(base, now=end)
            assert retry["status"] == ("blocked" if expected == "recurring_meter_contradiction" else "ready"), retry
        assert not writes


def test_recurring_live_meter_lease(base):
    """A missing Recorder tail must not cancel an active NOW or COST command or double-count energy."""
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for priority in ("now", "cost"):
        base = create_predbat()
        (_, writes, _, _), store = recurring_inputs(base)
        settings = car_settings(base)
        settings["ev_charging_priority"] = priority
        base.car_charging_rate[0] = 6.77
        base.car_charging_limit[0] = 2.0
        start = base.now_utc
        slot = "binary_sensor." + base.prefix + "_car_charging_slot"
        with patch("car_charging_plan._observation_clock", return_value=start):
            assert resolve_recurring_session(base, now=start)["status"] == "ready"
            _set_entity(base, settings["relay_entity"], "on", last_changed=start, last_updated=start)
            _set_entity(base, "sensor.test_ev_power", "6", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=start)
            assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
            execute_car_charging_plan(base)
            assert base.dashboard_values[slot]["state"] == "on", base.car_charging_report
        count = len(writes)
        for seconds, total in ((120, "100.2"), (240, "100.4")):
            now = start + timedelta(seconds=seconds, microseconds=320000)
            _set_entity(base, "sensor.test_ev_power", "6", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=now)
            _set_entity(base, "sensor.test_ev_energy", total, attributes={"unit_of_measurement": "kWh"}, last_changed=now, last_updated=now)
            with patch.object(base.ha_interface, "get_history_window", return_value=[base.test_meter_history[:-1]]) as reader, patch("car_charging_plan._observation_clock", return_value=now):
                refresh_car_charging_lease(base)
                assert base.dashboard_values[slot]["state"] == "on", (priority, base.car_charging_report.get("execution_reason"))
                assert base.car_charging_execution and len(writes) == count
                reader.assert_not_called()
        saved = store.records[("car_charging", "recurring_session")]["session"]
        assert saved["meter_baseline"] == 100 and saved["last_energy"] == 100.4
        assert abs(resolve_recurring_session(base, now=now)["observation"]["ev_metered_ac_kwh"] - 0.4) < 1e-9
        _set_entity(base, settings["permission_entity"], "off", last_changed=now, last_updated=now)
        with patch("car_charging_plan._observation_clock", return_value=now):
            refresh_car_charging_lease(base)
        assert base.dashboard_values[slot]["state"] == "off" and len(writes) == count


def test_recurring_live_meter_guards(base):
    """Only plausible live increments may advance the stored publication without Recorder."""
    _, store = recurring_inputs(base)
    key = ("car_charging", "recurring_session")
    start = base.now_utc
    entity = "sensor.test_ev_energy"
    base.car_charging_rate[0] = 6.77
    assert resolve_recurring_session(base, now=start)["status"] == "ready"
    _set_entity(base, car_settings(base)["relay_entity"], "on", last_changed=start, last_updated=start)
    at = start + timedelta(minutes=5)
    units = {"unit_of_measurement": "Wh"}
    _set_entity(base, entity, "100500", attributes=units, last_changed=at, last_updated=at)
    base.ha_interface.dummy_items[entity]["value_history"] = [{"state": "100250", "at": (at - timedelta(seconds=150)).isoformat()}, {"state": "100500", "at": at.isoformat()}]
    with patch.object(base.ha_interface, "get_history_window", return_value=None):
        assert resolve_recurring_session(base, now=at)["status"] == "ready"
        saved = deepcopy(store.records[key])
        assert saved["session"]["last_energy"] == 100.5
        for fault, expected in (
            ("decline", "recurring_meter_contradiction"),
            ("reset", "recurring_meter_contradiction"),
            ("jump", "recurring_meter_contradiction"),
            ("cached_drop", "recurring_meter_contradiction"),
            ("cached_invalid", "recurring_meter_cycle_unproven"),
            ("cached_reversed", "recurring_meter_cycle_unproven"),
            ("reversed", "recurring_meter_cycle_unproven"),
            ("same_stamp", "recurring_meter_cycle_unproven"),
            ("legacy", "recurring_meter_cycle_unproven"),
            ("stalled", "recurring_meter_stopped"),
        ):
            store.records[key] = deepcopy(saved)
            now = at + timedelta(seconds=601 if fault == "stalled" else 15)
            stamp = at - timedelta(seconds=1) if fault == "reversed" else at if fault == "same_stamp" else now
            attrs = {**units, "last_reset": now.isoformat()} if fault == "reset" else units
            value = {"decline": "100400", "jump": "110000", "reversed": "100500", "stalled": "100500"}.get(fault, "100525")
            _set_entity(base, entity, value, attributes=attrs, last_changed=stamp, last_updated=stamp)
            if fault.startswith("cached_"):
                sample = {"cached_drop": "0", "cached_invalid": "unavailable", "cached_reversed": "100510"}[fault]
                history = [{"state": sample, "at": (now - timedelta(seconds=2)).isoformat()}, {"state": value, "at": now.isoformat()}]
                if fault == "cached_reversed":
                    history.insert(1, {"state": "100515", "at": (now - timedelta(seconds=3)).isoformat()})
                base.ha_interface.dummy_items[entity]["value_history"] = history
            if fault == "legacy":
                store.records[key]["meter_cycle"].pop("publication")
            result = resolve_recurring_session(base, now=now)
            assert result.get("reason") == expected, (fault, result)
            assert store.records[key]["session"]["last_energy"] == 100.5
            assert store.records[key]["meter_cycle"].get("publication") == (None if fault == "legacy" else saved["meter_cycle"]["publication"])
            if expected == "recurring_meter_contradiction":
                assert store.records[key]["invalid"] == expected


def test_recurring_legacy_meter_epoch_requires_history(base):
    """A stored pre-upgrade baseline cannot acquire the current epoch by assumption."""
    (_, writes, _, _), store = recurring_inputs(base)
    entity = "sensor.test_ev_energy"
    now = base.now_utc
    earlier = now - timedelta(minutes=1)
    later = now + timedelta(minutes=10)
    old = (now - timedelta(days=1)).isoformat()
    units = {"unit_of_measurement": "kWh"}
    key = ("car_charging", "recurring_session")

    def sample(total, marker, at):
        """Construct one complete Recorder observation."""
        return {"entity_id": entity, "state": total, "attributes": {**units, "last_reset": marker}, "last_changed": at.isoformat(), "last_updated": at.isoformat()}

    _set_entity(base, entity, "100", attributes={**units, "last_reset": old}, last_changed=earlier, last_updated=earlier)
    assert resolve_recurring_session(base, now=now)["status"] == "ready"
    legacy = deepcopy(store.records[key])
    legacy.pop("meter_cycle", None)
    _set_entity(base, entity, "100.25", attributes={**units, "last_reset": old}, last_changed=later, last_updated=later)
    anchor, end = sample("100", old, earlier), sample("100.25", old, later)
    for rows, allowed in (
        ([], False),
        ([end], False),
        ([anchor], False),
        ([sample("99", old, earlier), end], False),
        ([anchor, sample("100.25", old, now), end], False),
        ([anchor, sample("100", now.isoformat(), now), end], False),
        ([anchor, sample("99", old, now), end], False),
        ([anchor, end], True),
    ):
        store.records[key] = deepcopy(legacy)
        with patch.object(base.ha_interface, "get_history_window", return_value=[rows], create=True):
            decision = resolve_recurring_session(base, now=later)
        if allowed:
            assert decision["status"] == "ready" and decision["observation"]["ev_metered_ac_kwh"] == 0.25, decision
            assert store.records[key]["meter_cycle"]["last_reset"] == old
        else:
            assert decision["status"] == "blocked" and store.records[key]["session"] == legacy["session"]
        assert not writes


def test_recurring_meter_epoch_is_bound_to_the_saved_session(base):
    """Malformed cycle data or a different session identity cannot authorise an estimate after restart."""
    (_, writes, _, _), store = recurring_inputs(base)
    key = ("car_charging", "recurring_session")
    now = base.now_utc
    assert resolve_recurring_session(base, now=now)["status"] == "ready"
    saved = deepcopy(store.records[key])
    for cycle in (None, {}, {"identity": "other", "last_reset": None}, {"identity": saved["session"]["identity"], "last_reset": (now + timedelta(seconds=1)).isoformat()}):
        store.records[key] = {**deepcopy(saved), "meter_cycle": cycle}
        decision = resolve_recurring_session(base, now=now)
        assert decision.get("reason") == "recurring_storage_corrupt", decision
        assert store.records[key]["session"] == saved["session"] and not writes


def test_recurring_storage_and_unauthorised_gates(base):
    """Missing/failed/corrupt storage and a disabled policy cannot grant authority."""
    _, store = recurring_inputs(base)
    store.fail_save = True
    assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "recurring_storage_write_failed"
    store.fail_save = False
    store.records[("car_charging", "recurring_session")] = {"version": 1}
    assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "recurring_storage_corrupt"
    car_settings(base)["recurring_session"]["enabled"] = False
    with patch.object(base, "get_state_wrapper", side_effect=AssertionError("Disabled policy read a sensor")):
        assert resolve_recurring_session(base)["status"] == "disabled"
    car_settings(base)["recurring_session"]["enabled"] = True
    car_settings(base)["execution_authorised"] = False
    assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "recurring_not_authorised"


def test_recurring_rollover_preserves_energy_and_evidence(base):
    """Calendar rollover changes only the deadline, not the physical meter/SOC baseline."""
    _, store = recurring_inputs(base)
    first = resolve_recurring_session(base, now=base.now_utc)
    later = base.now_utc + timedelta(minutes=20)
    _set_entity(base, "sensor.test_ev_energy", "101", last_updated=later, last_changed=later, attributes={"unit_of_measurement": "kWh"})
    progress = resolve_recurring_session(base, now=later)
    rollover = datetime.fromisoformat(first["session"]["departure"]) + timedelta(minutes=1)
    current = resolve_recurring_session(base, now=rollover)
    assert current["status"] == "ready" and current["identity"] == first["identity"], current
    assert current["session"]["departure"] != first["session"]["departure"]
    assert current["observation"]["ev_soc"] == progress["observation"]["ev_soc"]
    assert current["latest_deadline"]["met"] is None
    assert current["latest_deadline"]["last_evidence"]["shortfall_kwh"] > 0
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100


def test_recurring_native_planning_and_execution(base):
    """The real candidate, paired replay, dispatch and lease all consume standing evidence."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    (_, writes, _, _), _ = recurring_inputs(base)
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate", report
    assert all(check["passed"] for check in report["native_checks"].values()) and not writes
    assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
    assert base.car_charging_report["status"] == "applied"
    assert not any(service.startswith("switch") for service, _ in writes)
    assert publish_car_charging_slot(base) is True
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"


def test_recurring_fetch_does_not_read_vehicle_soc(base):
    """The upstream native fetch cannot bypass combined availability-first SOC ownership."""
    recurring_inputs(base)
    settings = car_settings(base)
    _set_entity(base, settings["home_entity"], "not_home")
    original = base.get_arg

    def guard(name, *args, **kwargs):
        """Reject the indirect SOC read before it can reach even the HA cache."""
        assert name != "car_charging_soc", "Native fetch bypassed availability"
        return original(name, *args, **kwargs)

    with patch.object(base, "get_arg", side_effect=guard):
        base.fetch_sensor_data_cars()


def test_recurring_invalid_measurements_never_become_baselines(base):
    """Missing, future, non-finite, wrongly scaled or invalid observations fail closed."""
    for fault in ("future_home", "future_soc", "future_meter", "invalid_soc", "nan_meter", "power_units", "overpower", "missing_permission"):
        recurring_inputs(base)
        settings = car_settings(base)
        if fault == "future_home":
            _set_entity(base, settings["home_entity"], "home", last_updated=base.now_utc + timedelta(seconds=1))
        elif fault == "future_soc":
            _set_entity(base, settings["soc_entity"], 0, last_updated=base.now_utc + timedelta(seconds=1), attributes={"retrievalstatus": "VALID"})
        elif fault == "future_meter":
            _set_entity(base, "sensor.test_ev_energy", "100", last_updated=base.now_utc + timedelta(seconds=1), attributes={"unit_of_measurement": "kWh"})
        elif fault == "invalid_soc":
            _set_entity(base, settings["soc_entity"], 0, attributes={"retrievalstatus": "INVALID"})
        elif fault == "nan_meter":
            _set_entity(base, "sensor.test_ev_energy", "nan", attributes={"unit_of_measurement": "kWh"})
        elif fault == "power_units":
            _set_entity(base, "sensor.test_ev_power", "0", attributes={"unit_of_measurement": "A"})
        elif fault == "overpower":
            _set_entity(base, "sensor.test_ev_power", "99", attributes={"unit_of_measurement": "kW"})
        else:
            base.ha_interface.dummy_items.pop(settings["permission_entity"])
        value = resolve_recurring_session(base, now=base.now_utc)
        assert value["status"] == "blocked", (fault, value)


def test_recurring_stale_full_is_not_observed_completion(base):
    """A retained full reading after a physical gap cannot claim a newly met target."""
    recurring_inputs(base)
    settings = car_settings(base)
    _set_entity(base, settings["soc_entity"], base.car_charging_limit[0], last_changed=base.now_utc - timedelta(hours=12), last_updated=base.now_utc - timedelta(hours=12), attributes={"retrievalstatus": "VALID"})
    value = resolve_recurring_session(base, now=base.now_utc)
    assert value["reason"] == "recurring_stale_full_soc", value


def test_recurring_cannot_escape_legacy_contradiction(base):
    """Changing policy type is not a shortcut around an unresolved SOC contradiction."""
    _, store = recurring_inputs(base)
    store.records[("car_charging", "confirmed_session_guard")] = {"invalid": True}
    assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "recurring_legacy_session_requires_reconciliation"


def test_recurring_now_cost_finish_after_ready_time(base):
    """Keep the original ready time and dispatch a bounded, paired-safe catch-up, not tomorrow's plan."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for priority in ("now", "cost"):
        base = create_predbat()
        (_, writes, _, _), _ = recurring_inputs(base)
        settings = car_settings(base)
        settings["ev_charging_priority"] = priority
        start = base.now_utc
        due = start + timedelta(minutes=5)
        base.car_charging_plan_time = [due.strftime("%H:%M:%S")]
        for prices in (base.rate_import, base.rate_export):
            last = base.minutes_now + base.forecast_minutes - 1
            prices.update({minute: prices[last] for minute in range(last + 1, last + 11)})
        first = resolve_recurring_session(base, now=start)
        assert first["ready_at"] == due.isoformat()
        for offset in (0, 5, 10):
            now = start + timedelta(minutes=offset)
            base.now_utc = base.plan_last_updated = now
            base.minutes_now = base.plan_last_updated_minutes = int((now - base.midnight_utc).total_seconds() // 60)
            with patch("car_charging_plan._observation_clock", return_value=now):
                result = resolve_recurring_session(base, now=now)
                assert result["identity"] == first["identity"] and result["ready_at"] == due.isoformat(), (priority, result)
                end = datetime.fromisoformat(result["session"]["departure"])
                assert now < end <= now + timedelta(minutes=base.forecast_minutes) and end > due, (priority, end)
                if offset >= 5:
                    assert result["latest_deadline"]["departure"] == due.isoformat()
                    assert result["latest_deadline"]["met"] is None
                report = evaluate_car_charging(base, publish=False)
                assert report["status"] == "candidate", (priority, report)
                assert all(check["passed"] for check in report["native_checks"].values())
                assert execute_car_charging_plan(base)[0] == "Charging", (priority, base.car_charging_report)
                assert publish_car_charging_slot(base) is True
                assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
            if offset == 0:
                _set_entity(base, settings["relay_entity"], "on", last_updated=now, last_changed=now)
            metered_at = now + timedelta(minutes=4)
            _set_entity(base, "sensor.test_ev_energy", str(100.3 + offset * 0.08), last_changed=metered_at, last_updated=metered_at, attributes={"unit_of_measurement": "kWh"})
        _set_entity(base, settings["permission_entity"], "off")
        assert resolve_recurring_session(base, now=now)["reason"] == "permission_not_granted"
        assert not any(service.startswith("switch") for service, _ in writes)


def test_recurring_relay_ack_keeps_catch_up_lease(base):
    """A relay acknowledgement or a moving estimate is not a new ready time or a new plan."""
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for priority, cooldown, revoke in (("now", 10, "permission"), ("cost", 10, "schedule"), ("now", 0, "disconnected"), ("cost", 0, "cooldown")):
        base = create_predbat()
        (_, writes, _, _), _ = recurring_inputs(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority=priority, min_off_minutes=cooldown)
        start = base.now_utc
        due = start + timedelta(minutes=5)
        cycle = start + timedelta(minutes=15)
        base.car_charging_plan_time = [due.strftime("%H:%M:%S")]
        for prices in (base.rate_import, base.rate_export):
            last = base.minutes_now + base.forecast_minutes - 1
            prices.update({minute: prices[last] for minute in range(last + 1, last + 21)})
        first = resolve_recurring_session(base, now=start)
        assert first["ready_at"] == due.isoformat()
        # OFF expired 2.739 seconds into this five-minute slot, before the observation.
        off = cycle - timedelta(minutes=cooldown) + timedelta(seconds=2.739)
        _set_entity(base, settings["relay_entity"], "off", last_changed=off, last_updated=off)
        base.now_utc = base.plan_last_updated = cycle
        base.minutes_now = base.plan_last_updated_minutes = int((cycle - base.midnight_utc).total_seconds() // 60)
        slot = "binary_sensor." + base.prefix + "_car_charging_slot"
        with patch("car_charging_plan._observation_clock", return_value=cycle + timedelta(seconds=6.713)):
            report = evaluate_car_charging(base, publish=False)
            assert report["status"] == "candidate", (priority, cooldown, report.get("execution_blockers"))
            assert all(check["passed"] for check in report["native_checks"].values())
            execute_car_charging_plan(base)
            assert base.dashboard_values[slot]["state"] == "on", base.car_charging_report.get("execution_reason")
            staged_end = resolve_recurring_session(base)["session"]["departure"]
            assert base.car_charging_execution["session_authority_until"] == staged_end
            original_plan = base.car_charging_execution["plan_generated_at"]
        count = len(writes)
        on = cycle + timedelta(seconds=9.9)
        _set_entity(base, settings["relay_entity"], "on", last_changed=on, last_updated=on)
        idle = cycle + timedelta(seconds=12.5)
        _set_entity(base, "sensor.test_ev_power", "0.003", last_changed=idle, last_updated=idle, attributes={"unit_of_measurement": "kW"})
        with patch("car_charging_plan._observation_clock", return_value=cycle + timedelta(seconds=14.383)):
            refresh_car_charging_lease(base)
            assert base.dashboard_values[slot]["state"] == "on", (priority, base.car_charging_report.get("execution_reason"))
            assert resolve_recurring_session(base)["session"]["departure"] == staged_end
        base.now_utc += timedelta(minutes=5)
        base.minutes_now += 5
        with patch("car_charging_plan._observation_clock", return_value=base.now_utc + timedelta(seconds=1)):
            moved = resolve_recurring_session(base)
            assert moved["session"]["departure"] != staged_end and moved["ready_at"] == first["ready_at"]
            refresh_car_charging_lease(base)
            assert base.dashboard_values[slot]["state"] == "on", base.car_charging_report.get("execution_reason")
            assert base.car_charging_execution["plan_generated_at"] == original_plan
            assert base.car_charging_execution["session_authority_until"] == staged_end
            assert datetime.fromisoformat(base.car_charging_execution["expires_at"]) <= datetime.fromisoformat(staged_end)
            if revoke == "schedule":
                base.car_charging_plan_time = [(due + timedelta(minutes=40)).strftime("%H:%M:%S")]
            elif revoke == "permission":
                _set_entity(base, settings["permission_entity"], "off")
            elif revoke == "cooldown":
                settings["min_off_minutes"] = 10
            else:
                _set_entity(base, settings["connection_entity"], "disconnected", attributes={"retrievalstatus": "VALID"})
            refresh_car_charging_lease(base)
            assert base.dashboard_values[slot]["state"] == "off"
            assert len(writes) == count


def test_recurring_zero_off_interval_keeps_live_guards(base):
    """Only explicit zero disables waiting; it cannot bypass time, hysteresis or meter checks."""
    from car_charging_plan import _options, evaluate_car_charging
    from unit_test import create_predbat

    for case in ("default", "zero", "future", "reserve", "meter", "fraction", "negative", "boolean", "too_short", "too_long"):
        base = create_predbat()
        (_, writes, _, _), _ = recurring_inputs(base)
        settings = car_settings(base)
        settings.update(ev_charging_priority="now")
        if case == "default":
            settings.pop("min_off_minutes", None)
        else:
            settings["min_off_minutes"] = {"fraction": 5.5, "negative": -1, "boolean": False, "too_short": 1, "too_long": 61}.get(case, 0)
        now = base.now_utc
        changed = now + timedelta(seconds=1 if case == "future" else -1)
        _set_entity(base, settings["relay_entity"], "off", last_changed=changed, last_updated=changed)
        if case == "reserve":
            base.soc_kw = base.soc_max * 0.19
        elif case == "meter":
            _set_entity(base, "sensor.test_ev_energy", "unavailable")
        with patch("car_charging_plan._observation_clock", return_value=now):
            if case in ("zero", "default"):
                assert _options(base)["off_minutes"] == (0 if case == "zero" else 10)
            report = evaluate_car_charging(base, publish=False)
            assert (report["status"] == "candidate") == (case == "zero"), (case, report["status"])
            assert not writes


def test_recurring_catch_up_guards(base):
    """Only an unfinished eligible session retains the old ready time; COST still needs paired evidence."""
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for case in ("late", "unplugged", "edited", "target_met", "no_reference", "cooldown"):
        base = create_predbat()
        recurring_inputs(base)
        settings = car_settings(base)
        settings["ev_charging_priority"] = "cost"
        start = base.now_utc
        due = start + timedelta(minutes=5)
        base.car_charging_plan_time = [due.strftime("%H:%M:%S")]
        first = resolve_recurring_session(base, now=start)
        assert first["ready_at"] == due.isoformat()
        now = due + timedelta(hours=3) if case == "late" else due
        base.now_utc = base.plan_last_updated = now
        base.minutes_now = base.plan_last_updated_minutes = int((now - base.midnight_utc).total_seconds() // 60)
        if case == "unplugged":
            _set_entity(base, settings["connection_entity"], "disconnected", last_changed=now, last_updated=now, attributes={"retrievalstatus": "VALID"})
        elif case == "edited":
            base.car_charging_plan_time = [(now + timedelta(minutes=45)).strftime("%H:%M:%S")]
        elif case == "target_met":
            base.car_charging_limit[0] = 0.1
            _set_entity(base, "sensor.test_ev_energy", "100.2", last_changed=now, last_updated=now, attributes={"unit_of_measurement": "kWh"})
        elif case == "no_reference":
            base.plan_valid = False
            for prices in (base.rate_import, base.rate_export):
                last = base.minutes_now - 5 + base.forecast_minutes - 1
                prices.update({minute: prices[last] for minute in range(last + 1, last + 6)})
        elif case == "cooldown":
            _set_entity(base, settings["relay_entity"], "off", last_changed=now, last_updated=now)
        with patch("car_charging_plan._observation_clock", return_value=now):
            result = resolve_recurring_session(base, now=now)
            if case == "unplugged":
                assert result["status"] == "blocked", result
            elif case == "edited":
                assert result["session"]["departure"] == result["ready_at"] == (now + timedelta(minutes=45)).isoformat()
            elif case == "target_met":
                assert result["session"]["soc_kwh"] >= base.car_charging_limit[0]
                assert result["session"]["departure"] == result["ready_at"] == (due + timedelta(days=1)).isoformat()
            else:
                assert result["identity"] == first["identity"] and result["ready_at"] == due.isoformat()
                end = datetime.fromisoformat(result["session"]["departure"])
                assert now < end <= now + timedelta(minutes=base.forecast_minutes)
                assert resolve_recurring_session(base, now=now + timedelta(seconds=2))["session"]["departure"] == end.isoformat()
                if case == "no_reference":
                    rejected = evaluate_car_charging(base, publish=False)
                    assert rejected["status"] != "candidate" and not base.car_charging_pending, rejected
                elif case == "cooldown":
                    assert end >= now + timedelta(minutes=settings.get("min_off_minutes", 10)) + (datetime.fromisoformat(first["session"]["departure"]) - start)


def test_recurring_soft_deadline_preserves_bounded_execution_window(base):
    """A nearly due target does not expire the execution window mid-session."""
    _, store = recurring_inputs(base)
    base.args["car_charging_deadline_grace_minutes"] = 240
    car_settings(base)["ev_charging_priority"] = "asap"
    due = base.now_utc + timedelta(minutes=5)
    base.car_charging_plan_time = [due.astimezone(ZoneInfo(base.args["timezone"])).strftime("%H:%M:%S")]
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    assert first["ready_at"] == due.isoformat()
    hard_end = due + timedelta(hours=4)
    assert first["session"]["departure"] == hard_end.isoformat()
    second = resolve_recurring_session(base, now=due + timedelta(seconds=1))
    assert second["identity"] == first["identity"]
    assert second["session"]["departure"] == hard_end.isoformat()
    assert second["latest_deadline"]["departure"] == due.isoformat()
    assert store.records[("car_charging", "recurring_session")]["session"]["departure"] == due.isoformat()
    stopped = resolve_recurring_session(base, now=hard_end)
    assert stopped["reason"] == "recurring_deadline_grace_expired", stopped


def test_recurring_soft_deadline_does_not_extend_an_attainable_target_or_override_permission(base):
    """Preserve an attainable ready time and deny leases after permission is revoked."""
    recurring_inputs(base)
    base.args["car_charging_deadline_grace_minutes"] = 240
    settings = car_settings(base)
    settings["ev_charging_priority"] = "asap"
    zone = ZoneInfo(base.args["timezone"])
    due = base.now_utc + timedelta(hours=4)
    base.car_charging_plan_time = [due.astimezone(zone).strftime("%H:%M:%S")]
    result = resolve_recurring_session(base, now=base.now_utc)
    assert result["status"] == "ready", result
    assert result["session"]["departure"] == result["ready_at"] == due.isoformat()
    _set_entity(base, settings["relay_entity"], "on")
    continuing = resolve_recurring_session(base, now=base.now_utc + timedelta(seconds=1))
    assert continuing["ready_at"] == due.isoformat()
    assert continuing["session"]["departure"] == (due + timedelta(hours=4)).isoformat()
    _set_entity(base, settings["permission_entity"], "off")
    denied = resolve_recurring_session(base, now=base.now_utc + timedelta(seconds=2))
    assert denied["reason"] == "permission_not_granted", denied


def test_recurring_absent_deadline_is_not_hidden(base):
    """A missed/unverifiable deadline remains visible even when the EV is absent at rollover."""
    recurring_inputs(base)
    first = resolve_recurring_session(base, now=base.now_utc)
    settings = car_settings(base)
    _set_entity(base, settings["home_entity"], "not_home")
    later = datetime.fromisoformat(first["session"]["departure"]) + timedelta(minutes=1)
    value = resolve_recurring_session(base, now=later)
    assert value["reason"] == "ev_not_home"
    assert value["latest_deadline"]["departure"] == first["session"]["departure"]
    assert value["latest_deadline"]["met"] is None and value["latest_deadline"]["unavailable"] is True


def cache_sink():
    """Expose the real HA cache writer and bulk path without network or database writers."""
    from ha import HAInterface

    sink = SimpleNamespace(state_data={}, db_enable=False, db_primary=False, ha_key="test", log=lambda *args: None, shared_attribute_lists={})
    sink.share_long_lists = HAInterface.share_long_lists.__get__(sink)
    sink.update_state_item = HAInterface.update_state_item.__get__(sink)
    sink.update_states = HAInterface.update_states.__get__(sink)
    return sink


def cache_event(sink, entity, state, stamp, old=None):
    """Deliver a genuine raw WS-shaped state event and keep exact observation timestamps."""
    payload = {"entity_id": entity, "state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat(), "attributes": {"retrievalstatus": "VALID"}}
    sink.update_state_item(payload, entity, True, old_state=old)
    return payload


def test_real_cache_force_update_and_gaps(base):
    """Exercise actual cache code, not mocks that implement the intended continuity themselves."""
    from car_charging_policy import household_reason

    session_inputs(base)
    settings = car_settings(base)
    sink = cache_sink()
    entity = settings["home_entity"]
    old = cache_event(sink, entity, "home", base.now_utc - timedelta(hours=1))
    anchor = old["last_changed"]
    for seconds in (30, 20, 10):
        old = cache_event(sink, entity, "home", base.now_utc - timedelta(seconds=seconds), old)
        assert sink.state_data[entity]["value_last_changed"] == anchor
        assert sink.state_data[entity]["last_changed"] == old["last_changed"]
        assert sink.state_data[entity]["last_updated"] == old["last_updated"]
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        assert household_reason(base) is None
    for key in ("state", "last_changed", "last_updated"):
        previous = deepcopy(old)
        previous[key] = "not_home" if key == "state" else (base.now_utc - timedelta(minutes=1)).isoformat()
        cache_event(sink, entity, "home", base.now_utc - timedelta(seconds=5), previous)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        assert household_reason(base) == "new_vehicle_session_required", key
    # A new runtime has no earlier event chain; it must not inherit an old anchor.
    cold = cache_sink()
    cache_event(cold, entity, "home", base.now_utc)
    base.ha_interface.dummy_items[entity] = deepcopy(cold.state_data[entity])
    assert household_reason(base) == "new_vehicle_session_required"


def test_real_bulk_preserves_only_identical_present_entities(base):
    """Use update_states itself: preserve a proven anchor, discard absent entities and gaps."""
    recurring_inputs(base)
    sink = cache_sink()
    old = cache_event(sink, "device_tracker.present", "home", base.now_utc - timedelta(hours=1))
    anchor = old["last_changed"]
    new = cache_event(sink, "device_tracker.present", "home", base.now_utc, old)
    cache_event(sink, "sensor.removed", "connected", base.now_utc)
    sink.api_call = lambda path: [new]
    sink.update_states()
    assert list(sink.state_data) == ["device_tracker.present"]
    assert sink.state_data["device_tracker.present"]["value_last_changed"] == anchor
    gap = {**new, "last_changed": (base.now_utc + timedelta(seconds=1)).isoformat(), "last_updated": (base.now_utc + timedelta(seconds=1)).isoformat()}
    sink.api_call = lambda path: [gap]
    sink.update_states()
    assert sink.state_data["device_tracker.present"]["value_last_changed"] is None


def test_recurring_observes_between_cycle_unplug_and_charging_states(base):
    """Reconnection between planning calls creates a new session; eligible changes do not."""
    recurring_inputs(base)
    settings = car_settings(base)
    settings["connection_entity_states"] = ["8", "1", "5"]
    sink = cache_sink()
    entity = settings["connection_entity"]
    old = cache_event(sink, entity, "8", base.now_utc - timedelta(minutes=10))
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    for index, state in enumerate(("1", "5", "3", "8", "1"), 1):
        now = base.now_utc + timedelta(seconds=index)
        old = cache_event(sink, entity, state, now, old)
        if index in (2, 5):
            base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
            value = resolve_recurring_session(base, now=now)
            assert value["status"] == "ready", value
            assert (value["identity"] == first["identity"]) is (index == 2), value


def test_recurring_cold_connection_cache_recovers_proven_recorder_continuity(base):
    """A cold cache keeps the same EV session only when Recorder proves eligible continuity."""
    _, store = recurring_inputs(base)
    settings = car_settings(base)
    settings["connection_entity_states"] = ["8", "4"]
    settings["soc_observed_at_entity"] = None
    settings["connection_observed_at_entity"] = None
    base.car_charging_plan_time = [(base.now_utc + timedelta(hours=8)).strftime("%H:%M:%S")]
    entity = settings["connection_entity"]
    checked = base.now_utc - timedelta(minutes=10)
    _set_entity(base, entity, "8", last_changed=checked, last_updated=checked, attributes={"retrievalstatus": "VALID"})
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])

    # A restarted HA cache contains only this later state; Recorder retains the
    # earlier eligible 8 -> 4 transition and the latest state publication.
    transition = base.now_utc + timedelta(minutes=45)
    now = base.now_utc + timedelta(hours=1)
    _set_entity(
        base,
        entity,
        "4",
        last_changed=transition,
        last_updated=transition,
        attributes={"retrievalstatus": "VALID", "value_history": [{"state": "4", "at": transition.isoformat()}], "value_last_changed": transition.isoformat()},
    )
    rows = [{"entity_id": entity, "state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for state, stamp in (("8", checked), ("4", checked + timedelta(milliseconds=141)), ("4", transition))]
    restored = RecurringStorage()
    restored.records = deepcopy(store.records)
    base.components = SimpleNamespace(get_component=lambda name: restored if name == "storage" else None)
    with patch.object(base.ha_interface, "get_history_window", return_value=[rows], create=True) as reader:
        current = resolve_recurring_session(base, now=now)

    assert current["status"] == "ready", current
    assert current["identity"] == first["identity"]
    retained = restored.records[("car_charging", "recurring_session")]["session"]
    for name in ("started_at", "initial_kwh", "meter_baseline", "anchor_kwh", "anchor_energy", "anchor_soc_at", "last_vehicle_value"):
        assert retained[name] == before[name], name
    assert retained["connection_checked_at"] == transition.isoformat()
    assert retained["identity"] == before["identity"]
    assert reader.call_count == 1
    assert reader.call_args.args == (entity, checked, now)


def test_recurring_cold_connection_cache_fails_closed_without_complete_history(base):
    """Missing, malformed, unknown or unavailable Recorder rows cannot mint a fresh EV baseline."""
    for fault in ("missing", "truncated", "stale", "unknown", "unavailable", "future", "reversed", "wrong_entity", "cache_conflict", "exception", "unplug"):
        _, store = recurring_inputs(base)
        settings = car_settings(base)
        settings["connection_entity_states"] = ["8", "4"]
        settings["soc_observed_at_entity"] = None
        settings["connection_observed_at_entity"] = None
        base.car_charging_plan_time = [(base.now_utc + timedelta(hours=8)).strftime("%H:%M:%S")]
        entity = settings["connection_entity"]
        checked = base.now_utc - timedelta(minutes=10)
        _set_entity(base, entity, "8", last_changed=checked, last_updated=checked, attributes={"retrievalstatus": "VALID"})
        first = resolve_recurring_session(base, now=base.now_utc)
        assert first["status"] == "ready", (fault, first)
        before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])

        transition = base.now_utc + timedelta(minutes=45)
        now = base.now_utc + timedelta(hours=1)
        _set_entity(
            base,
            entity,
            "4",
            last_changed=transition,
            last_updated=transition,
            attributes={"retrievalstatus": "VALID", "value_history": [{"state": "4", "at": transition.isoformat()}], "value_last_changed": transition.isoformat()},
        )
        rows = [{"entity_id": entity, "state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for state, stamp in (("8", checked), ("4", checked + timedelta(milliseconds=141)), ("4", transition))]
        result_rows = [deepcopy(row) for row in rows]
        if fault == "missing":
            history = None
        elif fault == "truncated":
            history = [result_rows[1:]]
        elif fault == "stale":
            history = [result_rows[:-1]]
        elif fault in ("unknown", "unavailable"):
            result_rows[1]["state"] = fault
            history = [result_rows]
        elif fault == "future":
            result_rows[-1]["last_updated"] = (now + timedelta(seconds=1)).isoformat()
            history = [result_rows]
        elif fault == "reversed":
            history = [list(reversed(result_rows))]
        elif fault == "wrong_entity":
            result_rows[1]["entity_id"] = "sensor.other"
            history = [result_rows]
        elif fault == "cache_conflict":
            _set_entity(
                base,
                entity,
                "4",
                last_changed=transition,
                last_updated=transition,
                attributes={
                    "retrievalstatus": "VALID",
                    "value_history": [
                        {"state": "3", "at": (base.now_utc + timedelta(minutes=30)).isoformat()},
                        {"state": "4", "at": transition.isoformat()},
                    ],
                    "value_last_changed": transition.isoformat(),
                },
            )
            history = [result_rows]
        elif fault == "unplug":
            result_rows[1]["state"] = "3"
            _set_entity(base, settings["relay_entity"], "on", last_changed=now, last_updated=now)
            history = [result_rows]
        else:
            history = [result_rows]

        restored = RecurringStorage()
        restored.records = deepcopy(store.records)
        base.components = SimpleNamespace(get_component=lambda name: restored if name == "storage" else None)
        with patch.object(
            base.ha_interface,
            "get_history_window",
            return_value=history,
            side_effect=RuntimeError("Recorder unavailable") if fault == "exception" else None,
            create=True,
        ):
            result = resolve_recurring_session(base, now=now)

        expected = "recurring_new_baseline_requires_off" if fault == "unplug" else "connection_not_confirmed"
        assert result["status"] == "blocked" and result["reason"] == expected, (fault, result)
        assert restored.records[("car_charging", "recurring_session")]["session"] == before, fault


def test_inactive_recurring_session_recovers_after_proven_unplug_and_telemetry_gap(base):
    """A real reconnect can replace only an inactive, unchanged meter baseline."""
    for inactive, disconnected, extra_energy, warm, expected in (
        (True, True, 0, False, "ready"),
        (False, True, 0, False, "blocked"),
        (True, False, 0, False, "blocked"),
        (True, True, 0.2, False, "blocked"),
        (True, True, 0, True, "ready"),
        (False, True, 0, True, "blocked"),
        (True, False, 0, True, "blocked"),
        (True, True, 0.2, True, "blocked"),
    ):
        _, store = recurring_inputs(base)
        settings = car_settings(base)
        settings["connection_entity_states"] = ["8"]
        entity = settings["connection_entity"]
        checked = base.now_utc - timedelta(minutes=10)
        _set_entity(base, entity, "8", last_changed=checked, last_updated=checked, attributes={"retrievalstatus": "VALID"})
        first = resolve_recurring_session(base, now=base.now_utc)
        assert first["status"] == "ready", first
        key = ("car_charging", "recurring_session")
        store.records[key]["active"] = not inactive
        before = deepcopy(store.records[key]["session"])
        now = base.now_utc + timedelta(minutes=40)
        transition = now - timedelta(seconds=1)
        _set_entity(base, entity, "8", last_changed=transition, last_updated=transition, attributes={"retrievalstatus": "VALID"})
        _set_entity(base, settings["soc_entity"], "0", last_changed=transition, last_updated=transition, attributes={"retrievalstatus": "VALID"})
        if extra_energy:
            _set_entity(base, settings["recurring_session"]["energy_entity"], str(before["last_energy"] + extra_energy), attributes={"unit_of_measurement": "kWh"})
        observations = (
            ("8", checked),
            ("unavailable", checked + timedelta(minutes=2)),
            ("3" if disconnected else "8", checked + timedelta(minutes=3)),
            ("8", checked + timedelta(minutes=4)),
            ("unavailable", transition - timedelta(seconds=1)),
            ("8", transition),
        )
        rows = [{"entity_id": entity, "state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for state, stamp in observations]
        if warm:
            cached = [{"state": state, "at": stamp.isoformat()} for state, stamp in observations[1:]]
            attrs = {"retrievalstatus": "VALID", "value_history": cached, "value_last_changed": transition.isoformat()}
            _set_entity(base, entity, "8", last_changed=transition, last_updated=transition, attributes=attrs)
        with patch.object(base.ha_interface, "get_history_window", return_value=[rows], create=True):
            result = resolve_recurring_session(base, now=now)
        assert result["status"] == expected, (inactive, disconnected, extra_energy, warm, result)
        if expected == "ready":
            assert result["identity"] != first["identity"]
            assert store.records[key]["session"]["initial_kwh"] == 0
            assert store.records[key]["session"]["meter_baseline"] == before["last_energy"]
            assert store.records[key]["previous_inactive_session"] == before
        else:
            assert result["reason"] == "connection_not_confirmed"
            assert store.records[key]["session"] == before


def test_recurring_baseline_is_not_reset_by_cache_heartbeat(base):
    """The standing resolver must consume the same transition evidence as dated sessions."""
    recurring_inputs(base)
    sink = cache_sink()
    entity = car_settings(base)["home_entity"]
    old = cache_event(sink, entity, "home", base.now_utc - timedelta(hours=1))
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    first = resolve_recurring_session(base, now=base.now_utc)
    for minute in (1, 2, 3):
        now = base.now_utc + timedelta(minutes=minute)
        old = cache_event(sink, entity, "home", now, old)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        current = resolve_recurring_session(base, now=now)
        assert current["identity"] == first["identity"], current


def test_now_waits_for_draw(base):
    """NOW may wait at measured standby, but the first draw starts a bounded meter watch."""
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease
    from car_charging_plan import evaluate_car_charging

    _, store = recurring_inputs(base)
    settings = car_settings(base)
    settings["ev_charging_priority"] = "input_select.test_priority"
    start = base.now_utc
    key = ("car_charging", "recurring_session")
    power = "sensor.test_ev_power"
    slot = "binary_sensor." + base.prefix + "_car_charging_slot"
    base.car_charging_rate[0] = 6.77
    base.car_charging_limit[0] = 2.0
    base.car_charging_plan_time = [(start + timedelta(minutes=60)).strftime("%H:%M:%S")]
    _set_entity(base, settings["ev_charging_priority"], "now", last_changed=start, last_updated=start)
    first = resolve_recurring_session(base, now=start)
    assert first["status"] == "ready", first
    on = start + timedelta(seconds=1)
    _set_entity(base, settings["relay_entity"], "on", last_changed=on, last_updated=on)
    before = deepcopy(store.records[key])
    for watts, seconds in (("4", 4), ("3", 7)):
        at = start + timedelta(seconds=seconds)
        _set_entity(base, power, watts, attributes={"unit_of_measurement": "W"}, last_changed=at, last_updated=at)
        assert resolve_recurring_session(base, now=at)["status"] == "ready"
    with patch.object(base.ha_interface, "get_history_window", side_effect=AssertionError("Standby must not poll Recorder")):
        for seconds in (606, 900, 1200):
            now = start + timedelta(seconds=seconds)
            result = resolve_recurring_session(base, now=now)
            assert result["status"] == "ready" and result["identity"] == first["identity"], result
            assert result["observation"]["ev_metered_ac_kwh"] == 0
            assert store.records[key]["session"]["last_energy_progress_at"] == before["session"]["last_energy_progress_at"]
        base.now_utc = base.plan_last_updated = now
        base.minutes_now += 20
        base.plan_last_updated_minutes = base.minutes_now
        for minute in range(base.minutes_now, base.minutes_now + base.forecast_minutes):
            base.rate_import.setdefault(minute, 10)
            base.rate_export.setdefault(minute, 0)
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
        execute_car_charging_plan(base)
        assert base.dashboard_values[slot]["state"] == "on", base.car_charging_report.get("execution_reason")
        idle = deepcopy(store.records[key])
        wake = now + timedelta(seconds=10)
        _set_entity(base, power, "6", attributes={"unit_of_measurement": "kW"}, last_changed=wake, last_updated=wake)
        with patch("car_charging_plan._observation_clock", return_value=wake):
            refresh_car_charging_lease(base)
        assert base.dashboard_values[slot]["state"] == "on"
        drawing = deepcopy(store.records[key])
        batch = wake + timedelta(minutes=5)
        _set_entity(base, "sensor.test_ev_energy", "100.5", attributes={"unit_of_measurement": "kWh"}, last_changed=batch, last_updated=batch)
        result = resolve_recurring_session(base, now=batch)
        assert result["status"] == "ready" and result["observation"]["ev_metered_ac_kwh"] == 0.5, result
        # A metered batch closes the old watch. There is no new draw when
        # the very next power sample reports standby again.
        for seconds in (15, 30):
            assert resolve_recurring_session(base, now=batch + timedelta(seconds=seconds))["status"] == "ready"
        end = batch + timedelta(seconds=33)
        _set_entity(base, power, "4", attributes={"unit_of_measurement": "W"}, last_changed=end, last_updated=end)
        for check in (end, end + timedelta(minutes=15)):
            result = resolve_recurring_session(base, now=check)
            assert result["status"] == "ready" and result["observation"]["ev_metered_ac_kwh"] == 0.5, result
    _set_entity(base, "sensor.test_ev_energy", "100", attributes={"unit_of_measurement": "kWh"}, last_changed=start - timedelta(hours=12), last_updated=start - timedelta(hours=12))
    for case in ("fluctuations", "idle_again", "cost", "permission", "missing", "before_on"):
        store.records[key] = deepcopy(drawing if case in ("fluctuations", "idle_again") else idle)
        _set_entity(base, settings["ev_charging_priority"], "cost" if case == "cost" else "now", last_changed=start, last_updated=start)
        _set_entity(base, settings["permission_entity"], "off" if case == "permission" else "on", last_changed=start, last_updated=start)
        stamp = start if case == "before_on" else at
        _set_entity(base, power, "unavailable" if case == "missing" else "0.003", attributes={"unit_of_measurement": "kW"}, last_changed=stamp, last_updated=stamp)
        if case in ("fluctuations", "idle_again"):
            for offset in (120, 300, 490, 601):
                stamp = wake + timedelta(seconds=offset)
                watts = "3" if case == "idle_again" and offset == 300 else str(600 + offset)
                _set_entity(base, power, watts, attributes={"unit_of_measurement": "W"}, last_changed=stamp, last_updated=stamp)
                outcome = resolve_recurring_session(base, now=stamp)
                if offset < 600:
                    assert outcome["status"] == "ready", outcome
            assert outcome["reason"] == "recurring_meter_stopped", outcome
        else:
            outcome = resolve_recurring_session(base, now=now)
            assert outcome["status"] == "blocked", (case, outcome)
            assert bool(store.records[key]["invalid"]) == (case == "cost"), (case, outcome)

    # A late batch must account for the draw, not for the preceding 20
    # minutes of standby. No energy is credited before the actual reading.
    pause = wake + timedelta(seconds=601)
    off = pause + timedelta(seconds=3)
    late = off + timedelta(seconds=90)
    energy = "sensor.test_ev_energy"
    initial = start - timedelta(hours=12)
    for delivery, expected in (("100.01", "recurring_meter_batch_pending"), ("102", "recurring_meter_contradiction"), ("101", None)):
        store.records[key] = deepcopy(drawing)
        base.test_meter_history = []
        _set_entity(base, energy, "100", attributes={"unit_of_measurement": "kWh"}, last_changed=initial, last_updated=initial)
        _set_entity(base, settings["relay_entity"], "on", last_changed=on, last_updated=on)
        _set_entity(base, power, "6", attributes={"unit_of_measurement": "kW"}, last_changed=wake, last_updated=pause)
        assert resolve_recurring_session(base, now=pause)["reason"] == "recurring_meter_batch_pending"
        assert store.records[key]["session"]["last_energy"] == 100
        _set_entity(base, settings["relay_entity"], "off", last_changed=off, last_updated=off)
        _set_entity(base, power, "0", attributes={"unit_of_measurement": "kW"}, last_changed=off, last_updated=off)
        _set_entity(base, energy, delivery, attributes={"unit_of_measurement": "kWh"}, last_changed=late, last_updated=late)
        outcome = resolve_recurring_session(base, now=late)
        assert outcome["reason"] == expected, (delivery, outcome)
        if expected is None:
            assert outcome["identity"] == first["identity"] and outcome["observation"]["ev_metered_ac_kwh"] == 1


def test_recurring_meter_stall_ignores_attribute_freshness(base):
    """Repeated timestamps/attribute reports cannot pretend cumulative energy advanced."""
    recurring_inputs(base)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    settings = car_settings(base)
    _set_entity(base, settings["relay_entity"], "on", last_changed=base.now_utc)
    later = base.now_utc + timedelta(minutes=11)
    _set_entity(base, "sensor.test_ev_energy", "100", last_updated=later, attributes={"unit_of_measurement": "kWh"})
    value = resolve_recurring_session(base, now=later)
    assert value["reason"] == "recurring_meter_stopped", value


def stopped_recurring_meter_inputs(base, *, connection_state="connected", connection_states=None, unplugged_state="disconnected"):
    """Create the reported UTC stall with real resolver state and fixture-only meter value."""
    start = datetime(2026, 12, 11, 0, 44, 59, tzinfo=timezone.utc)
    _, store = recurring_inputs(base)
    base.now_utc = start
    base.car_charging_plan_time = ["09:00:00"]
    settings = car_settings(base)
    recurring_config = deepcopy(settings["recurring_session"])
    recurring_config["policy_authorised_at"] = (start - timedelta(minutes=30)).isoformat()
    if unplugged_state is None:
        recurring_config.pop("unplugged_state", None)
    else:
        recurring_config["unplugged_state"] = unplugged_state
    settings["recurring_session"] = recurring_config
    if connection_states is not None:
        settings["connection_entity_states"] = list(connection_states)
    initial = start - timedelta(hours=1)
    _set_entity(base, settings["home_entity"], "home", last_changed=initial, last_updated=initial)
    _set_entity(base, settings["connection_entity"], connection_state, last_changed=initial, last_updated=initial, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["permission_entity"], "on", last_changed=initial, last_updated=initial)
    _set_entity(base, settings["relay_entity"], "off", last_changed=initial, last_updated=initial)
    _set_entity(base, settings["soc_entity"], "0", last_changed=initial, last_updated=initial, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, "sensor.test_ev_energy", "100", last_changed=initial, last_updated=initial, attributes={"unit_of_measurement": "kWh"})
    _set_entity(base, "sensor.test_ev_power", "0", last_changed=initial, last_updated=initial, attributes={"unit_of_measurement": "kW"})
    first = resolve_recurring_session(base, now=start)
    assert first["status"] == "ready", first
    _set_entity(base, settings["relay_entity"], "on", last_changed=start, last_updated=start)
    stalled_at = datetime(2026, 12, 11, 0, 55, tzinfo=timezone.utc)
    stopped = resolve_recurring_session(base, now=stalled_at)
    assert stopped["reason"] == "recurring_meter_stopped", stopped
    key = ("car_charging", "recurring_session")
    return start, initial, settings, store, first, deepcopy(store.records[key]["session"])


def meter_stop_recorder_history(entity, initial, disconnected_at, reconnected_at, interruption="disconnected", connected_state="connected"):
    """Build synthetic ordered Recorder rows for unit tests, never live case evidence."""
    return [{"entity_id": entity, "state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for state, stamp in ((connected_state, initial), (interruption, disconnected_at), (connected_state, reconnected_at))]


def set_meter_stop_recorder_reconnect(base, settings, initial, disconnected_at, reconnected_at, interruption="disconnected", connected_state="connected"):
    """Expose a cold HA cache while Recorder supplies the full ordered connection history."""
    entity = settings["connection_entity"]
    _set_entity(
        base,
        entity,
        connected_state,
        last_changed=reconnected_at,
        last_updated=reconnected_at,
        attributes={"retrievalstatus": "VALID", "value_history": [{"state": connected_state, "at": reconnected_at.isoformat()}], "value_last_changed": reconnected_at.isoformat()},
    )
    return entity, meter_stop_recorder_history(entity, initial, disconnected_at, reconnected_at, interruption, connected_state)


def set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, meter_value, *, interruption="disconnected", relay_state="off", power_kw=0, connected_state="connected"):
    """Set current cached measurements for one synthetic post-stall retry case."""
    entity, history = set_meter_stop_recorder_reconnect(base, settings, initial, disconnected_at, reconnected_at, interruption, connected_state)
    meter_changed_at = initial if meter_value == 100 else reconnected_at
    power_changed_at = initial if power_kw == 0 else reconnected_at
    _set_entity(base, settings["relay_entity"], relay_state, last_changed=disconnected_at if relay_state == "off" else reconnected_at, last_updated=reconnected_at)
    _set_entity(base, "sensor.test_ev_energy", str(meter_value), last_changed=meter_changed_at, last_updated=reconnected_at, attributes={"unit_of_measurement": "kWh"})
    _set_entity(base, "sensor.test_ev_power", str(power_kw), last_changed=power_changed_at, last_updated=reconnected_at, attributes={"unit_of_measurement": "kW"})
    return entity, history


def set_meter_stop_soc_observation(base, settings, observed_at, value, *, physical_at=None, changed_at=None):
    """Set paired HA and physical source timestamps for a synthetic vehicle SoC sample."""
    settings["soc_observed_at_entity"] = "sensor.test_ev_soc_observed_at"
    settings["connection_observed_at_entity"] = "sensor.test_ev_connection_observed_at"
    publication_at = observed_at if changed_at is None else changed_at
    physical_at = observed_at if physical_at is None else physical_at
    _set_entity(
        base,
        settings["soc_entity"],
        str(value),
        last_changed=publication_at,
        last_updated=observed_at,
        attributes={"retrievalstatus": "VALID"},
    )
    _set_entity(
        base,
        settings["soc_observed_at_entity"],
        physical_at.isoformat(),
        last_changed=observed_at,
        last_updated=observed_at,
    )
    _set_entity(
        base,
        settings["connection_observed_at_entity"],
        observed_at.isoformat(),
        last_changed=observed_at,
        last_updated=observed_at,
    )


def recovery_recorder(base, history):
    """Keep energy evidence separate from the scripted connection history."""
    meter_reader = base.ha_interface.get_history_window
    connection = car_settings(base)["connection_entity"]
    return patch.object(base.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: [history] if entity == connection else meter_reader(entity, *args, **kwargs))


def test_recurring_meter_stop_recovers_after_proven_recorder_disconnect_and_reconnect(base):
    """A synthetic complete Recorder cycle can retire only an idle unchanged-meter stall."""
    start, initial, settings, store, first, stopped_session = stopped_recurring_meter_inputs(base)
    key = ("car_charging", "recurring_session")
    stopped_at = datetime(2026, 12, 11, 0, 55, tzinfo=timezone.utc)

    entity = settings["connection_entity"]
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _set_entity(base, entity, "disconnected", last_changed=disconnected_at, last_updated=disconnected_at, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["relay_entity"], "off", last_changed=disconnected_at, last_updated=disconnected_at)
    disconnected = resolve_recurring_session(base, now=disconnected_at)
    assert disconnected["reason"] == "connection_not_confirmed", disconnected
    assert store.records[key]["invalid"] == "recurring_meter_stopped"
    assert store.records[key]["active"] is False

    entity, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"])
    set_meter_stop_soc_observation(base, settings, reconnected_at, 5)
    expected_history_start = datetime.fromisoformat(store.records[key]["meter_stopped_at"])
    with recovery_recorder(base, history) as recorder:
        recovered = resolve_recurring_session(base, now=reconnected_at)

    assert recovered["status"] == "ready", recovered
    assert recovered["identity"] != first["identity"]
    assert recorder.call_args_list[0].args == (entity, expected_history_start, reconnected_at)
    assert recorder.call_args_list[1].args[0] == settings["recurring_session"]["energy_entity"]
    assert store.records[key]["invalid"] == ""
    assert store.records[key]["session"]["meter_baseline"] == stopped_session["last_energy"]
    assert store.records[key]["previous_stopped_session"] == {
        "invalid": "recurring_meter_stopped",
        "meter_stopped_at": stopped_at.isoformat(),
        "archived_at": reconnected_at.isoformat(),
        "meter_value": stopped_session["last_energy"],
        "meter_observed_at": reconnected_at.isoformat(),
        "session": stopped_session,
    }


def test_recurring_meter_stop_persists_the_observed_stall_time(base):
    """A later recovery may compare against the time the stall was actually latched."""
    _, _, _, store, _, _ = stopped_recurring_meter_inputs(base)

    record = store.records[("car_charging", "recurring_session")]

    assert record["meter_stopped_at"] == "2026-12-11T00:55:00+00:00"


def test_recurring_meter_stop_rejects_error_then_ready_without_unplug_evidence(base):
    """A vendor error followed by a valid connection is not physical unplug evidence."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
        interruption="error",
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["status"] == "blocked", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_requires_an_explicit_unplug_state(base):
    """A meter-stop latch without a configured unplug mapping remains fail-closed."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base, unplugged_state=None)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_unplugged_state_required", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_uses_the_configured_vehicle_unplug_code(base):
    """State 3 is accepted only because this vehicle's config names it as unplugged."""
    allowed_states = ("0", "1", "2", "4", "5", "8", "12", "13")
    _, initial, settings, store, first, stopped_session = stopped_recurring_meter_inputs(
        base,
        connection_state="8",
        connection_states=allowed_states,
        unplugged_state="3",
    )
    unplugged_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        unplugged_at,
        reconnected_at,
        stopped_session["last_energy"],
        interruption="3",
        connected_state="8",
    )
    set_meter_stop_soc_observation(base, settings, reconnected_at, 5)

    with recovery_recorder(base, history):
        recovered = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert recovered["status"] == "ready", recovered
    assert recovered["identity"] != first["identity"]
    assert record["session"]["meter_baseline"] == stopped_session["last_energy"]
    assert record["invalid"] == ""
    assert settings["recurring_session"]["unplugged_state"] == "3"
    assert entity == settings["connection_entity"]


def test_recurring_meter_stop_rejects_ha_republished_stale_low_soc(base):
    """A recent HA republish of below-target SoC is not post-reconnect vehicle evidence."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    set_meter_stop_soc_observation(base, settings, reconnected_at, 5, physical_at=initial, changed_at=initial)

    with recovery_recorder(base, history):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record
    assert entity == settings["connection_entity"]


def test_recurring_meter_stop_rejects_zero_soc_even_with_fresh_source_time(base):
    """A zero vehicle SoC cannot retire a meter-stop latch even with a current source clock."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    set_meter_stop_soc_observation(base, settings, reconnected_at, 0)

    with recovery_recorder(base, history):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record
    assert entity == settings["connection_entity"]


def test_recurring_meter_stop_migrates_only_added_unplug_state_and_preserves_evidence(base):
    """Adding only the optional unplug mapping preserves the latch; later policy edits still block."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base, unplugged_state=None)
    key = ("car_charging", "recurring_session")
    old_record = deepcopy(store.records[key])
    original_power_entity = settings["recurring_session"]["power_entity"]
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    settings["recurring_session"]["power_entity"] = "sensor.other_ev_power"
    changed = resolve_recurring_session(base, now=reconnected_at)
    assert changed["reason"] == "recurring_policy_changed_requires_reconciliation", changed
    assert store.records[key] == old_record

    settings["recurring_session"]["power_entity"] = original_power_entity
    set_meter_stop_soc_observation(base, settings, reconnected_at, 5)

    with recovery_recorder(base, history):
        recovered = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[key]
    assert recovered["status"] == "ready", recovered
    assert record["invalid"] == ""
    assert record["policy"] != old_record["policy"]
    assert record["previous_stopped_session"]["invalid"] == "recurring_meter_stopped"
    assert record["previous_stopped_session"]["meter_stopped_at"] == old_record["meter_stopped_at"]
    assert record["previous_stopped_session"]["session"] == stopped_session

    retained = deepcopy(record)
    settings["recurring_session"]["power_entity"] = "sensor.other_ev_power"
    blocked = resolve_recurring_session(base, now=reconnected_at + timedelta(seconds=1))
    assert blocked["reason"] == "recurring_policy_changed_requires_reconciliation", blocked
    assert store.records[key] == retained
    assert entity == settings["connection_entity"]


def test_recurring_meter_stop_rejects_unplug_before_stall_even_if_ready_returns_later(base):
    """A pre-stall unplug cannot be reused when the vehicle becomes ready after the latch."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    unplugged_at = datetime(2026, 12, 11, 0, 50, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 0, 56, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        unplugged_at,
        reconnected_at,
        stopped_session["last_energy"],
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["status"] == "blocked", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_requires_post_reconnect_physical_observations(base):
    """An old unchanged counter, old zero power and stale relay state cannot prove recovery."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    settings["recurring_session"]["unplugged_state"] = "disconnected"
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    _set_entity(
        base,
        settings["relay_entity"],
        "off",
        last_changed=disconnected_at,
        last_updated=disconnected_at,
    )
    _set_entity(
        base,
        "sensor.test_ev_energy",
        str(stopped_session["last_energy"]),
        last_changed=initial,
        last_updated=initial,
        attributes={"unit_of_measurement": "kWh"},
    )
    _set_entity(
        base,
        "sensor.test_ev_power",
        "0",
        last_changed=initial,
        last_updated=initial,
        attributes={"unit_of_measurement": "kW"},
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_rejects_stale_1211_live_readback(base):
    """12:11/12:14 readback samples stay stale; the Recorder rows here are only synthetic fixtures."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    observed_at = datetime(2026, 12, 11, 12, 44, 13, 404000, tzinfo=timezone.utc)
    relay_observed_at = datetime(2026, 12, 11, 12, 11, 37, 279854, tzinfo=timezone.utc)
    energy_observed_at = datetime(2026, 12, 11, 12, 11, 37, 284293, tzinfo=timezone.utc)
    power_observed_at = datetime(2026, 12, 11, 12, 14, 1, 128733, tzinfo=timezone.utc)
    _set_entity(
        base,
        settings["relay_entity"],
        "off",
        last_changed=disconnected_at,
        last_updated=relay_observed_at,
    )
    _set_entity(
        base,
        "sensor.test_ev_energy",
        str(stopped_session["last_energy"]),
        last_changed=initial,
        last_updated=energy_observed_at,
        attributes={"unit_of_measurement": "kWh"},
    )
    _set_entity(
        base,
        "sensor.test_ev_power",
        "0",
        last_changed=initial,
        last_updated=power_observed_at,
        attributes={"unit_of_measurement": "kW"},
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=observed_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_legacy_meter_stop_without_latch_time_stays_closed(base):
    """A legacy meter-stop record without a persisted stall time cannot be rehabilitated."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base, unplugged_state=None)
    key = ("car_charging", "recurring_session")
    legacy_policy = store.records[key]["policy"]
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
    )
    store.records[key].pop("meter_stopped_at", None)
    settings["recurring_session"]["unplugged_state"] = "disconnected"

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[key]
    assert blocked["reason"] == "recurring_meter_stop_time_unproven", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "meter_stopped_at" not in record
    assert record["policy"] == legacy_policy
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_latch_survives_a_blocked_reconnect_baseline(base):
    """A proven plug cycle cannot retire the stall before a safe fresh baseline exists."""
    start, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    key = ("car_charging", "recurring_session")
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"])
    _set_entity(
        base,
        settings["soc_entity"],
        str(base.car_charging_limit[0]),
        last_changed=initial,
        last_updated=initial,
        attributes={"retrievalstatus": "VALID"},
    )
    with recovery_recorder(base, history):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[key]
    assert blocked["reason"] == "recurring_stale_full_soc", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record

    _set_entity(base, "sensor.test_ev_energy", str(stopped_session["last_energy"] + 1), last_changed=reconnected_at, last_updated=reconnected_at + timedelta(minutes=1), attributes={"unit_of_measurement": "kWh"})
    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        still_blocked = resolve_recurring_session(base, now=reconnected_at + timedelta(minutes=1))
    assert still_blocked["reason"] == "recurring_meter_stopped", still_blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session


def test_recurring_meter_stop_rejects_recorder_history_without_unplug(base):
    """A fresh connection publication is not a new physical session without an unplug."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"], interruption="connected")

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True) as recorder:
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert recorder.call_args.args[0] == entity
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_rejects_connection_cycle_before_stall(base):
    """A disconnect/reconnect completed before the stall threshold cannot retire its later latch."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    entity = settings["connection_entity"]
    unplugged_at = datetime(2026, 12, 11, 0, 50, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 0, 52, tzinfo=timezone.utc)
    observed_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _set_entity(
        base,
        entity,
        "connected",
        last_changed=reconnected_at,
        last_updated=observed_at,
        attributes={"retrievalstatus": "VALID", "value_history": [{"state": "connected", "at": reconnected_at.isoformat()}], "value_last_changed": reconnected_at.isoformat()},
    )
    _set_entity(base, settings["relay_entity"], "off", last_changed=unplugged_at, last_updated=observed_at)
    _set_entity(base, "sensor.test_ev_energy", str(stopped_session["last_energy"]), last_changed=initial, last_updated=observed_at, attributes={"unit_of_measurement": "kWh"})
    _set_entity(base, "sensor.test_ev_power", "0", last_changed=initial, last_updated=observed_at, attributes={"unit_of_measurement": "kW"})
    old_cycle = meter_stop_recorder_history(entity, initial, unplugged_at, reconnected_at)

    with patch.object(base.ha_interface, "get_history_window", return_value=[old_cycle], create=True) as recorder:
        blocked = resolve_recurring_session(base, now=observed_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    recorder.assert_not_called()
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session


def test_recurring_meter_stop_rejects_unavailable_connection_without_unplug(base):
    """An isolated unavailable value cannot substitute for physical disconnect evidence."""
    _, _, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    unavailable_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _set_entity(base, settings["connection_entity"], "unavailable", last_changed=unavailable_at, last_updated=unavailable_at)

    blocked = resolve_recurring_session(base, now=unavailable_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "connection_not_confirmed", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_rejects_recorder_telemetry_gap_without_unplug(base):
    """Recorder unavailable rows without a physical disconnect remain insufficient."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"], interruption="unavailable")

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "connection_not_confirmed", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_rejects_changed_counter_as_new_baseline(base):
    """A changed cumulative reading cannot be hidden by the reconnect baseline."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"] + 1)

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_escalates_counter_reset_to_contradiction(base):
    """A reset-shaped meter value preserves the old diagnosis and raises contradiction."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"] - 1)

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_contradiction", blocked
    assert record["invalid"] == "recurring_meter_contradiction"
    assert record["session"] == stopped_session
    assert record["previous_stopped_session"]["invalid"] == "recurring_meter_stopped"
    assert record["previous_stopped_session"]["meter_value"] == stopped_session["last_energy"] - 1


def test_recurring_meter_stop_requires_relay_and_power_to_be_idle(base):
    """A physical reconnect cannot renew meter authority while charging is still active."""
    from car_charging_config import measurement_policy

    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    unsafe_power = measurement_policy(base)["idle_power_kw"] + 1
    _, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
        power_kw=unsafe_power,
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_rejects_reconnect_with_relay_on(base):
    """A proved physical reconnect cannot create a fresh baseline while the relay is on."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    _, history = set_meter_stop_recovery_observations(
        base,
        settings,
        initial,
        disconnected_at,
        reconnected_at,
        stopped_session["last_energy"],
        relay_state="on",
    )

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "recurring_meter_stopped", blocked
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_meter_stop_fails_closed_without_complete_recorder_history(base):
    """A plausible fresh connection alone cannot start a baseline without complete Recorder history."""
    _, initial, settings, store, _, stopped_session = stopped_recurring_meter_inputs(base)
    disconnected_at = datetime(2026, 12, 11, 7, 48, tzinfo=timezone.utc)
    reconnected_at = datetime(2026, 12, 11, 8, 20, tzinfo=timezone.utc)
    entity, _ = set_meter_stop_recovery_observations(base, settings, initial, disconnected_at, reconnected_at, stopped_session["last_energy"])

    with patch.object(base.ha_interface, "get_history_window", return_value=[[]], create=True) as recorder:
        blocked = resolve_recurring_session(base, now=reconnected_at)

    record = store.records[("car_charging", "recurring_session")]
    assert blocked["reason"] == "connection_not_confirmed", blocked
    assert recorder.call_args.args[0] == entity
    assert record["invalid"] == "recurring_meter_stopped"
    assert record["session"] == stopped_session
    assert "previous_stopped_session" not in record


def test_recurring_changed_soc_anchor_persists_after_measurement_ages(base):
    """A validated physical change corrects the estimate; aging cannot revert that correction."""
    recurring_inputs(base)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    later = base.now_utc + timedelta(minutes=20)
    _set_entity(base, "sensor.test_ev_energy", "101", last_updated=later, last_changed=later, attributes={"unit_of_measurement": "kWh"})
    value = base.car_charging_loss - 0.1
    _set_entity(base, car_settings(base)["soc_entity"], value, last_changed=later, last_updated=later, attributes={"retrievalstatus": "VALID"})
    corrected = resolve_recurring_session(base, now=later)
    assert corrected["status"] == "ready" and corrected["observation"]["ev_soc"] == value, corrected
    aged = resolve_recurring_session(base, now=later + timedelta(minutes=10))
    assert aged["status"] == "ready" and aged["observation"]["ev_soc"] == value, aged
    assert datetime.fromisoformat(aged["observation"]["soc_observed_at"]) == later


def test_recurring_actual_storage_persistence_and_corruption(base):
    """Exercise the installed filesystem backend, including its permissive legacy load path."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from ha import run_async
    from storage import StorageLocalFiles, StorageComponent

    recurring_inputs(base)
    with TemporaryDirectory(prefix="predbat-recurring-storage-") as directory:
        backend = StorageLocalFiles(directory, lambda *args: None)
        component = SimpleNamespace(backend=backend)
        for name in ("save", "load_checked"):
            setattr(component, name, getattr(StorageComponent, name).__get__(component))
        base.components = SimpleNamespace(get_component=lambda name: component)
        first = resolve_recurring_session(base, now=base.now_utc)
        assert first["status"] == "ready", first
        component.backend = StorageLocalFiles(directory, lambda *args: None)
        resumed = resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=1))
        assert resumed["identity"] == first["identity"]
        cache = Path(directory) / "cache"
        data = cache / "car_charging_recurring_session.json"
        meta = cache / "car_charging_recurring_session.meta"
        data.write_text("{broken")
        assert run_async(component.backend.load("car_charging", "recurring_session")) is None
        assert resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=2))["status"] == "blocked"
        assert data.read_text() == "{broken", "Corruption was silently replaced by a new authority record"
        meta.unlink()
        assert resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=3))["status"] == "blocked"


def test_recurring_current_target_change_invalidates_staged_authority(base):
    """Changing the native ready time cannot extend a previously staged EV lease."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    (_, writes, _, _), _ = recurring_inputs(base)
    assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
    base.car_charging_plan_time = [(base.now_utc + timedelta(minutes=45)).astimezone(timezone.utc).strftime("%H:%M:%S")]
    assert execute_car_charging_plan(base) is None and not writes
    assert base.car_charging_report["execution_reason"] == "configuration_changed", base.car_charging_report


def test_recurring_native_electrical_gates_remain_authoritative(base):
    """Standing intent does not override permission, reserve/restart, cooldown or read-only."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    for fault in ("read_only", "permission", "lease", "restart", "cooldown", "support"):
        (_, writes, _, _), _ = recurring_inputs(base)
        settings = car_settings(base)
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
        if fault == "read_only":
            base.set_read_only = True
        elif fault == "permission":
            _set_entity(base, settings["permission_entity"], "off")
        elif fault == "lease":
            settings["ev_executor_lease_verified"] = False
        elif fault == "restart":
            base.soc_kw = base.soc_max * 0.20
        elif fault == "cooldown":
            _set_entity(base, settings["relay_entity"], "off", last_changed=base.now_utc - timedelta(seconds=599))
        else:
            _set_entity(base, "switch.test_support", "off")
        assert execute_car_charging_plan(base) is None, (fault, base.car_charging_report)
        assert not writes and base.car_charging_execution is None, (fault, writes)


def test_recurring_native_fetch_capability_reset_keeps_bounded_lease(base):
    """Reloading an unsupported native feature is not a new effective control configuration."""
    from car_charging_execute import execute_car_charging_plan, execution_fingerprint, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    (inverter, writes, _, _), _ = recurring_inputs(base)
    assert not inverter.inv_support_charge_freeze and not base.set_charge_freeze
    assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
    execute_car_charging_plan(base)
    assert base.car_charging_execution is not None
    _set_entity(base, car_settings(base)["relay_entity"], "on")
    receipt = deepcopy(base.car_charging_execution)
    before = execution_fingerprint(base)
    count = len(writes)
    # fetch_config_options restores the user's True; fetch_inverter_data later
    # forces it back to False for this real DeyeSolarman capability. Neither is
    # a user edit. publish_car_plan runs BETWEEN these two native fetch stages.
    base.set_charge_freeze = True
    assert execution_fingerprint(base) == before
    assert publish_car_charging_slot(base) is True
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
    assert base.car_charging_execution == receipt and len(writes) == count
    base.set_charge_freeze = False
    assert execution_fingerprint(base) == before
    # A real hardware capability change must still revoke authority.
    inverter.inv_support_charge_freeze = True
    publish_car_charging_slot(base)
    assert base.car_charging_execution is None
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
    assert len(writes) == count


def test_recurring_effective_control_changes_still_revoke(base):
    """The effective-feature fix cannot hide actual policy, target, reserve or power changes."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    for field, value in (("set_read_only", True), ("set_charge_low_power", True), ("set_discharge_during_charge", False), ("reserve", 4.0), ("car_charging_rate", [3.0]), ("car_charging_limit", [2.0])):
        (_, writes, _, _), _ = recurring_inputs(base)
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
        execute_car_charging_plan(base)
        assert base.car_charging_execution is not None
        _set_entity(base, car_settings(base)["relay_entity"], "on")
        count = len(writes)
        base.set_charge_freeze = True
        setattr(base, field, value)
        publish_car_charging_slot(base)
        assert base.car_charging_execution is None, field
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off", field
        assert len(writes) == count


def stopped_recurring_inputs(base):
    """Reproduce the stopped session and the user's exact-event acknowledgement."""
    fixture, store = recurring_inputs(base)
    first = resolve_recurring_session(base, now=base.now_utc)
    settings = car_settings(base)
    stopped = base.now_utc + timedelta(minutes=1)
    _set_entity(base, settings["connection_entity"], "4", last_changed=stopped, last_updated=stopped, attributes={"retrievalstatus": "VALID"})
    assert resolve_recurring_session(base, now=stopped)["reason"] == "connection_not_confirmed"
    assert not store.records[("car_charging", "recurring_session")]["active"]
    base.now_utc += timedelta(minutes=2)
    settings["connection_error_acknowledgement"] = {
        "state": "4",
        "observed_at": stopped.isoformat(),
        "acknowledged_at": base.now_utc.isoformat(),
        "departure": first["session"]["departure"],
        "session_identity": first["identity"],
    }
    return fixture, store, first


def test_recurring_acknowledged_stop_preserves_baseline(base):
    """An explicitly reconciled interruption retains its original SOC and meter evidence."""
    (_, writes, _, _), store, first = stopped_recurring_inputs(base)
    settings = car_settings(base)
    # Cold-start tracker timestamps can advance without a value transition. The
    # operator has just confirmed this same stopped physical session, not new SOC.
    _set_entity(base, settings["home_entity"], "home", last_updated=base.now_utc, last_changed=base.now_utc)
    _set_entity(base, "sensor.test_ev_energy", "100.02", last_updated=base.now_utc, attributes={"unit_of_measurement": "kWh"})
    before = deepcopy(settings)
    value = resolve_recurring_session(base, now=base.now_utc)
    assert value["status"] == "ready" and value["identity"] == first["identity"], value
    assert abs(value["observation"]["ev_metered_ac_kwh"] - 0.02) < 1e-9
    assert value["observation"]["soc_observed_at"] == first["observation"]["soc_observed_at"]
    assert value["observation"]["connection_error_acknowledged"] is True
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
    assert store.records[("car_charging", "recurring_session")]["active"]
    assert settings == before and "4" not in settings["connection_entity_states"] and not writes
    # Genuine normal charging follows without losing the recovered energy baseline.
    later = base.now_utc + timedelta(minutes=1)
    sink = cache_sink()
    old = cache_event(sink, settings["connection_entity"], "4", datetime.fromisoformat(before["connection_error_acknowledgement"]["observed_at"]))
    cache_event(sink, settings["connection_entity"], "connected", later, old)
    base.ha_interface.dummy_items[settings["connection_entity"]] = deepcopy(sink.state_data[settings["connection_entity"]])
    resumed = resolve_recurring_session(base, now=later)
    assert resumed["status"] == "ready" and resumed["identity"] == first["identity"], resumed
    assert resumed["observation"]["connection_error_acknowledged"] is False


def test_recurring_stop_acknowledgement_scope(base):
    """Other events, sessions, deadlines, absences and contradictions never inherit consent."""
    for fault in ("missing", "identity", "departure", "future", "republished", "away", "new_home", "invalid", "unplug_history", "invalid_retrieval"):
        _, store, _ = stopped_recurring_inputs(base)
        settings = car_settings(base)
        ack = settings["connection_error_acknowledgement"]
        if fault == "missing":
            settings.pop("connection_error_acknowledgement")
        elif fault == "identity":
            ack["session_identity"] = "other-session"
        elif fault == "departure":
            base.car_charging_plan_time = ["23:59:00"]
        elif fault == "future":
            ack["acknowledged_at"] = (base.now_utc + timedelta(seconds=1)).isoformat()
        elif fault == "republished":
            _set_entity(base, settings["connection_entity"], "4", last_updated=base.now_utc, attributes={"retrievalstatus": "VALID"})
        elif fault == "away":
            _set_entity(base, settings["home_entity"], "not_home")
        elif fault == "new_home":
            base.now_utc += timedelta(seconds=1)
            _set_entity(base, settings["home_entity"], "home", last_changed=base.now_utc, last_updated=base.now_utc)
        elif fault == "invalid":
            store.records[("car_charging", "recurring_session")]["invalid"] = "recurring_meter_contradiction"
        elif fault == "unplug_history":
            sink = cache_sink()
            observed = datetime.fromisoformat(ack["observed_at"])
            old = cache_event(sink, settings["connection_entity"], "disconnected", observed - timedelta(seconds=1))
            cache_event(sink, settings["connection_entity"], "4", observed, old)
            base.ha_interface.dummy_items[settings["connection_entity"]] = deepcopy(sink.state_data[settings["connection_entity"]])
        else:
            _set_entity(base, settings["connection_entity"], "4", last_changed=datetime.fromisoformat(ack["observed_at"]), last_updated=datetime.fromisoformat(ack["observed_at"]), attributes={"retrievalstatus": "INVALID"})
        getter = base.get_state_wrapper
        forbidden_reads = []

        def guard(*args, **kwargs):
            """Reject SOC or meter reads until same-session availability is proved."""
            entity = kwargs.get("entity_id", args[0] if args else None)
            if entity in (settings["soc_entity"], "sensor.test_ev_energy", "sensor.test_ev_power"):
                forbidden_reads.append(entity)
                raise AssertionError(entity)
            return getter(*args, **kwargs)

        with patch.object(base, "get_state_wrapper", side_effect=guard):
            assert resolve_recurring_session(base, now=base.now_utc)["status"] == "blocked", fault
        assert not forbidden_reads, (fault, forbidden_reads)


def test_recurring_acknowledged_stop_native_lease(base):
    """Exact-event acknowledgement reaches the native executor, not a competing relay writer."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    (_, writes, _, _), _, _ = stopped_recurring_inputs(base)
    # The two-minute interruption leaves only five complete charging slots in
    # this deliberately short fixture; retain a feasible synthetic target.
    base.car_charging_limit[0] = 2.0
    report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate", report
    assert execute_car_charging_plan(base)[0] == "Charging", base.car_charging_report
    assert publish_car_charging_slot(base) is True
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
    assert not any(service.startswith("switch") for service, _ in writes)
    count = len(writes)
    _set_entity(base, car_settings(base)["connection_entity"], "4", last_updated=base.now_utc, attributes={"retrievalstatus": "VALID"})
    publish_car_charging_slot(base)
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
    assert base.car_charging_execution is None and len(writes) == count


def test_recurring_stop_acknowledgement_keeps_electrical_guards(base):
    """Reconciliation does not waive electrical limits, manual policy or meter failures."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    for fault in ("permission", "restart", "cooldown", "read_only", "manual_soc", "meter", "support"):
        (_, writes, _, _), store, _ = stopped_recurring_inputs(base)
        settings = car_settings(base)
        base.car_charging_limit[0] = 2.0
        assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
        if fault == "permission":
            _set_entity(base, settings["permission_entity"], "off")
        elif fault == "restart":
            base.soc_kw = base.soc_max * 0.20
        elif fault == "cooldown":
            _set_entity(base, settings["relay_entity"], "off", last_changed=base.now_utc - timedelta(seconds=599))
        elif fault == "read_only":
            base.set_read_only = True
        elif fault == "manual_soc":
            base.car_charging_manual_soc[0] = True
        elif fault == "meter":
            _set_entity(base, "sensor.test_ev_energy", "99", attributes={"unit_of_measurement": "kWh"})
        else:
            _set_entity(base, "switch.test_support", "off")
        assert execute_car_charging_plan(base) is None, (fault, base.car_charging_report)
        assert not writes and base.car_charging_execution is None, fault
        if fault == "meter":
            assert store.records[("car_charging", "recurring_session")]["invalid"] == "recurring_meter_contradiction"


def handoff_inputs(base, next_ev=True):
    """Stage a paired-safe EV run with a first-slot domestic target boundary."""
    from car_charging_execute import command_fingerprint, execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    fixture, _ = recurring_inputs(base)
    # Make the native candidate stop battery charging after the first five-minute
    # cheap slot while the solver keeps the EV delivery ON across that boundary.
    base.rate_import.update({base.minutes_now + minute: 1 if minute < 5 else 10 for minute in range(base.forecast_minutes)})
    assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
    pending = base.car_charging_pending
    # The target transition comes from this accepted paired-replay candidate,
    # rather than a post-validation mutation of its commands.
    first = pending["commands"][0]
    assert first["ev_on"] and pending["commands"][1]["ev_on"]
    assert first["target_soc"] != pending["commands"][1]["target_soc"]
    if not next_ev:
        # An OFF next step is a separate deliberately injected cancellation case.
        pending["commands"][1]["ev_on"] = False
        pending["command_fingerprint"] = command_fingerprint(pending["commands"])
    execute_car_charging_plan(base)
    assert base.car_charging_execution is not None, base.car_charging_report
    _set_entity(base, car_settings(base)["relay_entity"], "on")
    return fixture


def test_midnight_ev_handoff(base):
    """Keep the original dispatch clock when fetch resets the planning day."""
    from car_charging_execute import publish_car_charging_slot

    with patch("tests.test_car_planning_native.FIXTURE_MINUTES_NOW", 1435):
        _, writes, _, _ = handoff_inputs(base)
    count = len(writes)
    boundary = base.midnight_utc + timedelta(days=1)
    assert base.car_charging_execution["command"]["end"] == 1440
    with patch("car_charging_plan._observation_clock", return_value=boundary - timedelta(seconds=15)):
        publish_car_charging_slot(base, renew=True)
    assert base.car_charging_execution is not None
    base.midnight_utc = base.now_utc = boundary
    base.minutes_now = 0
    base.rate_import[0] = 10
    for seconds, renew in ((2, False), (29, True), (30, True)):
        with patch("car_charging_plan._observation_clock", return_value=boundary + timedelta(seconds=seconds)):
            publish_car_charging_slot(base, renew=renew)
        slot = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
        assert slot["state"] == ("on" if seconds < 30 else "off"), (seconds, base.car_charging_report.get("execution_reason"))
        if seconds < 30:
            assert datetime.fromisoformat(slot["attributes"]["valid_until"]) == boundary + timedelta(seconds=30)
        assert len(writes) == count


def test_recurring_domestic_boundary_keeps_only_bounded_ev_handoff(base):
    """An already-ON EV survives domestic target-boundary latency, never an off slot or stale plan."""
    from car_charging_execute import publish_car_charging_slot

    _, writes, _, _ = handoff_inputs(base)
    receipt = deepcopy(base.car_charging_execution)
    boundary = base.midnight_utc + timedelta(minutes=receipt["command"]["end"])
    count = len(writes)
    # Renew just before the boundary, then publish during the ordinary new-plan
    # fetch. Neither action dispatches a new inverter command or extends forever.
    for stamp, renew in ((boundary - timedelta(seconds=15), True), (boundary + timedelta(seconds=2), False), (boundary + timedelta(seconds=29), True)):
        with patch("car_charging_plan._observation_clock", return_value=stamp):
            publish_car_charging_slot(base, renew=renew)
        slot = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]
        assert slot["state"] == "on", (stamp, base.car_charging_report)
        assert datetime.fromisoformat(slot["attributes"]["valid_until"]) <= boundary + timedelta(seconds=30)
        assert len(writes) == count
    with patch("car_charging_plan._observation_clock", return_value=boundary + timedelta(seconds=30)):
        publish_car_charging_slot(base, renew=True)
    assert base.car_charging_execution is None
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
    assert len(writes) == count
    handoff_inputs(base, next_ev=False)
    receipt = deepcopy(base.car_charging_execution)
    boundary = base.midnight_utc + timedelta(minutes=receipt["command"]["end"])
    with patch("car_charging_plan._observation_clock", return_value=boundary):
        publish_car_charging_slot(base, renew=True)
    assert base.car_charging_execution is None


def test_recurring_handoff_cannot_waive_independent_guards(base):
    """The brief overlap still rejects permissions, reserves, actual controls and target changes."""
    from car_charging_execute import publish_car_charging_slot

    for fault in ("permission", "reserve", "target", "controls", "deadline", "tampered_end"):
        _, writes, sources, _ = handoff_inputs(base)
        receipt = base.car_charging_execution
        boundary = base.midnight_utc + timedelta(minutes=receipt["command"]["end"])
        count = len(writes)
        if fault == "permission":
            _set_entity(base, car_settings(base)["permission_entity"], "off")
        elif fault == "reserve":
            base.soc_kw = base.soc_max * 0.15
        elif fault == "target":
            base.car_charging_limit[0] = 0
        elif fault == "controls":
            _set_entity(base, sources[0], "Disabled")
        elif fault == "deadline":
            base.car_charging_plan_time = [boundary.strftime("%H:%M:%S")]
        else:
            receipt["ev_handoff_until"] = (boundary + timedelta(seconds=31)).isoformat()
        with patch("car_charging_plan._observation_clock", return_value=boundary + timedelta(seconds=1)):
            publish_car_charging_slot(base, renew=True)
        assert base.car_charging_execution is None, fault
        assert len(writes) == count, fault


def test_recurring_acknowledgement_survives_proven_cold_home_heartbeat(base):
    """Recorder continuity reconciles a cold cache without inventing fresh SOC or consent."""
    (_, writes, _, _), store, first = stopped_recurring_inputs(base)
    settings = car_settings(base)
    acknowledged_at = base.now_utc
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    for minute in (10, 20):
        # Each newly built HA cache only knows the last force-update publication.
        now = acknowledged_at + timedelta(minutes=minute)
        _set_entity(base, settings["home_entity"], "home", last_changed=now, last_updated=now)
        history = [[{"entity_id": settings["home_entity"], "state": "home", "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for stamp in (acknowledged_at, now)]]
        with patch.object(base.ha_interface, "get_history_window", return_value=history, create=True) as reader:
            value = resolve_recurring_session(base, now=now)
            assert value["status"] == "ready" and value["identity"] == first["identity"], value
            assert value["observation"]["soc_observed_at"] == first["observation"]["soc_observed_at"]
            assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
            assert reader.call_count == 1 and reader.call_args.args[0] == settings["home_entity"]
            assert resolve_recurring_session(base, now=now + timedelta(seconds=1))["status"] == "ready"
            assert reader.call_count == 1
    assert settings["connection_error_acknowledgement"]["acknowledged_at"] == acknowledged_at.isoformat()
    assert not writes


def test_recurring_cold_home_history_fails_closed_before_soc(base):
    """Missing, truncated, contradictory or wrong-entity history cannot preserve consent."""
    for fault in ("missing", "away", "unknown", "truncated", "stale", "future", "reversed", "other_entity", "exception"):
        _, _, _ = stopped_recurring_inputs(base)
        base.car_charging_home_history_check = None
        settings = car_settings(base)
        accepted = base.now_utc
        now = accepted + timedelta(minutes=10)
        _set_entity(base, settings["home_entity"], "home", last_changed=now, last_updated=now)
        rows = [{"entity_id": settings["home_entity"], "state": "home", "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for stamp in (accepted, accepted + timedelta(minutes=5), now)]
        if fault == "missing":
            rows = []
        elif fault in ("away", "unknown"):
            rows[1]["state"] = "not_home" if fault == "away" else "unavailable"
        elif fault == "truncated":
            rows = rows[1:]
        elif fault == "stale":
            rows = rows[:-1]
        elif fault == "future":
            rows[-1]["last_updated"] = (now + timedelta(seconds=1)).isoformat()
        elif fault == "reversed":
            rows = list(reversed(rows))
        elif fault == "other_entity":
            rows[1]["entity_id"] = "device_tracker.other"
        getter = base.get_state_wrapper
        forbidden_reads = []

        def guard(*args, **kwargs):
            """Track every forbidden read even when the public resolver catches exceptions."""
            entity = kwargs.get("entity_id", args[0] if args else None)
            if entity in (settings["soc_entity"], "sensor.test_ev_energy", "sensor.test_ev_power"):
                forbidden_reads.append(entity)
            return getter(*args, **kwargs)

        with patch.object(base.ha_interface, "get_history_window", return_value=[rows], side_effect=RuntimeError("offline") if fault == "exception" else None, create=True) as reader:
            with patch.object(base, "get_state_wrapper", side_effect=guard):
                assert resolve_recurring_session(base, now=now)["status"] == "blocked", fault
                assert resolve_recurring_session(base, now=now + timedelta(seconds=1))["status"] == "blocked", fault
            assert reader.call_count == 1, fault
        assert not forbidden_reads, (fault, forbidden_reads)


def test_recurring_meter_batches_use_energy_interval_not_poll_interval(base):
    """Five-minute meter batches remain valid under fifteen-second lease revalidation."""
    _, store = recurring_inputs(base)
    start = base.now_utc
    first = resolve_recurring_session(base, now=start)
    for second in range(15, 601, 15):
        now = start + timedelta(seconds=second)
        if second in (300, 600):
            _set_entity(base, "sensor.test_ev_energy", str(100 + second / 600), last_changed=now, last_updated=now, attributes={"unit_of_measurement": "kWh"})
        result = resolve_recurring_session(base, now=now)
        assert result["status"] == "ready" and result["identity"] == first["identity"], result
    assert abs(result["observation"]["ev_metered_ac_kwh"] - 1) < 1e-9
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
    # A genuinely impossible jump is still sticky, and cannot corrupt the last
    # valid meter anchor before storing the contradiction for later diagnosis.
    before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])
    now = start + timedelta(seconds=615)
    _set_entity(base, "sensor.test_ev_energy", "105", last_changed=now, last_updated=now, attributes={"unit_of_measurement": "kWh"})
    assert resolve_recurring_session(base, now=now)["reason"] == "recurring_meter_contradiction"
    after = store.records[("car_charging", "recurring_session")]["session"]
    assert after["last_energy"] == before["last_energy"] and after["last_energy_progress_at"] == before["last_energy_progress_at"]


def test_recurring_delayed_meter_uses_genuine_publication_time(base):
    """Delayed cache consumption cannot compress two valid meter intervals into seconds."""
    _, store = recurring_inputs(base)
    start = base.now_utc
    assert resolve_recurring_session(base, now=start)["status"] == "ready"
    for minute, observed in ((5, 9), (10, 10)):
        source_time = start + timedelta(minutes=minute)
        _set_entity(base, "sensor.test_ev_energy", str(100 + minute / 10), last_changed=source_time, last_updated=source_time, attributes={"unit_of_measurement": "kWh"})
        result = resolve_recurring_session(base, now=start + timedelta(minutes=observed))
        assert result["status"] == "ready", result
        assert datetime.fromisoformat(store.records[("car_charging", "recurring_session")]["session"]["last_energy_progress_at"]) == source_time


def test_recurring_connection_only_ignores_gps_and_preserves_meter(base):
    """Omitting the optional tracker uses the real plug session, never a fabricated home state."""
    _, store = recurring_inputs(base)
    settings = car_settings(base)
    tracker = settings.pop("home_entity")
    _set_entity(base, tracker, "not_home")
    sink = cache_sink()
    entity = settings["connection_entity"]
    old = cache_event(sink, entity, "connected", base.now_utc - timedelta(hours=1))
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    getter = base.get_state_wrapper
    tracker_reads = []

    def guard(*args, **kwargs):
        """Record forbidden GPS reads even when the resolver catches the exception."""
        entity = kwargs.get("entity_id", args[0] if args else None)
        if entity == tracker:
            tracker_reads.append(entity)
            raise AssertionError("Connection-only policy must not consult GPS")
        return getter(*args, **kwargs)

    with patch.object(base, "get_state_wrapper", side_effect=guard):
        first = resolve_recurring_session(base, now=base.now_utc)
        assert first["status"] == "ready", first
        later = base.now_utc + timedelta(minutes=5)
        _set_entity(base, tracker, "unavailable", last_changed=later, last_updated=later)
        _set_entity(base, "sensor.test_ev_energy", "100.5", last_changed=later, last_updated=later, attributes={"unit_of_measurement": "kWh"})
        value = resolve_recurring_session(base, now=later)
        assert value["status"] == "ready" and value["identity"] == first["identity"], value
        assert abs(value["observation"]["ev_metered_ac_kwh"] - 0.5) < 1e-9
    assert not tracker_reads
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
    old = cache_event(sink, entity, "disconnected", later, old)
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    assert resolve_recurring_session(base, now=later)["reason"] == "connection_not_confirmed"
    later += timedelta(minutes=1)
    cache_event(sink, entity, "connected", later, old)
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    reconnected = resolve_recurring_session(base, now=later)
    assert reconnected["status"] == "ready" and reconnected["identity"] != first["identity"], reconnected
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100.5


def test_recurring_connection_only_keeps_availability_and_fault_guards(base):
    """Missing GPS never waives plug, consent, timestamps, metering or error observations."""
    for fault in ("unplugged", "unknown", "error", "invalid", "future", "permission", "meter"):
        _, store = recurring_inputs(base)
        settings = car_settings(base)
        settings.pop("home_entity")
        assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
        if fault in ("unplugged", "unknown", "error"):
            _set_entity(base, settings["connection_entity"], {"unplugged": "disconnected", "unknown": "unavailable", "error": "4"}[fault], attributes={"retrievalstatus": "VALID"})
        elif fault == "invalid":
            _set_entity(base, settings["connection_entity"], "connected", attributes={"retrievalstatus": "INVALID"})
        elif fault == "future":
            _set_entity(base, settings["connection_entity"], "connected", last_updated=base.now_utc + timedelta(seconds=1), attributes={"retrievalstatus": "VALID"})
        elif fault == "permission":
            _set_entity(base, settings["permission_entity"], "off")
        else:
            store.records[("car_charging", "recurring_session")]["invalid"] = "recurring_meter_contradiction"
        getter = base.get_state_wrapper
        forbidden_reads = []

        def guard(*args, **kwargs):
            """Observe availability-first validation before any vehicle energy read."""
            entity = kwargs.get("entity_id", args[0] if args else None)
            if entity in (settings["soc_entity"], "sensor.test_ev_energy", "sensor.test_ev_power"):
                forbidden_reads.append(entity)
            return getter(*args, **kwargs)

        with patch.object(base, "get_state_wrapper", side_effect=guard):
            result = resolve_recurring_session(base, now=base.now_utc)
        assert result["status"] == "blocked" and not forbidden_reads, (fault, result, forbidden_reads)


def test_recurring_connection_only_native_lease_and_revocation(base):
    """Connection-only authority still passes native replay and loses its lease on unplug."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    for fault in ("connection", "permission", "error"):
        recurring_inputs(base)
        settings = car_settings(base)
        tracker = settings.pop("home_entity")
        _set_entity(base, tracker, "not_home")
        candidate = evaluate_car_charging(base, publish=False)
        assert candidate["status"] == "candidate", candidate
        execute_car_charging_plan(base)
        assert base.car_charging_execution is not None, base.car_charging_report
        _set_entity(base, settings["relay_entity"], "on")
        publish_car_charging_slot(base)
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
        entity = settings["permission_entity"] if fault == "permission" else settings["connection_entity"]
        _set_entity(base, entity, {"permission": "off", "connection": "disconnected", "error": "4"}[fault], attributes={"retrievalstatus": "VALID"})
        publish_car_charging_slot(base)
        assert base.car_charging_execution is None, fault
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off", fault


def test_recurring_removing_home_requires_explicit_policy_reconciliation(base):
    """Changing presence policy cannot silently discard a previous session or latched fault."""
    _, store = recurring_inputs(base)
    assert resolve_recurring_session(base, now=base.now_utc)["status"] == "ready"
    before = deepcopy(store.records)
    car_settings(base).pop("home_entity")
    assert resolve_recurring_session(base, now=base.now_utc)["reason"] == "recurring_policy_changed_requires_reconciliation"
    assert store.records == before


def test_recurring_connection_only_acknowledgement_keeps_exact_event_scope(base):
    """An optional absent tracker does not broaden an explicitly acknowledged stop event."""
    _, store = recurring_inputs(base)
    settings = car_settings(base)
    settings.pop("home_entity")
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    stopped = base.now_utc + timedelta(minutes=1)
    _set_entity(base, settings["connection_entity"], "4", last_changed=stopped, last_updated=stopped, attributes={"retrievalstatus": "VALID"})
    assert resolve_recurring_session(base, now=stopped)["reason"] == "connection_not_confirmed"
    now = stopped + timedelta(minutes=1)
    settings["connection_error_acknowledgement"] = {"state": "4", "observed_at": stopped.isoformat(), "acknowledged_at": now.isoformat(), "departure": first["session"]["departure"], "session_identity": first["identity"]}
    value = resolve_recurring_session(base, now=now)
    assert value["status"] == "ready" and value["identity"] == first["identity"], value
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
    _set_entity(base, settings["connection_entity"], "4", last_changed=stopped, last_updated=now, attributes={"retrievalstatus": "VALID"})
    assert resolve_recurring_session(base, now=now)["reason"] == "connection_not_confirmed"


def test_recurring_telemetry_gap_keeps_meter_baseline_and_late_batch(base):
    """A brief unavailable report cannot rebase pending energy into an impossible new session."""
    for observe_gap in (False, True):
        _, store = recurring_inputs(base)
        settings = car_settings(base)
        settings.pop("home_entity")
        settings["connection_entity_states"] = ["connected", "charging"]
        base.car_charging_rate = [7]
        base.car_charging_plan_time = [(base.now_utc + timedelta(hours=2)).strftime("%H:%M:%S")]
        sink = cache_sink()
        entity = settings["connection_entity"]
        start = base.now_utc
        old = cache_event(sink, entity, "connected", start - timedelta(minutes=1))
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        first = resolve_recurring_session(base, now=start)
        assert first["status"] == "ready", first
        _set_entity(base, settings["relay_entity"], "on", last_changed=start + timedelta(minutes=35), last_updated=start + timedelta(minutes=35))
        old = cache_event(sink, entity, "charging", start + timedelta(minutes=36), old)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        published = start + timedelta(minutes=38, seconds=23)
        _set_entity(base, "sensor.test_ev_energy", "100.25", last_changed=published, last_updated=published, attributes={"unit_of_measurement": "kWh"})
        assert resolve_recurring_session(base, now=published + timedelta(seconds=1))["status"] == "ready"
        before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])
        gap = start + timedelta(minutes=40, seconds=18)
        old = cache_event(sink, entity, "unavailable", gap, old)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        if observe_gap:
            value = resolve_recurring_session(base, now=gap)
            assert value["status"] == "blocked" and value["reason"] == "connection_not_confirmed", value
            retained = store.records[("car_charging", "recurring_session")]["session"]
            assert retained == before
        old = cache_event(sink, entity, "charging", gap + timedelta(seconds=1), old)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        resumed = resolve_recurring_session(base, now=gap + timedelta(seconds=9))
        assert resumed["status"] == "ready" and resumed["identity"] == first["identity"], resumed
        published = start + timedelta(minutes=41, seconds=10)
        _set_entity(base, "sensor.test_ev_energy", "100.45", last_changed=published, last_updated=published, attributes={"unit_of_measurement": "kWh"})
        resumed = resolve_recurring_session(base, now=published + timedelta(seconds=1))
        assert resumed["status"] == "ready" and resumed["identity"] == first["identity"], resumed
        record = store.records[("car_charging", "recurring_session")]
        assert record["invalid"] == "" and record["session"]["meter_baseline"] == 100
        assert abs(resumed["observation"]["ev_metered_ac_kwh"] - 0.45) < 1e-9
        assert record["session"]["last_energy_progress_at"] == published.isoformat()


def test_recurring_gap_does_not_hide_a_real_unplug_or_retained_fault(base):
    """Unknown telemetry is not permission and cannot hide explicit disconnection or faults."""
    for fault in ("unplug", "retained_fault"):
        _, store = recurring_inputs(base)
        settings = car_settings(base)
        settings.pop("home_entity")
        sink = cache_sink()
        entity = settings["connection_entity"]
        old = cache_event(sink, entity, "connected", base.now_utc - timedelta(minutes=1))
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        first = resolve_recurring_session(base, now=base.now_utc)
        assert first["status"] == "ready"
        _set_entity(base, settings["relay_entity"], "on", last_changed=base.now_utc)
        stamp = base.now_utc + timedelta(seconds=5)
        old = cache_event(sink, entity, "unavailable", stamp, old)
        if fault == "unplug":
            old = cache_event(sink, entity, "disconnected", stamp + timedelta(seconds=1), old)
        else:
            store.records[("car_charging", "recurring_session")]["invalid"] = "recurring_meter_contradiction"
        old = cache_event(sink, entity, "connected", stamp + timedelta(seconds=2), old)
        base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
        result = resolve_recurring_session(base, now=stamp + timedelta(seconds=3))
        assert result["reason"] == ("recurring_new_baseline_requires_off" if fault == "unplug" else "recurring_meter_contradiction"), result


def test_recurring_unavailable_connection_revokes_lease_without_losing_energy(base):
    """A telemetry gap withdraws live authority even when its energy evidence is retained."""
    from car_charging_execute import execute_car_charging_plan, publish_car_charging_slot
    from car_charging_plan import evaluate_car_charging

    recurring_inputs(base)
    settings = car_settings(base)
    settings.pop("home_entity")
    assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
    execute_car_charging_plan(base)
    assert base.car_charging_execution is not None
    first = resolve_recurring_session(base, now=base.now_utc)
    _set_entity(base, settings["relay_entity"], "on")
    _set_entity(base, settings["connection_entity"], "unavailable", attributes={})
    publish_car_charging_slot(base)
    assert base.car_charging_execution is None
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off"
    assert first["status"] == "ready"


def test_recurring_allowlisted_stop_state_is_log_warning_only(base):
    """An explicitly eligible power-interruption status preserves the session without an error."""
    _, store = recurring_inputs(base)
    settings = car_settings(base)
    settings.pop("home_entity")
    settings["connection_warning_states"] = ["INTERRUPTED"]
    sink = cache_sink()
    entity = settings["connection_entity"]
    old = cache_event(sink, entity, "connected", base.now_utc - timedelta(minutes=1))
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])
    stopped = base.now_utc + timedelta(seconds=1)
    cache_event(sink, entity, "INTERRUPTED", stopped, old)
    base.ha_interface.dummy_items[entity] = deepcopy(sink.state_data[entity])
    with patch.object(base, "log") as log, patch.object(base, "record_status") as status:
        for seconds in (1, 2):
            value = resolve_recurring_session(base, now=stopped + timedelta(seconds=seconds))
            assert value["status"] == "ready" and value["identity"] == first["identity"], value
        assert log.call_count == 1 and log.call_args.args[0].startswith("Warn: EV configured connection warning")
        status.assert_not_called()
    retained = store.records[("car_charging", "recurring_session")]
    assert retained["invalid"] == "" and retained["session"]["meter_baseline"] == before["meter_baseline"]


def arrival_baseline_inputs(base, prior_cycle=False):
    """Reproduce independently delayed arrival fields without delivering any AC energy."""
    fixture, store = recurring_inputs(base)
    settings = car_settings(base)
    settings.pop("home_entity")
    base.car_charging_battery_size = [20]
    base.car_charging_limit = [20]
    arrival = base.now_utc - timedelta(seconds=8)
    old_soc = arrival - timedelta(minutes=16)
    _set_entity(base, settings["connection_entity"], "connected", last_changed=arrival, last_updated=arrival, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_entity"], 16, last_changed=old_soc, last_updated=old_soc, attributes={"retrievalstatus": "VALID"})
    clocks = {key: settings.pop(key) for key in ("soc_observed_at_entity", "connection_observed_at_entity")}
    if prior_cycle:
        _set_entity(base, settings["relay_entity"], "off", last_changed=base.now_utc - timedelta(seconds=1), last_updated=base.now_utc)
        _set_entity(base, "sensor.test_ev_energy", "101", last_changed=base.now_utc - timedelta(seconds=1), last_updated=base.now_utc, attributes={"unit_of_measurement": "kWh"})
    first = resolve_recurring_session(base, now=base.now_utc)
    assert first["status"] == "ready", first
    # Model a valid baseline retained by an earlier runtime, then supply real field clocks.
    settings.update(clocks)
    _set_entity(base, clocks["soc_observed_at_entity"], old_soc.isoformat())
    _set_entity(base, clocks["connection_observed_at_entity"], arrival.isoformat())
    return fixture, store, first


def current_relay_recorder_history(base, entity):
    """Build the real HA history shape for the relay snapshot currently in the test cache."""
    relay = base.get_state_wrapper(entity_id=entity, raw=True, refresh=False)
    return [[{"entity_id": entity, **{key: relay[key].isoformat() for key in ("last_changed", "last_updated")}, "state": relay["state"]}]]


def idle_arrival_history(base, relay, relay_history=None):
    """Supply independent relay and energy histories, with an explicit meter anchor and endpoint."""
    energy = car_settings(base)["recurring_session"]["energy_entity"]
    start = base.now_utc - timedelta(hours=12)
    units = {"unit_of_measurement": "kWh"}
    _set_entity(base, energy, "100", attributes=units, last_changed=start, last_updated=base.now_utc)
    row = {"entity_id": energy, "state": "100", "attributes": units, "last_changed": start.isoformat(), "last_updated": start.isoformat()}
    if relay_history is None:
        latest = current_relay_recorder_history(base, relay)[0][0]
        relay_history = [[{**latest, "last_updated": latest["last_changed"]}, latest]]
    histories = {relay: relay_history, energy: [[row, {**row, "last_updated": base.now_utc.isoformat()}]]}
    return lambda entity, *args, **kwargs: histories[entity]


def test_recurring_delayed_lower_arrival_soc_before_delivery(base):
    """A post-arrival lower reading corrects a pre-arrival baseline before energising."""
    (_, writes, _, _), store, first = arrival_baseline_inputs(base)
    settings = car_settings(base)
    before = deepcopy(store.records[("car_charging", "recurring_session")]["session"])
    observed = base.now_utc + timedelta(seconds=107)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_observed_at_entity"], (base.now_utc - timedelta(seconds=7)).isoformat(), last_changed=observed, last_updated=observed)
    current = resolve_recurring_session(base, now=observed)
    assert current["status"] == "ready", current
    assert current["identity"] == first["identity"] and current["observation"]["ev_soc"] == 12.6
    saved = store.records[("car_charging", "recurring_session")]
    assert saved["invalid"] == "" and saved["session"]["initial_kwh"] == saved["session"]["anchor_kwh"] == 12.6
    for key in ("identity", "started_at", "meter_baseline", "last_energy", "anchor_energy", "home_transition"):
        assert saved["session"][key] == before[key], key
    assert not writes
    # A restart-like storage read and a later real energy batch retain the corrected anchor.
    restored = RecurringStorage()
    restored.records = deepcopy(store.records)
    base.components = SimpleNamespace(get_component=lambda name: restored)
    later = observed + timedelta(minutes=5)
    _set_entity(base, "sensor.test_ev_energy", "100.5", last_changed=later, last_updated=later, attributes={"unit_of_measurement": "kWh"})
    progress = resolve_recurring_session(base, now=later)
    assert progress["status"] == "ready", progress
    assert abs(progress["observation"]["ev_soc"] - (12.6 + 0.5 * base.car_charging_loss)) < 1e-9


def test_recurring_arrival_correction_cannot_hide_delivery_or_newer_baseline(base):
    """A lower reading remains a fault without complete evidence of an idle stale baseline."""
    for fault in ("relay_on", "relay_cycled", "power", "energy", "post_arrival_baseline", "stale_update", "higher_soc", "invalid_quality"):
        _, store, _ = arrival_baseline_inputs(base)
        settings = car_settings(base)
        started = base.now_utc
        observed = started + timedelta(seconds=107)
        value, quality = 12.6, "VALID"
        if fault == "relay_on":
            _set_entity(base, settings["relay_entity"], "on", last_changed=started + timedelta(seconds=1), last_updated=observed)
        elif fault == "relay_cycled":
            _set_entity(base, settings["relay_entity"], "off", last_changed=started + timedelta(seconds=30), last_updated=observed)
        elif fault == "power":
            _set_entity(base, "sensor.test_ev_power", "0.1", last_changed=observed, last_updated=observed, attributes={"unit_of_measurement": "kW"})
        elif fault == "energy":
            _set_entity(base, "sensor.test_ev_energy", "100.1", last_changed=observed, last_updated=observed, attributes={"unit_of_measurement": "kWh"})
        elif fault == "post_arrival_baseline":
            record = store.records[("car_charging", "recurring_session")]
            record["session"]["anchor_soc_at"] = started.isoformat()
        elif fault == "higher_soc":
            value = 19
        elif fault == "invalid_quality":
            quality = "INVALID"
        _set_entity(base, settings["soc_entity"], value, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": quality})
        now = observed + timedelta(seconds=181) if fault == "stale_update" else observed
        current = resolve_recurring_session(base, now=now)
        assert current["status"] == "blocked", (fault, current)
        assert store.records[("car_charging", "recurring_session")]["session"]["initial_kwh"] == 16, fault


def test_recurring_arrival_correction_does_not_clear_retained_fault(base):
    """A persisted SOC fault still requires evidence-backed reconciliation, not a lower sample."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records[("car_charging", "recurring_session")]["invalid"] = "recurring_soc_contradiction"
    before = deepcopy(store.records)
    observed = base.now_utc + timedelta(seconds=107)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    assert resolve_recurring_session(base, now=observed)["reason"] == "recurring_soc_contradiction"
    assert store.records == before


def test_recurring_arrival_correction_rejects_cycle_before_first_baseline(base):
    """An unchanged counter since a late baseline cannot hide delivery since connection."""
    _, store, _ = arrival_baseline_inputs(base, prior_cycle=True)
    settings = car_settings(base)
    observed = base.now_utc + timedelta(seconds=107)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_observed_at_entity"], observed.isoformat(), last_changed=observed, last_updated=observed)
    current = resolve_recurring_session(base, now=observed)
    assert current.get("reason") == "recurring_soc_contradiction", current
    assert store.records[("car_charging", "recurring_session")]["session"]["initial_kwh"] == 16


def test_recurring_arrival_correction_waits_for_physical_clock(base):
    """A fresh HA publication cannot turn an older physical reading into arrival evidence."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    observed = base.now_utc + timedelta(seconds=107)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    # The clock still describes the old sample, including the template update race.
    pending = resolve_recurring_session(base, now=observed)
    assert pending["status"] == "blocked" and pending["reason"] == "recurring_arrival_soc_pending", pending
    saved = store.records[("car_charging", "recurring_session")]
    assert saved["invalid"] == "" and saved["session"]["initial_kwh"] == 16
    _set_entity(base, settings["soc_observed_at_entity"], (base.now_utc - timedelta(seconds=7)).isoformat(), last_changed=observed, last_updated=observed)
    current = resolve_recurring_session(base, now=observed)
    assert current["status"] == "ready" and current["observation"]["ev_soc"] == 12.6, current


def test_recurring_new_arrival_waits_before_granting_energy_authority(base):
    """Let the coherent arrival fields settle before an old positive SOC can start charging."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    store.records.clear()
    current = resolve_recurring_session(base, now=base.now_utc)
    assert current["status"] == "blocked" and current["reason"] == "recurring_arrival_soc_pending", current
    assert not store.records[("car_charging", "recurring_session")]["active"] and not writes
    observed = base.now_utc + timedelta(seconds=107)
    settings = car_settings(base)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_observed_at_entity"], (base.now_utc - timedelta(seconds=7)).isoformat(), last_changed=observed, last_updated=observed)
    ready = resolve_recurring_session(base, now=observed)
    assert ready["status"] == "ready" and ready["observation"]["ev_soc"] == 12.6 and not writes, ready


def test_recurring_arrival_clock_failures_preserve_evidence(base):
    """Missing, naive, future or physically stale times cannot rewrite arrival evidence."""
    for fault in ("missing_mapping", "unavailable", "naive", "future", "stale"):
        _, store, _ = arrival_baseline_inputs(base)
        settings = car_settings(base)
        observed = base.now_utc + timedelta(seconds=107)
        _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
        entity = settings["soc_observed_at_entity"]
        if fault == "missing_mapping":
            settings.pop("soc_observed_at_entity")
        elif fault == "unavailable":
            _set_entity(base, entity, "unavailable")
        elif fault == "naive":
            _set_entity(base, entity, observed.replace(tzinfo=None).isoformat())
        elif fault == "future":
            _set_entity(base, entity, (observed + timedelta(seconds=1)).isoformat())
        else:
            _set_entity(base, settings["connection_observed_at_entity"], (base.now_utc - timedelta(hours=1)).isoformat())
            _set_entity(base, entity, (base.now_utc - timedelta(minutes=59)).isoformat())
        current = resolve_recurring_session(base, now=observed)
        assert current.get("reason") == "recurring_arrival_soc_pending", (fault, current)
        saved = store.records[("car_charging", "recurring_session")]
        assert saved["invalid"] == "" and saved["session"]["initial_kwh"] == 16 and saved["session"]["meter_baseline"] == 100, fault


def test_recurring_stable_preconnection_soc_is_estimated_not_a_deadlock(base):
    """A change-only vehicle can retain its idle pre-plug reading after the settling interval."""
    _, store, _ = arrival_baseline_inputs(base)
    store.records.clear()
    later = base.now_utc + timedelta(seconds=181)
    ready = resolve_recurring_session(base, now=later)
    assert ready["status"] == "ready" and ready["observation"]["ev_soc"] == 16, ready
    assert ready["observation"]["ev_soc_is_estimate"] and ready["observation"]["soc_observation_age_minutes"] > 16


def test_recurring_preconnection_baseline_rejects_genuine_relay_cycle(base):
    """A genuine post-arrival ON→OFF relay cycle still blocks the estimated baseline."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records.clear()
    connected = base.now_utc - timedelta(minutes=5)
    _set_entity(base, settings["connection_observed_at_entity"], connected.isoformat())
    relay_on = connected + timedelta(seconds=30)
    relay_off = connected + timedelta(seconds=60)
    _set_entity(
        base,
        settings["relay_entity"],
        "off",
        last_changed=relay_off,
        last_updated=base.now_utc,
        attributes={
            "value_last_changed": relay_off.isoformat(),
            "value_history": [{"state": "on", "at": relay_on.isoformat()}, {"state": "off", "at": relay_off.isoformat()}],
        },
    )
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    later = base.now_utc + timedelta(seconds=181)
    history = [
        {"entity_id": settings["relay_entity"], "state": "off", "last_changed": (connected - timedelta(minutes=1)).isoformat(), "last_updated": (connected - timedelta(minutes=1)).isoformat()},
        {"entity_id": settings["relay_entity"], "state": "on", "last_changed": relay_on.isoformat(), "last_updated": relay_on.isoformat()},
        {"entity_id": settings["relay_entity"], "state": "off", "last_changed": relay_off.isoformat(), "last_updated": base.now_utc.isoformat()},
    ]
    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True) as recorder:
        current = resolve_recurring_session(base, now=later)
    recorder.assert_called_once()
    assert current.get("reason") == "recurring_arrival_soc_pending", current
    assert not store.records[("car_charging", "recurring_session")]["active"]


def test_recurring_recent_lower_preplug_sample_is_only_an_estimate(base):
    """A lower idle arrival estimate never becomes fictitious measured completion."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    observed = base.now_utc + timedelta(seconds=107)
    _set_entity(base, settings["soc_entity"], 12.6, last_changed=observed, last_updated=observed, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_observed_at_entity"], (base.now_utc - timedelta(seconds=9)).isoformat(), last_changed=observed, last_updated=observed)
    ready = resolve_recurring_session(base, now=observed)
    assert ready["status"] == "ready" and ready["observation"]["ev_soc"] == 12.6, ready
    assert ready["observation"]["ev_soc_is_estimate"] and not ready["observation"]["observed_target_met"]
    assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100


def test_recurring_preconnection_soc_opt_in_uses_retained_value_as_estimate(base):
    """The household opt-in accepts an old numeric value without promoting its republish."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    source_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
    connected_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["connection_observed_at_entity"]]["state"])
    _set_entity(base, settings["soc_entity"], 16, last_changed=source_at, last_updated=base.now_utc, attributes={"retrievalstatus": "VALID"})
    store.records.clear()

    conservative = resolve_recurring_session(base, now=base.now_utc)
    assert conservative["reason"] == "recurring_arrival_soc_pending", conservative
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    with patch.object(base.ha_interface, "get_history_window", side_effect=idle_arrival_history(base, settings["relay_entity"]), create=True):
        estimated = resolve_recurring_session(base, now=base.now_utc)
    assert estimated["status"] == "ready", estimated
    assert estimated["observation"]["ev_soc"] == 16
    assert estimated["observation"]["ev_soc_source"] == "preconnection_vehicle_soc_estimate"
    assert estimated["observation"]["ev_soc_is_estimate"] is True
    assert estimated["observation"]["observed_target_met"] is False
    assert datetime.fromisoformat(estimated["observation"]["soc_observed_at"]) == source_at
    assert estimated["observation"]["soc_observation_age_minutes"] > 15
    session = store.records[("car_charging", "recurring_session")]["session"]
    assert session["initial_kwh"] == 16
    assert session["soc_observed_at"] == source_at.isoformat()
    assert source_at < connected_at < base.now_utc

    from car_charging_plan import evaluate_car_charging

    candidate = evaluate_car_charging(base, publish=False)
    assert candidate["ev_initial_state"]["ev_soc_kwh"] == 16
    assert candidate["ev_initial_state"]["ev_soc_source"] == "preconnection_vehicle_soc_estimate"
    assert candidate["confirmed_observation"]["ev_soc"] == 16
    assert candidate["confirmed_observation"]["soc_observed_at"] == source_at.isoformat()
    assert candidate["confirmed_observation"]["observed_target_met"] is False


def test_recurring_preconnection_estimate_accepts_restored_off_republication(base):
    """A restored OFF publication is not a relay cycle when independent idle gates pass."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records.clear()
    connected = base.now_utc - timedelta(minutes=5)
    relay_republished = base.now_utc - timedelta(seconds=20)
    relay_state_changed = connected - timedelta(minutes=1)
    _set_entity(base, settings["connection_observed_at_entity"], connected.isoformat())
    _set_entity(
        base,
        settings["connection_entity"],
        "connected",
        last_changed=relay_state_changed - timedelta(minutes=1),
        last_updated=base.now_utc,
        attributes={"retrievalstatus": "VALID"},
    )
    _set_entity(
        base,
        settings["relay_entity"],
        "off",
        last_changed=relay_state_changed,
        last_updated=relay_republished,
        attributes={"value_history": [{"state": "off", "at": relay_republished.isoformat()}]},
    )
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    history = [
        {
            "entity_id": settings["relay_entity"],
            "state": "off",
            "last_changed": relay_state_changed.isoformat(),
            "last_updated": relay_state_changed.isoformat(),
        },
        {
            "entity_id": settings["relay_entity"],
            "state": "off",
            "last_changed": relay_state_changed.isoformat(),
            "last_updated": relay_republished.isoformat(),
        },
    ]
    with patch.object(base.ha_interface, "get_history_window", side_effect=idle_arrival_history(base, settings["relay_entity"], [history]), create=True):
        ready = resolve_recurring_session(base, now=base.now_utc)

    assert ready["status"] == "ready", ready
    assert ready["observation"]["ev_soc"] == 16
    assert ready["observation"]["ev_soc_source"] == "preconnection_vehicle_soc_estimate"
    assert ready["observation"]["ev_soc_is_estimate"] is True
    assert ready["observation"]["observed_target_met"] is False
    source_soc_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
    assert ready["observation"]["soc_observed_at"] == source_soc_at.isoformat()
    record = store.records[("car_charging", "recurring_session")]
    assert record["session"]["initial_kwh"] == 16 and record["invalid"] == ""
    assert not writes


def test_recurring_preconnection_estimate_rejects_incomplete_relay_history(base):
    """An old OFF anchor cannot prove the Recorder covered the current publication."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records.clear()
    connected = base.now_utc - timedelta(minutes=5)
    relay_republished = base.now_utc - timedelta(seconds=20)
    _set_entity(base, settings["connection_observed_at_entity"], connected.isoformat())
    _set_entity(
        base,
        settings["relay_entity"],
        "off",
        last_changed=relay_republished,
        last_updated=base.now_utc,
        attributes={"value_history": [{"state": "off", "at": relay_republished.isoformat()}]},
    )
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    history = [
        {
            "entity_id": settings["relay_entity"],
            "state": "off",
            "last_changed": (connected - timedelta(minutes=1)).isoformat(),
            "last_updated": (connected - timedelta(minutes=1)).isoformat(),
        }
    ]

    with patch.object(base.ha_interface, "get_history_window", return_value=[history], create=True):
        result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "blocked" and result["reason"] == "recurring_arrival_soc_pending", result
    record = store.records[("car_charging", "recurring_session")]
    assert record["session"] is None and not record["active"]
    assert not writes

    gap_history = [
        history[0],
        {
            "entity_id": settings["relay_entity"],
            "state": "unavailable",
            "last_changed": (connected + timedelta(minutes=1)).isoformat(),
            "last_updated": (connected + timedelta(minutes=1)).isoformat(),
        },
        {
            "entity_id": settings["relay_entity"],
            "state": "off",
            "last_changed": relay_republished.isoformat(),
            "last_updated": base.now_utc.isoformat(),
        },
    ]
    with patch.object(base.ha_interface, "get_history_window", return_value=[gap_history], create=True):
        gap_result = resolve_recurring_session(base, now=base.now_utc)

    assert gap_result["status"] == "blocked" and gap_result["reason"] == "recurring_arrival_soc_pending", gap_result
    assert not store.records[("car_charging", "recurring_session")]["active"]
    assert not writes

    silent_gap_history = [
        history[0],
        {
            "entity_id": settings["relay_entity"],
            "state": "off",
            "last_changed": relay_republished.isoformat(),
            "last_updated": base.now_utc.isoformat(),
        },
    ]
    with patch.object(base.ha_interface, "get_history_window", return_value=[silent_gap_history], create=True):
        silent_gap_result = resolve_recurring_session(base, now=base.now_utc)

    assert silent_gap_result["status"] == "blocked" and silent_gap_result["reason"] == "recurring_arrival_soc_pending", silent_gap_result
    assert not store.records[("car_charging", "recurring_session")]["active"]
    assert not writes

    # A device reload republishes BOTH its relay and cumulative meter. Only
    # corroborating equal meter readings across the whole interval clear it.
    entity = settings["recurring_session"]["energy_entity"]
    _set_entity(base, entity, "100", attributes={"unit_of_measurement": "kWh"}, last_changed=relay_republished, last_updated=base.now_utc)
    for first, last, expected in (("99", "100", "blocked"), ("unknown", "100", "blocked"), ("100", "100", "ready")):
        readings = [{**r, "entity_id": entity, "state": v, "attributes": {"unit_of_measurement": "kWh"}} for r, v in zip(silent_gap_history, (first, last))]
        histories = {entity: [readings], settings["relay_entity"]: [silent_gap_history]}
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *a, **kw: histories[name], create=True):
            decision = resolve_recurring_session(base, now=base.now_utc)
        assert decision["status"] == expected, decision
    assert decision["observation"]["ev_soc_is_estimate"] and not writes


def test_recurring_preconnection_estimate_requires_history_when_relay_is_unchanged(base):
    """An old relay timestamp cannot substitute for missing Recorder evidence."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records.clear()
    connected = base.now_utc - timedelta(minutes=5)
    unchanged_off = connected - timedelta(minutes=1)
    _set_entity(base, settings["connection_observed_at_entity"], connected.isoformat())
    _set_entity(base, settings["relay_entity"], "off", last_changed=unchanged_off, last_updated=unchanged_off)
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    with patch.object(base.ha_interface, "get_history_window", return_value=None, create=True) as recorder:
        result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "blocked" and result["reason"] == "recurring_arrival_soc_pending", result
    recorder.assert_called_once()
    assert store.records[("car_charging", "recurring_session")]["session"] is None
    assert not store.records[("car_charging", "recurring_session")]["active"]
    assert not writes


def test_recurring_unchanged_off_cannot_hide_counter_progress(base):
    """Unchanged OFF and zero power cannot erase metered delivery or substitute for missing interval evidence."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    store.records.clear()
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    relay = settings["relay_entity"]
    energy = settings["recurring_session"]["energy_entity"]
    anchor = base.now_utc - timedelta(minutes=10)
    _set_entity(base, relay, "off", last_changed=anchor, last_updated=anchor)
    _set_entity(base, energy, "100", attributes={"unit_of_measurement": "kWh"}, last_changed=anchor, last_updated=base.now_utc)
    relay_history = current_relay_recorder_history(base, relay)
    before = {"entity_id": energy, "state": "100", "attributes": {"unit_of_measurement": "kWh"}, "last_changed": anchor.isoformat(), "last_updated": anchor.isoformat()}
    after = {**before, "last_updated": base.now_utc.isoformat()}
    for rows in (
        [{**before, "state": "99.99"}, {**after, "last_changed": after["last_updated"]}],
        [before, {**after, "state": "101"}, after],
        [before, {**after, "state": "unavailable"}, after],
        [before],
        [after],
        [],
    ):
        if rows:
            _set_entity(base, energy, "100", attributes=before["attributes"], last_changed=datetime.fromisoformat(rows[-1]["last_changed"]), last_updated=datetime.fromisoformat(rows[-1]["last_updated"]))
        histories = {relay: relay_history, energy: [rows]}
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *args, **kwargs: histories[name], create=True):
            decision = resolve_recurring_session(base, now=base.now_utc)
        assert decision.get("reason") == "recurring_arrival_soc_pending", (rows, decision)
        assert not store.records[("car_charging", "recurring_session")]["active"] and not writes

    # Even matching history/cache cannot make an old endpoint a recent observation.
    histories = {relay: relay_history, energy: [[before, after]]}
    _set_entity(base, energy, "100", attributes=before["attributes"], last_changed=anchor, last_updated=base.now_utc)
    with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *args, **kwargs: histories[name], create=True):
        decision = resolve_recurring_session(base, now=base.now_utc + timedelta(minutes=11))
    assert decision.get("reason") == "recurring_arrival_soc_pending", decision
    assert not store.records[("car_charging", "recurring_session")]["active"] and not writes


def test_recurring_flat_meter_must_remain_in_one_reset_cycle(base):
    """Equal AC totals are not equivalent if Recorder or the cached endpoint indicates another meter cycle."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    relay = settings["relay_entity"]
    energy = settings["recurring_session"]["energy_entity"]
    anchor = base.now_utc - timedelta(minutes=10)
    middle = base.now_utc - timedelta(seconds=3)
    old = (anchor - timedelta(days=1)).isoformat()
    reset = middle.isoformat()
    _set_entity(base, relay, "off", last_changed=anchor, last_updated=anchor)
    units = {"unit_of_measurement": "kWh"}
    for cycles, cached, expected in (
        ((old, reset, reset), reset, "blocked"),
        ((old, reset, old), old, "blocked"),
        ((old, old, old), reset, "blocked"),
        ((None, old, old), old, "blocked"),
        ((old, None, old), old, "blocked"),
        ((reset, reset, reset), reset, "blocked"),
        (("unknown",) * 3, "unknown", "blocked"),
        ((old,) * 3, old, "ready"),
        ((None,) * 3, None, "ready"),
    ):
        store.records.clear()
        rows = []
        for epoch, updated in zip(cycles, (anchor, middle, base.now_utc)):
            attrs = units if epoch is None else {**units, "last_reset": epoch}
            rows.append({"entity_id": energy, "state": "100", "attributes": attrs, "last_changed": anchor.isoformat(), "last_updated": updated.isoformat()})
        attrs = units if cached is None else {**units, "last_reset": cached}
        _set_entity(base, energy, "100", attributes=attrs, last_changed=anchor, last_updated=base.now_utc)
        history = {energy: [rows], relay: current_relay_recorder_history(base, relay)}
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *args, **kwargs: history[name], create=True):
            decision = resolve_recurring_session(base, now=base.now_utc)
        assert decision["status"] == expected, (cycles, cached, decision["status"])
        if expected == "blocked":
            assert decision["reason"] == "recurring_arrival_soc_pending"
            assert not store.records[("car_charging", "recurring_session")]["active"]
        else:
            assert decision["observation"]["ev_soc_is_estimate"] and not decision["observation"]["observed_target_met"]
        assert not writes


def test_recurring_preconnection_soc_opt_in_accepts_a_real_zero(base):
    """A valid numeric zero is an estimate, not missing data or measured completion."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    source_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
    _set_entity(base, settings["soc_entity"], 0, last_changed=source_at, last_updated=base.now_utc, attributes={"retrievalstatus": "VALID"})
    store.records.clear()
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    with patch.object(base.ha_interface, "get_history_window", side_effect=idle_arrival_history(base, settings["relay_entity"]), create=True):
        result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "ready", result
    assert result["observation"]["ev_soc"] == 0
    assert result["observation"]["ev_soc_is_estimate"] is True
    assert result["observation"]["observed_target_met"] is False
    assert datetime.fromisoformat(result["observation"]["soc_observed_at"]) == source_at
    assert store.records[("car_charging", "recurring_session")]["session"]["initial_kwh"] == 0


def test_recurring_preconnection_soc_opt_in_rejects_invalid_values_and_clocks(base):
    """Unknown, invalid, out-of-range or untimed SOC never becomes an estimated zero."""
    from unit_test import create_predbat

    for fault in ("unknown", "unavailable", "nonnumeric", "over_100", "missing_clock", "future_clock"):
        candidate = create_predbat()
        _, store, _ = arrival_baseline_inputs(candidate)
        settings = car_settings(candidate)
        source_at = datetime.fromisoformat(candidate.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
        if fault in ("unknown", "unavailable", "nonnumeric", "over_100"):
            value = {"unknown": "unknown", "unavailable": "unavailable", "nonnumeric": "not-a-number", "over_100": 101}[fault]
            _set_entity(candidate, settings["soc_entity"], value, last_changed=source_at, last_updated=candidate.now_utc, attributes={"retrievalstatus": "VALID"})
        elif fault == "missing_clock":
            settings.pop("soc_observed_at_entity")
        else:
            _set_entity(candidate, settings["soc_observed_at_entity"], (candidate.now_utc + timedelta(seconds=1)).isoformat())
        store.records.clear()
        candidate.args["car_charging_use_preconnection_soc_estimate"] = True

        result = resolve_recurring_session(candidate, now=candidate.now_utc)

        assert result["status"] == "blocked", (fault, result)
        expected_reason = "recurring_arrival_soc_pending" if fault in ("missing_clock", "future_clock") else "recurring_observation_invalid"
        assert result["reason"] == expected_reason, (fault, result)
        record = store.records[("car_charging", "recurring_session")]
        assert record["session"] is None and not record["active"], (fault, record)


def test_recurring_old_full_preconnection_soc_is_not_observed_completion(base):
    """An old 100% value may seed an estimate but cannot prove the target was reached."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    settings["soc_entity_unit"] = "%"
    source_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
    _set_entity(base, settings["soc_entity"], 100, last_changed=source_at, last_updated=source_at, attributes={"retrievalstatus": "VALID"})
    _set_entity(base, settings["soc_observed_at_entity"], source_at.isoformat())
    store.records.clear()
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    with patch.object(base.ha_interface, "get_history_window", side_effect=idle_arrival_history(base, settings["relay_entity"]), create=True):
        result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "ready", result
    assert result["observation"]["ev_soc"] == 20
    assert result["observation"]["ev_soc_is_estimate"] is True
    assert result["observation"]["observed_target_met"] is False
    assert result["observation"]["soc_observed_at"] == source_at.isoformat()
    assert store.records[("car_charging", "recurring_session")]["session"]["assessment"]["observed_target_met"] is False

    from car_charging_plan import evaluate_car_charging

    report = evaluate_car_charging(base, publish=False)
    assert report["confirmed_observation"]["ev_soc"] == 20
    assert report["confirmed_observation"]["ev_soc_is_estimate"] is True
    assert report["confirmed_observation"]["observed_target_met"] is False


def test_recurring_preconnection_estimate_keeps_the_configured_target(base):
    """The opt-in seeds SOC only; the household's lower charge target remains in force."""
    _, store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    settings["soc_entity_unit"] = "%"
    base.car_charging_limit = [10]
    source_at = datetime.fromisoformat(base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"])
    _set_entity(base, settings["soc_entity"], 40, last_changed=source_at, last_updated=source_at, attributes={"retrievalstatus": "VALID"})
    store.records.clear()
    base.args["car_charging_use_preconnection_soc_estimate"] = True

    with patch.object(base.ha_interface, "get_history_window", side_effect=idle_arrival_history(base, settings["relay_entity"]), create=True):
        result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "ready", result
    assert result["observation"]["ev_soc"] == 8
    assert result["observation"]["observed_target_met"] is False
    assert store.records[("car_charging", "recurring_session")]["session"]["assessment"]["shortfall_kwh"] == 2


def test_recurring_preconnection_soc_opt_in_does_not_bypass_other_gates(base):
    """The arrival estimate cannot waive connection, permission, power, counter or fault checks."""
    from unit_test import create_predbat

    expected_reasons = {
        "connection": "connection_not_confirmed",
        "permission": "permission_not_granted",
        "power": "recurring_new_baseline_requires_off",
        "counter": "recurring_meter_contradiction",
        "fault": "recurring_meter_contradiction",
        "authorization": "recurring_not_authorised",
    }
    for fault, expected_reason in expected_reasons.items():
        candidate = create_predbat()
        _, store, _ = arrival_baseline_inputs(candidate)
        settings = car_settings(candidate)
        candidate.args["car_charging_use_preconnection_soc_estimate"] = True
        if fault in ("connection", "permission", "power", "authorization"):
            store.records.clear()
        if fault == "connection":
            _set_entity(candidate, settings["connection_entity"], "disconnected", attributes={"retrievalstatus": "VALID"})
        elif fault == "permission":
            _set_entity(candidate, settings["permission_entity"], "off")
        elif fault == "power":
            _set_entity(candidate, "sensor.test_ev_power", "0.1", attributes={"unit_of_measurement": "kW"})
        elif fault == "counter":
            _set_entity(candidate, "sensor.test_ev_energy", "90", attributes={"unit_of_measurement": "kWh"})
        elif fault == "fault":
            store.records[("car_charging", "recurring_session")]["invalid"] = "recurring_meter_contradiction"
        else:
            settings["execution_authorised"] = False

        result = resolve_recurring_session(candidate, settings=settings, now=candidate.now_utc)

        assert result["status"] == "blocked" and result["reason"] == expected_reason, (fault, result)

    candidate = create_predbat()
    _, _, settings, store, _, _ = stopped_recurring_meter_inputs(candidate, unplugged_state=None)
    candidate.args["car_charging_use_preconnection_soc_estimate"] = True

    recovery = resolve_recurring_session(candidate, settings=settings, now=datetime(2026, 12, 11, 0, 55, tzinfo=timezone.utc))

    assert recovery["reason"] == "recurring_unplugged_state_required", recovery
    assert store.records[("car_charging", "recurring_session")]["invalid"] == "recurring_meter_stopped"


def test_recurring_preconnection_soc_option_requires_a_boolean(base):
    """A truthy string cannot silently opt a household into retained-SOC estimates."""
    recurring_inputs(base)
    base.args["car_charging_use_preconnection_soc_estimate"] = "true"

    result = resolve_recurring_session(base, now=base.now_utc)

    assert result["status"] == "blocked"
    assert result["reason"] == "recurring_preconnection_soc_estimate_invalid"


def test_silent_idle_arrival_needs_continuous_off_lease(base):
    """A change-only breaker and an independently renewed OFF lease can anchor an estimated first session."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    relay = settings["relay_entity"]
    energy = settings["recurring_session"]["energy_entity"]
    power = settings["recurring_session"]["power_entity"]
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    start = (base.now_utc - timedelta(minutes=12)).replace(microsecond=0)
    anchor = start - timedelta(hours=5)
    _set_entity(base, settings["connection_observed_at_entity"], start.isoformat())
    _set_entity(base, settings["soc_entity"], 0, attributes={"retrievalstatus": "VALID"})
    histories = {}
    for entity, state, unit in ((relay, "off", None), (energy, "100", "kWh"), (power, "0", "kW"), (lease, "off", None)):
        attrs = {"unit_of_measurement": unit} if unit else {}
        _set_entity(base, entity, state, attributes=attrs, last_changed=anchor, last_updated=anchor)
        histories[entity] = [[dict(entity_id=entity, state=state, attributes=attrs, last_changed=start.isoformat(), last_updated=start.isoformat())]]
    for minutes in (5, 10):
        histories[lease][0].append({**histories[lease][0][0], "last_changed": anchor.isoformat(), "last_updated": (start + timedelta(minutes=minutes)).isoformat()})
    for fault in ("live_on", "recorder_lag", "changed", "lease", "gap", "meter", "relay", "power", "reset", "missing", None):
        store.records.clear()
        rows = deepcopy(histories)
        live_updated = start + timedelta(minutes=11 if fault == "recorder_lag" else 10)
        live_changed = live_updated if fault in ("live_on", "changed") else anchor
        _set_entity(base, lease, "on" if fault == "live_on" else "off", last_changed=live_changed, last_updated=live_updated)
        if fault == "lease":
            rows[lease][0][1]["state"] = "on"
        elif fault == "gap":
            rows[lease][0] = rows[lease][0][:1]
        elif fault == "reset":
            rows[energy][0][0]["attributes"]["last_reset"] = anchor.isoformat()
        elif fault == "missing":
            rows[power] = []
        elif fault in ("meter", "relay", "power"):
            entity, state = {"meter": (energy, "100.01"), "relay": (relay, "on"), "power": (power, "0.5")}[fault]
            rows[entity][0].append({**rows[entity][0][0], "state": state, "last_updated": base.now_utc.isoformat()})
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *args, **kwargs: rows[name]):
            result = resolve_recurring_session(base, now=base.now_utc)
        if fault:
            assert result.get("reason") == "recurring_arrival_soc_pending", (fault, result)
            assert not store.records[("car_charging", "recurring_session")]["active"]
        else:
            assert result["status"] == "ready", result
            assert result["observation"]["ev_soc_is_estimate"] and result["observation"]["ev_soc"] == 0
            assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
        assert not writes


def test_arrival_after_idle_recorder_restart(base):
    """A single aligned restore is not a new measurement; independent OFF renewals must span it."""
    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    settings = car_settings(base)
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    relay = settings["relay_entity"]
    energy = settings["recurring_session"]["energy_entity"]
    power = settings["recurring_session"]["power_entity"]
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    now = base.now_utc.replace(microsecond=0)
    start = now - timedelta(minutes=112)
    measured = start - timedelta(seconds=325)
    restored = start + timedelta(minutes=92, seconds=30)
    recovered = restored + timedelta(seconds=118)
    renewed = restored + timedelta(seconds=22)
    _set_entity(base, settings["connection_observed_at_entity"], start.isoformat())
    _set_entity(base, settings["soc_observed_at_entity"], measured.isoformat())
    _set_entity(base, settings["soc_entity"], 0, attributes={"retrievalstatus": "VALID"})
    histories = {}
    for entity, state, unit, stamp in ((relay, "off", None, restored), (energy, "100", "kWh", restored + timedelta(milliseconds=2)), (power, "0", "kW", recovered), (lease, "off", None, renewed)):
        attrs = {"unit_of_measurement": unit} if unit else {}
        _set_entity(base, entity, state, attributes=attrs, last_changed=stamp, last_updated=now - timedelta(minutes=2) if entity == lease else stamp)
        anchor = dict(entity_id=entity, state=state, attributes=attrs, last_changed=start.isoformat(), last_updated=start.isoformat())
        histories[entity] = [[anchor, {**anchor, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()}]]
    histories[power][0].insert(1, {**histories[power][0][0], "state": "unknown", "last_changed": restored.isoformat(), "last_updated": restored.isoformat()})
    for minute in range(5, 111, 5):
        updated = start + timedelta(minutes=minute)
        changed = renewed if updated > renewed else start - timedelta(hours=5)
        histories[lease][0].append({**histories[lease][0][0], "last_changed": changed.isoformat(), "last_updated": updated.isoformat()})
    histories[lease][0].sort(key=lambda row: row["last_updated"])
    for fault in ("relay", "energy", "reset", "power", "gap", "lease", "lag", "missing", "extra", "unrelated", "cache", None):
        store.records.clear()
        rows = deepcopy(histories)
        if fault == "relay":
            rows[relay][0][0]["state"] = "on"
        elif fault == "energy":
            rows[energy][0][0]["state"] = "99.99"
        elif fault == "reset":
            rows[energy][0][0]["attributes"]["last_reset"] = measured.isoformat()
        elif fault == "power":
            rows[power][0][1]["state"] = "0.5"
        elif fault == "gap":
            del rows[lease][0][3:5]
        elif fault == "lease":
            rows[lease][0][3]["state"] = "on"
        elif fault == "lag":
            rows[lease][0].pop()
        elif fault == "missing":
            rows[power] = []
        elif fault == "extra":
            rows[relay][0].append(rows[relay][0][-1])
        elif fault == "unrelated":
            rows[power][0][1]["last_changed"] = (restored - timedelta(minutes=2)).isoformat()
        history = [{"at": (start + timedelta(minutes=4)).isoformat(), "state": "on"}] if fault == "cache" else []
        _set_entity(base, relay, "off", last_changed=restored, last_updated=restored, attributes={"value_history": history})
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda name, *args, **kwargs: rows[name]):
            result = resolve_recurring_session(base, now=now)
        if fault:
            assert result.get("reason") == "recurring_arrival_soc_pending", (fault, result)
        else:
            assert result["status"] == "ready", result
            assert result["observation"]["ev_soc_is_estimate"] and result["observation"]["ev_soc"] == 0
            assert store.records[("car_charging", "recurring_session")]["session"]["meter_baseline"] == 100
        assert not writes


def test_blocked_arrival_publishes_only_conditional_demand(base):
    """A retained 16% sizes a tariff forecast, not an executable window or a metered delivery."""
    from car_charging_plan import evaluate_car_charging
    from car_charging_publish import car_plan_attributes

    (_, writes, _, _), store, _ = arrival_baseline_inputs(base)
    store.records.clear()
    settings = car_settings(base)
    base.args["car_charging_use_preconnection_soc_estimate"] = True
    base.args["timezone"] = "Europe/Madrid"
    settings.update(soc_entity_unit="%", ev_charging_priority="cost")
    base.car_charging_battery_size = [19.53]
    base.car_charging_limit = [19.53]
    base.car_charging_loss = 0.92
    base.car_charging_rate = [6.77]
    base.forecast_minutes = 360
    base.car_charging_plan_time = [(base.now_utc + timedelta(hours=5)).astimezone(ZoneInfo("Europe/Madrid")).strftime("%H:%M:%S")]
    base.rate_import = {minute: 8.1 if minute >= base.minutes_now + 30 else 24.0 for minute in range(base.minutes_now, base.minutes_now + 361)}
    before = deepcopy(base.car_charging_slots)
    with patch.object(base.ha_interface, "get_history_window", return_value=None):
        report = evaluate_car_charging(base, publish=False)
        forecast = car_plan_attributes(report)["plan"]["conditional_ev_demand"]
        assert forecast["soc_percent"] == 16 and forecast["soc_measured_at"] == base.ha_interface.dummy_items[settings["soc_observed_at_entity"]]["state"]
        assert abs(forecast["required_battery_kwh"] - 16.4052) < 0.00001
        assert abs(forecast["required_ac_kwh"] - 16.4052 / 0.92) < 0.00001 and forecast["minimum_minutes"] == 159
        window = forecast["requested_window"]
        start, end = (datetime.fromisoformat(window[key]) for key in ("start_local", "end_local"))
        assert start == base.midnight_utc + timedelta(minutes=base.minutes_now + 30) and end - start == timedelta(minutes=160), window
        assert start.utcoffset() == start.astimezone(ZoneInfo("Europe/Madrid")).utcoffset()
        assert forecast["execution_permission"] is False and forecast["site_feasibility"] == "not_validated"
        assert report["proposed_ev_windows"] == [] and base.car_charging_slots == before and not base.car_charging_pending
        assert not store.records[("car_charging", "recurring_session")]["active"] and not writes
        _set_entity(base, settings["permission_entity"], "off")
        withdrawn = evaluate_car_charging(base, publish=False)
        assert "conditional_ev_demand" not in withdrawn and withdrawn["proposed_ev_windows"] == [] and not writes


def test_recurring_measured_rate_and_late_batch(base):
    """Reserve nominal AC, learn sustained power and reconcile one delayed batch only at rest."""
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan

    recurring_inputs(base)
    settings = car_settings(base)
    settings["ev_charging_priority"] = "cost"
    base.car_charging_rate[0] = 6.77
    base.car_charging_limit[0] = 2.4
    start = base.now_utc
    first = resolve_recurring_session(base, now=start)
    relay = settings["relay_entity"]
    _set_entity(base, relay, "on", last_changed=start, last_updated=start)
    for seconds in (0, 240, 841):
        now = start + timedelta(seconds=seconds)
        _set_entity(base, "sensor.test_ev_power", "5.9", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=now)
        if seconds == 240:
            _set_entity(base, "sensor.test_ev_energy", "100.39", attributes={"unit_of_measurement": "kWh"}, last_changed=now, last_updated=now)
        state = resolve_recurring_session(base, now=now)
        if seconds == 240:
            assert state["observation"].get("forecast_ac_kw") == 5.9, state
            with patch("car_charging_plan._observation_clock", side_effect=lambda: now):
                assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
                assert sum(cmd["ev_on"] for cmd in base.car_charging_pending["commands"]) == 5
                execute_car_charging_plan(base)
                assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on", base.car_charging_report.get("execution_reason")
            assert base.car_charging_rate[0] == 6.77
    assert state["status"] == "blocked", state
    off = now + timedelta(seconds=5)
    _set_entity(base, relay, "off", last_changed=off, last_updated=off)
    _set_entity(base, "sensor.test_ev_power", "0", attributes={"unit_of_measurement": "kW"}, last_changed=off, last_updated=off)
    assert resolve_recurring_session(base, now=off)["status"] == "blocked"
    late = off + timedelta(seconds=90)
    _set_entity(base, "sensor.test_ev_energy", "101.47", attributes={"unit_of_measurement": "kWh"}, last_changed=late, last_updated=late)
    with patch.object(base.ha_interface, "get_history_window", return_value=None):
        assert resolve_recurring_session(base, now=late)["status"] == "blocked"
    for _ in range(2):
        recovered = resolve_recurring_session(base, now=late)
        assert recovered.get("identity") == first["identity"], recovered
        assert abs(recovered["observation"]["ev_metered_ac_kwh"] - 1.47) < 0.001


def test_recurring_batch_failures(base):
    """A pending batch cannot survive a reset, timeout, restart of the relay or inadequate delivery."""
    from unit_test import create_predbat

    for fault in ("reset", "tiny", "timeout", "restart", "repeat", "stale"):
        base = create_predbat()
        recurring_inputs(base)
        base.car_charging_rate[0] = 6.77
        base.car_charging_limit[0] = 3.0
        relay = car_settings(base)["relay_entity"]
        start = base.now_utc
        assert resolve_recurring_session(base, now=start)["status"] == "ready"
        _set_entity(base, relay, "on", last_changed=start, last_updated=start)
        pause = start + timedelta(seconds=601)
        _set_entity(base, "sensor.test_ev_power", "5.9", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=start if fault == "stale" else pause)
        result = resolve_recurring_session(base, now=pause)
        if fault == "stale":
            assert result["reason"] == "recurring_meter_stopped", result
            continue
        assert result["reason"] == "recurring_meter_batch_pending", result
        off = pause + timedelta(seconds=5)
        _set_entity(base, relay, "off", last_changed=off, last_updated=off)
        _set_entity(base, "sensor.test_ev_power", "0", attributes={"unit_of_measurement": "kW"}, last_changed=off, last_updated=off)
        late = pause + timedelta(seconds=901 if fault == "timeout" else 90)
        total = {"reset": "99", "tiny": "100.01"}.get(fault, "100.98")
        _set_entity(base, "sensor.test_ev_energy", total, attributes={"unit_of_measurement": "kWh"}, last_changed=late, last_updated=late)
        if fault == "restart":
            _set_entity(base, relay, "on", last_changed=late, last_updated=late)
        result = resolve_recurring_session(base, now=late)
        if fault == "repeat":
            assert result["status"] == "ready", result
            _set_entity(base, relay, "on", last_changed=late, last_updated=late)
            again = late + timedelta(seconds=601)
            _set_entity(base, "sensor.test_ev_power", "5.9", attributes={"unit_of_measurement": "kW"}, last_changed=late, last_updated=again)
            result = resolve_recurring_session(base, now=again)
            assert result["reason"] == "recurring_meter_stopped", result
        assert result["status"] == "blocked", (fault, result)


def _now_soc_inputs(base):
    """Cross the exact three-minute freshness boundary while the breaker keeps delivering."""
    from car_charging_plan import evaluate_car_charging

    (_, writes, _, _), _store = recurring_inputs(base)
    settings = car_settings(base)
    settings["ev_charging_priority"] = "now"
    base.car_charging_limit[0] = 2.0
    base.car_charging_rate[0] = 6.77
    start = base.now_utc
    assert resolve_recurring_session(base, now=start)["status"] == "ready"
    _set_entity(base, settings["relay_entity"], "on", last_changed=start, last_updated=start)
    measured = start + timedelta(seconds=40)
    _set_entity(base, settings["soc_entity"], 0.05, attributes={"retrievalstatus": "VALID"}, last_changed=measured, last_updated=measured)
    _set_entity(base, "sensor.test_ev_energy", "100.08", attributes={"unit_of_measurement": "kWh"}, last_changed=measured, last_updated=measured)
    assert resolve_recurring_session(base, now=measured)["status"] == "ready"
    batch = measured + timedelta(seconds=125)
    _set_entity(base, "sensor.test_ev_energy", "100.25", attributes={"unit_of_measurement": "kWh"}, last_changed=batch, last_updated=batch)
    _set_entity(base, "sensor.test_ev_power", "5.87", attributes={"unit_of_measurement": "kW"}, last_changed=batch, last_updated=batch)
    cutoff = measured + timedelta(seconds=180)
    with patch("car_charging_plan._observation_clock", return_value=cutoff - timedelta(milliseconds=54)):
        report = evaluate_car_charging(base, publish=False)
    assert report["status"] == "candidate", report
    assert base.car_charging_pending["options"]["ev_soc"] == 0.05
    assert base.car_charging_pending["commands"][0]["ev_on"] and not writes
    return cutoff + timedelta(milliseconds=248), writes


def test_now_soc_clock_boundary(base):
    """The same physical readings may need a new paired plan, not an automatic switch-off."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging

    now, _writes = _now_soc_inputs(base)
    old = base.car_charging_pending
    with patch("car_charging_plan._observation_clock", return_value=now), patch("car_charging_plan.evaluate_car_charging", wraps=evaluate_car_charging) as retry:
        execute_car_charging_plan(base)
    report = base.car_charging_report
    assert report["status"] == "applied", report.get("execution_reason")
    assert retry.call_count == 1 and base.car_charging_pending is not old
    assert base.car_charging_pending["options"]["ev_soc"] > 0.05
    assert all(check["passed"] and check["checked_minutes"] == base.forecast_minutes for check in report["native_checks"].values())
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "on"
    trace = report["dispatch_soc_trace"]
    assert trace["source_changed"] and not trace["meter_advanced"] and trace["outcome"] == "revalidated", trace
    assert trace["elapsed_ms"] == 302 and trace["using_estimate"] is True and not trace["vehicle_updated"]
    assert set(trace) == {"elapsed_ms", "using_estimate", "source_changed", "meter_advanced", "vehicle_updated", "outcome"}
    assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["attributes"]["plan"]["dispatch_soc_trace"] == trace

    # A real, plausible meter update with the same source also needs a fresh
    # pair of checks. A broken diagnostic sink must not revoke the new plan.
    later = now + timedelta(seconds=30)
    _set_entity(base, "sensor.test_ev_energy", "100.31", attributes={"unit_of_measurement": "kWh"}, last_changed=later, last_updated=later)
    original_log = base.log

    def log(message, *args, **kwargs):
        """Break only the trace sink, not unrelated logging in the replay."""
        if "EV dispatch SOC recheck" in str(message):
            raise RuntimeError("unavailable")
        return original_log(message, *args, **kwargs)

    with patch("car_charging_plan._observation_clock", return_value=later), patch.object(base, "log", side_effect=log):
        execute_car_charging_plan(base)
    report = base.car_charging_report
    assert report["status"] == "applied", report.get("execution_reason")
    assert report["dispatch_soc_trace"]["meter_advanced"] and not report["dispatch_soc_trace"]["source_changed"]


def test_now_soc_retry_guards(base):
    """A second race, revoked permission or invalid fresh plan may never dispatch stale commands."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for fault in ("second_reading", "permission", "failed_plan", "changed_session", "priority", "native_rejection", "relay_off"):
        base = create_predbat()
        now, writes = _now_soc_inputs(base)
        settings = car_settings(base)
        if fault == "relay_off":
            _set_entity(base, settings["relay_entity"], "off", last_changed=now, last_updated=now)

        def replan(*args, **kwargs):
            """Race only the replacement; all command write paths are still real fixture methods."""
            if fault == "failed_plan":
                return {"status": "error"}
            report = evaluate_car_charging(*args, **kwargs)
            if fault == "second_reading":
                _set_entity(base, "sensor.test_ev_energy", "100.27", attributes={"unit_of_measurement": "kWh"}, last_changed=now, last_updated=now)
            elif fault == "permission":
                _set_entity(base, settings["permission_entity"], "off", last_changed=now, last_updated=now)
            elif fault == "changed_session":
                base.car_charging_pending["options"]["recurring_evidence"]["identity"] = "different"
            elif fault == "priority":
                settings["ev_charging_priority"] = "cost"
            elif fault == "native_rejection":
                base.car_charging_pending["report"]["native_checks"]["pv10"]["passed"] = False
            return report

        with patch("car_charging_plan._observation_clock", return_value=now), patch("car_charging_plan.evaluate_car_charging", side_effect=replan) as retry:
            execute_car_charging_plan(base)
        assert retry.call_count == (0 if fault == "relay_off" else 1), (fault, base.car_charging_report.get("execution_reason"))
        assert not writes and not base.car_charging_execution, fault
        if retry.call_count:
            assert base.car_charging_report["dispatch_soc_trace"]["outcome"] == "rejected", fault
        assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == "off", fault


def test_active_cost_meter_race(base):
    """Recalculate once before dispatch; a second reading must still invalidate the replacement."""
    from car_charging_plan import evaluate_car_charging
    from car_charging_execute import execute_car_charging_plan
    from unit_test import create_predbat

    for repeated in (False, True):
        base = create_predbat()
        (_, writes, _, _), _store = recurring_inputs(base)
        settings = car_settings(base)
        settings["ev_charging_priority"] = "cost"
        base.car_charging_limit[0] = 2.0
        base.car_charging_rate[0] = 6.77
        now = base.now_utc
        with patch("car_charging_plan._observation_clock", side_effect=lambda: now):
            assert resolve_recurring_session(base, now=now)["status"] == "ready"
            _set_entity(base, settings["relay_entity"], "on", last_changed=now, last_updated=now)
            _set_entity(base, "sensor.test_ev_power", "5.9", attributes={"unit_of_measurement": "kW"}, last_changed=now, last_updated=now)
            assert evaluate_car_charging(base, publish=False)["status"] == "candidate"
            assert base.car_charging_pending["commands"][0]["ev_on"]
            now += timedelta(seconds=10)
            _set_entity(base, "sensor.test_ev_energy", "100.01", attributes={"unit_of_measurement": "kWh"}, last_changed=now, last_updated=now)

            def replan(*args, **kwargs):
                """Race the second calculation only in the negative case."""
                nonlocal now
                report = evaluate_car_charging(*args, **kwargs)
                if repeated:
                    now += timedelta(seconds=10)
                    _set_entity(base, "sensor.test_ev_energy", "100.02", attributes={"unit_of_measurement": "kWh"}, last_changed=now, last_updated=now)
                return report

            with patch("car_charging_plan.evaluate_car_charging", side_effect=replan) as retry:
                execute_car_charging_plan(base)
            assert retry.call_count == 1, base.car_charging_report.get("execution_reason")
            assert base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["state"] == ("off" if repeated else "on")
            if repeated:
                assert not writes and base.car_charging_report["execution_reason"] == "economic_ev_state_changed"


def test_now_recovery_clocks(base):
    """Compare independent car clocks, not the SoC sample to a later HA plug publication."""
    start, initial, settings, store, first, stopped = stopped_recurring_meter_inputs(base)
    settings["ev_charging_priority"] = "now"
    unplug = start + timedelta(hours=1)
    plug = start + timedelta(hours=2)
    published = plug + timedelta(seconds=55)
    now = plug + timedelta(seconds=145)
    entity, cycle = set_meter_stop_recovery_observations(base, settings, initial, unplug, published, stopped["last_energy"])
    key = ("car_charging", "recurring_session")
    original = deepcopy(store.records[key])
    for offset, clock_lag, source_delay in ((-1, 0, 0), (1, 0.01, 0), (1, -0.01, 0), (65, 10, 5)):
        store.records[key] = deepcopy(original)
        set_meter_stop_soc_observation(base, settings, now, 5, physical_at=plug + timedelta(seconds=offset))
        clock_at = published + timedelta(seconds=clock_lag)
        source = plug if not source_delay else published + timedelta(seconds=source_delay)
        _set_entity(base, settings["connection_observed_at_entity"], source.isoformat(), last_changed=clock_at, last_updated=clock_at)
        with recovery_recorder(base, cycle):
            outcome = resolve_recurring_session(base, now=now)
        if offset < 0:
            assert outcome["reason"] == "recurring_meter_stopped", outcome
        else:
            assert outcome["status"] == "ready" and outcome["identity"] != first["identity"], outcome
            assert store.records[key]["session"]["anchor_soc_at"] == (plug + timedelta(seconds=offset)).isoformat()
    # Neither a fresh clock nor a recent HA delivery can turn a measurement
    # taken before the recorded unplug into evidence of the following trip.
    store.records[key] = deepcopy(original)
    _, cycle = set_meter_stop_recovery_observations(base, settings, initial, plug + timedelta(seconds=20), published, stopped["last_energy"])
    set_meter_stop_soc_observation(base, settings, now, 5, physical_at=plug + timedelta(seconds=1))
    _set_entity(base, settings["connection_observed_at_entity"], plug.isoformat(), last_changed=published, last_updated=published)
    with recovery_recorder(base, cycle):
        outcome = resolve_recurring_session(base, now=now)
    assert outcome["status"] == "blocked" and store.records[key]["session"] == stopped, outcome


def test_now_recovers_idle_stop(base):
    """Retire an old standby-only latch after a real plug cycle, never by erasing its ledger."""
    start, initial, settings, store, first, stopped = stopped_recurring_meter_inputs(base)
    base.car_charging_battery_size[0] = base.car_charging_limit[0] = 20.0
    key = ("car_charging", "recurring_session")
    settings["ev_charging_priority"] = "now"
    stop = datetime.fromisoformat(store.records[key]["meter_stopped_at"])
    off = stop + timedelta(seconds=1)
    zero = off + timedelta(seconds=74)
    unplug, plug = start + timedelta(hours=1), start + timedelta(hours=4)
    published = plug + timedelta(seconds=55, microseconds=510000)
    observed = plug + timedelta(seconds=145)
    gap = plug + timedelta(minutes=90)
    restored = gap + timedelta(milliseconds=670)
    now = plug + timedelta(hours=2)
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    relay = settings["relay_entity"]
    energy, power = (settings["recurring_session"][key] for key in ("energy_entity", "power_entity"))
    connection, _ = set_meter_stop_recorder_reconnect(base, settings, initial, unplug, published)
    set_meter_stop_soc_observation(base, settings, observed, 5, physical_at=plug + timedelta(seconds=1))
    soc = settings["soc_entity"]
    soc_clock, plug_clock = settings["soc_observed_at_entity"], settings["connection_observed_at_entity"]
    vehicle = {"retrievalstatus": "VALID"}
    series = {
        relay: [(initial, "off"), (start, "on"), (off, "off")],
        power: [(initial, "0"), (start + timedelta(seconds=3), "0.004"), (start + timedelta(seconds=6), "0.003"), (zero, "0")],
        energy: [(initial, "100")],
        connection: [(initial, "connected"), (unplug, "disconnected"), (published, "connected")],
        soc: [(initial, "7"), (observed, "5")],
        soc_clock: [(initial, initial.isoformat()), (observed, (plug + timedelta(seconds=1)).isoformat())],
        plug_clock: [(unplug, unplug.isoformat()), (published, plug.isoformat())],
        lease: [(stop, "off")] + [(plug + timedelta(seconds=i), "off") for i in range(60, 7200, 300)],
    }
    attrs = {power: {"unit_of_measurement": "kW"}, energy: {"unit_of_measurement": "kWh"}, connection: vehicle, soc: vehicle}
    for sensor in (connection, soc, soc_clock, plug_clock):
        series[sensor].extend([(gap, "unavailable"), (restored, series[sensor][-1][1])])
    original = deepcopy(store.records[key])
    for case in ("cost", "draw", "reset", "extra_on", "missing", "early_soc", "late_soc", "wrong_plug", "gap", "lease", "witness", "no_cycle", "valid"):
        store.records[key] = deepcopy(original)
        settings["ev_charging_priority"] = "cost" if case == "cost" else "now"
        settings.pop("breaker_witness", None)
        rows = deepcopy(series)
        if case == "draw":
            rows[power][1] = (rows[power][1][0], "5.9")
        elif case == "reset":
            rows[energy].insert(1, (stop - timedelta(seconds=30), "0"))
            rows[energy].append((stop, "100"))
        elif case == "extra_on":
            rows[relay].extend([(unplug, "on"), (unplug + timedelta(seconds=30), "off")])
        elif case == "missing":
            rows[power] = [rows[power][0], rows[power][-1]]
        elif case == "early_soc":
            rows[soc_clock][1] = (observed, (plug - timedelta(seconds=1)).isoformat())
        elif case == "late_soc":
            rows[soc][1] = (plug + timedelta(minutes=10), "5")
        elif case == "wrong_plug":
            rows[plug_clock][1] = (published, initial.isoformat())
        elif case == "gap":
            rows[soc][-2] = (gap - timedelta(minutes=2), "unavailable")
        elif case == "lease":
            rows[lease][4] = (rows[lease][4][0], "on")
        elif case == "witness":
            settings["breaker_witness"] = {"current_entity": "sensor.missing"}
        elif case == "no_cycle":
            rows[connection].pop(1)
        for entity, samples in rows.items():
            at, state = samples[-1]
            _set_entity(base, entity, state, last_changed=stop if entity == lease else at, last_updated=at, attributes=attrs.get(entity, {}))
        base.ha_interface.dummy_items[connection]["value_history"] = [{"at": at.isoformat(), "state": state} for at, state in rows[connection]]

        def recorder(entity, since, end, *, significant_changes_only=True):
            """Model whole-second HA anchors and independent attribute-only OFF renewals."""
            assert not significant_changes_only
            since = since.replace(microsecond=0)
            samples = rows[entity]
            anchor = [state for at, state in samples if at <= since][-1]
            history = [(since, anchor)] + [(at, state) for at, state in samples if since < at <= end]
            result = []
            for at, state in history:
                changed = stop if entity == lease and at > since else at
                result.append(dict(entity_id=entity, state=state, last_changed=changed.isoformat(), last_updated=at.isoformat(), attributes=attrs.get(entity, {})))
            return [result]

        with patch.object(base.ha_interface, "get_history_window", side_effect=recorder):
            outcome = resolve_recurring_session(base, now=now)
        saved = store.records[key]
        if case != "valid":
            assert outcome["status"] == "blocked" and saved["invalid"] == "recurring_meter_stopped", (case, outcome)
            assert saved["session"] == stopped, case
        else:
            assert outcome["status"] == "ready" and outcome["identity"] != first["identity"], outcome
            assert saved["previous_stopped_session"]["session"] == stopped and saved["invalid"] == ""
            assert saved["session"]["meter_baseline"] == 100
            assert outcome["observation"]["ev_soc_is_estimate"] and outcome["observation"]["ev_metered_ac_kwh"] == 0
            assert outcome["observation"]["soc_observed_at"] == (plug + timedelta(seconds=1)).isoformat()
            repeated = resolve_recurring_session(base, now=now + timedelta(seconds=15))
            assert repeated["identity"] == outcome["identity"]
            assert repeated["observation"]["soc_observed_at"] == outcome["observation"]["soc_observed_at"]


def test_recover_silent_breaker(base):
    """Only independent, recent proof of an idle breaker can replace three unchanged publications."""
    start, initial, settings, store, first, stopped = stopped_recurring_meter_inputs(base)
    unplug, plug = start + timedelta(hours=1), start + timedelta(hours=4)
    now = plug + timedelta(seconds=90)
    energy, power = (settings["recurring_session"][key] for key in ("energy_entity", "power_entity"))
    connection, cycle = set_meter_stop_recovery_observations(base, settings, initial, unplug, plug, stopped["last_energy"])
    base.ha_interface.dummy_items[connection]["value_history"] = [{"at": row["last_changed"], "state": row["state"]} for row in cycle]
    set_meter_stop_soc_observation(base, settings, plug, 5)
    with recovery_recorder(base, []):
        assert resolve_recurring_session(base, now=now)["status"] != "ready"
    key = ("car_charging", "recurring_session")
    assert store.records[key]["invalid"] == "recurring_meter_stopped"
    voltage, current, fault = "sensor.test_voltage", "sensor.test_current", "binary_sensor.test_fault"
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    settings["breaker_witness"] = {"voltage_entity": voltage, "current_entity": current, "fault_entity": fault}
    _set_entity(base, voltage, "230", last_changed=unplug, last_updated=unplug, attributes={"unit_of_measurement": "V"})
    _set_entity(base, current, "0", last_changed=unplug, last_updated=unplug, attributes={"unit_of_measurement": "A"})
    _set_entity(base, fault, "on", last_changed=unplug, last_updated=unplug)
    with recovery_recorder(base, cycle):
        assert resolve_recurring_session(base, now=now)["status"] != "ready", "Fresh readings cannot override a breaker fault"
    histories = {connection: [cycle]}
    base.test_meter_history.pop()
    for entity, state, unit in ((settings["relay_entity"], "off", None), (energy, "100", "kWh"), (power, "0", "kW"), (current, "0", "A"), (fault, "off", None), (lease, "off", None), (voltage, "230", "V")):
        attrs = {"unit_of_measurement": unit} if unit else {}
        old = unplug if entity != energy else initial
        _set_entity(base, entity, state, last_changed=old, last_updated=old, attributes=attrs)
        histories[entity] = [[dict(entity_id=entity, state=state, attributes=attrs, last_changed=plug.isoformat(), last_updated=plug.isoformat())]]
    stamp = now - timedelta(seconds=5)
    histories[lease][0].append({**histories[lease][0][0], "last_changed": unplug.isoformat(), "last_updated": stamp.isoformat()})
    _set_entity(base, lease, "off", last_changed=unplug, last_updated=stamp)
    histories[voltage][0].append({**histories[voltage][0][0], "state": "231", "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()})
    _set_entity(base, voltage, "231", last_changed=stamp, last_updated=stamp, attributes={"unit_of_measurement": "V"})
    cached = deepcopy(base.ha_interface.dummy_items)
    for case in ("missing", "no_change", "old", "lag", "wrong_unit", "current", "fault", "relay", "energy", "lease", "soc", "connection_lag", "valid"):
        rows = deepcopy(histories)
        base.ha_interface.dummy_items = deepcopy(cached)
        live = base.ha_interface.dummy_items
        if case == "missing":
            rows[voltage] = []
        elif case == "no_change":
            rows[voltage][0][0]["state"] = "231"
        elif case == "old":
            earlier = plug + timedelta(seconds=1)
            _set_entity(base, voltage, "231", last_changed=earlier, last_updated=earlier, attributes={"unit_of_measurement": "V"})
            rows[voltage][0][-1].update(last_changed=earlier.isoformat(), last_updated=earlier.isoformat())
        elif case == "lag":
            rows[voltage][0].pop()
        elif case == "wrong_unit":
            live[voltage]["attributes"]["unit_of_measurement"] = "mV"
        elif case == "current":
            live[current]["state"] = "0.5"
        elif case == "fault":
            rows[fault][0][0]["state"] = "on"
        elif case == "relay":
            rows[settings["relay_entity"]][0][0]["state"] = "on"
        elif case == "energy":
            rows[energy][0][0]["state"] = "99"
        elif case == "lease":
            rows[lease][0].pop()
        elif case == "soc":
            set_meter_stop_soc_observation(base, settings, plug, 5, physical_at=unplug)
        elif case in ("connection_lag", "valid"):
            # A later attribute refresh advances last_updated but is absent
            # from a significant-changes-only history of the plug sensor.
            live[connection]["last_updated"] = stamp.isoformat()
            if case == "valid":
                rows[connection][0].append({**cycle[-1], "last_updated": stamp.isoformat()})
        with patch.object(base.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: [cycle] if entity == connection and kwargs.get("significant_changes_only", True) else rows[entity]):
            outcome = resolve_recurring_session(base, now=now)
        if case == "valid":
            assert outcome["status"] == "ready" and outcome["identity"] != first["identity"], outcome
            assert store.records[key]["previous_stopped_session"]["session"] == stopped
        else:
            assert outcome["status"] != "ready" and store.records[key]["invalid"] == "recurring_meter_stopped", case


def test_vehicle_finishes_full_charge(base):
    """An active car, not a delayed batch or a rounded 100%, decides when the final draw stops."""
    from car_charging_execute import execute_car_charging_plan, refresh_car_charging_lease
    from car_charging_plan import evaluate_car_charging
    from unit_test import create_predbat

    for priority in ("now", "cost"):
        for case in ("before", "together", "meter_full", "vehicle_full", "cheaper_later", "lower", "stalled", "stale", "relay_off"):
            base = create_predbat()
            recurring_inputs(base)
            settings = car_settings(base)
            settings.update(ev_charging_priority=priority, soc_entity_unit="%")
            settings.pop("home_entity", None)
            start = base.now_utc
            base.car_charging_rate[0] = 6.77
            base.car_charging_battery_size[0] = 20.0
            base.car_charging_limit[0] = 19.6 if case == "lower" else 20.0
            base.car_charging_loss = 0.9
            if case == "cheaper_later":
                base.car_charging_plan_time = [(start + timedelta(minutes=60)).strftime("%H:%M:%S")]
            initial = start - timedelta(minutes=1)
            _set_entity(base, settings["soc_entity"], "98" if case == "meter_full" else "96", last_changed=initial, last_updated=initial, attributes={"retrievalstatus": "VALID"})
            assert resolve_recurring_session(base, now=start)["status"] == "ready"
            _set_entity(base, settings["relay_entity"], "on", last_changed=start, last_updated=start)
            batch = start + timedelta(minutes=5)
            sample = batch - timedelta(seconds=1)
            power = "sensor.test_ev_power"
            _set_entity(base, power, "6", last_changed=start, last_updated=sample, attributes={"unit_of_measurement": "kW"})
            if case != "meter_full":
                _set_entity(base, settings["soc_entity"], "100" if case in ("vehicle_full", "cheaper_later", "stalled", "stale", "relay_off") else "98", last_changed=sample, last_updated=sample, attributes={"retrievalstatus": "VALID"})
            if case != "together":
                assert resolve_recurring_session(base, now=sample)["status"] == "ready"
            _set_entity(base, "sensor.test_ev_energy", "100.5", last_changed=batch, last_updated=batch, attributes={"unit_of_measurement": "kWh"})
            assert resolve_recurring_session(base, now=batch)["status"] == "ready"
            end = batch + timedelta(seconds=601 if case == "stalled" else 181)
            if case == "relay_off":
                _set_entity(base, settings["relay_entity"], "off", last_changed=end, last_updated=end)
            if case != "stale":
                _set_entity(base, power, "0.6", last_changed=end, last_updated=end, attributes={"unit_of_measurement": "kW"})
            outcome = resolve_recurring_session(base, now=end)
            if case == "stalled":
                assert outcome["reason"] == "recurring_meter_stopped", outcome
                continue
            obs = outcome["observation"]
            expected = 20 if case in ("meter_full", "vehicle_full", "cheaper_later", "stale", "relay_off") else 19.6
            assert abs(obs["ev_soc"] - expected) < 1e-6, (case, obs)
            base.now_utc = base.plan_last_updated = batch
            base.minutes_now += 5
            base.plan_last_updated_minutes = base.minutes_now
            for minute in range(base.minutes_now, base.minutes_now + base.forecast_minutes):
                base.rate_import.setdefault(minute, 10)
                if case == "cheaper_later":
                    base.rate_import[minute] = 45 if minute < base.minutes_now + 30 else 4
                base.rate_export.setdefault(minute, 0)
            slot = "binary_sensor." + base.prefix + "_car_charging_slot"
            with patch("car_charging_plan._observation_clock", return_value=end):
                report = evaluate_car_charging(base, publish=False)
                if getattr(base, "car_charging_pending", None):
                    execute_car_charging_plan(base)
                state = base.dashboard_values.get(slot, {}).get("state")
            if case in ("lower", "stale", "relay_off"):
                assert state == "off" and not obs["vehicle_finishing"], (priority, case, state, report.get("execution_reason"))
                continue
            assert state == "on", (priority, case, state, report.get("execution_reason"))
            assert report["vehicle_finishing"] and report["ev_initial_state"]["ev_soc_kwh"] == obs["ev_soc"]
            assert obs["observed_target_met"] == (case in ("vehicle_full", "cheaper_later"))
            if case == "cheaper_later":
                assert report["proposed_ev_windows"][0]["start"] == base.minutes_now
            if expected == 20:
                idle = end + timedelta(seconds=10)
                _set_entity(base, power, "0.003", last_changed=idle, last_updated=idle, attributes={"unit_of_measurement": "kW"})
                with patch("car_charging_plan._observation_clock", return_value=idle):
                    refresh_car_charging_lease(base)
                assert base.dashboard_values[slot]["state"] == "off", case


def test_ev_charging_messages(base):
    """Keep EV and domestic reasons separate; show an estimate only for an accepted full plan."""
    from car_charging_execute import execute_car_charging_plan
    from car_charging_plan import evaluate_car_charging
    from car_charging_publish import car_plan_attributes

    recurring_inputs(base)
    car_settings(base)["ev_charging_priority"] = "now"
    base.car_charging_limit[0] = 2.0
    base.car_charging_rate[0] = 6.77
    with patch("car_charging_plan._observation_clock", return_value=base.now_utc):
        report = evaluate_car_charging(base, publish=False)
        assert report["status"] == "candidate" and report["proposed_ev_windows"]
        assert car_plan_attributes(report).get("ev_estimated_finish") is None
        execute_car_charging_plan(base)
    applied = base.dashboard_values["binary_sensor." + base.prefix + "_car_charging_slot"]["attributes"]
    expected = base.midnight_utc + timedelta(minutes=report["proposed_ev_windows"][-1]["end"])
    assert applied["plan_status"] == "applied" and applied.get("ev_estimated_finish") == expected.isoformat(), applied["plan_status"]
    for override in ({"status": "apply_blocked"}, {"requested_ev_target_met": False}, {"vehicle_finishing": True}, {"domestic_only": True}):
        assert car_plan_attributes({**applied["plan"], **override})["ev_estimated_finish"] is None
    finish = car_plan_attributes({**applied["plan"], "vehicle_finishing": True})["plan_message_es"]
    assert "100 %" in finish
    conflict = {"status": "safety_economics_conflict", "execution_reason": "native_baseline_unavailable", "ev_withdrawal_reason": "connection_not_confirmed"}
    attrs = car_plan_attributes(conflict)
    assert attrs["household_message_es"] and attrs["plan_reason"] == conflict["execution_reason"] and attrs["plan"] == conflict
    messages = [attrs["plan_message_es"]]
    for reason in ("recurring_meter_stopped", "recurring_power_unconfirmed", "ev_pause_threshold", "ev_target_already_reached"):
        messages.append(car_plan_attributes({"status": "household_waiting", "execution_reason": reason})["plan_message_es"])
    assert all(messages) and len(set(messages + [finish])) == 6


def run_car_planning_recurring_tests(base):
    """Run isolated standing-policy tests through the normal Predbat registry."""
    from unit_test import create_predbat
    from tests.test_car_planning_vehicle_policy import test_vehicle_policy_contract
    from tests.test_car_planning_template import shared_template_available, check_unavailable_template

    if not shared_template_available():
        check_unavailable_template(base)
        return False

    for test in (
        test_manual_metered_route_does_not_read_vehicle_soc,
        test_manual_metered_cost_and_now_keep_their_schedule_semantics,
        test_manual_metered_consent_revocation_hands_back_without_soc,
        test_manual_metered_allows_only_stale_connection_override,
        test_manual_metered_revokes_for_permission_fault_and_meter_reset,
        test_persistent_manual_metered_session_plans_past_scheduled_departure,
        test_manual_metered_restart_expiry_and_stall_notification,
        test_manual_metered_start_waits_briefly_for_change_only_power,
        test_manual_metered_start_requires_real_edges,
        test_manual_metered_expired_empty_start,
        test_manual_metered_stable_breaker_reports,
        test_manual_metered_report_at_closure,
        test_manual_metered_five_minute_start,
        test_manual_metered_report_limits,
        test_manual_metered_steady_charge,
        test_manual_metered_load_during_renewal,
        test_manual_metered_voltage_during_idle_check,
        test_manual_metered_batch_clock,
        test_manual_metered_delayed_batch,
        test_manual_metered_recorder_lag,
        test_manual_metered_recover_recorded_batch,
        test_manual_metered_meter_gap_stops_once,
        test_manual_metered_live_counter_requires_continuity,
        test_manual_metered_ac_target_default_boundaries_and_completion,
        test_manual_metered_staged_lease_dies_with_consent,
        test_now_soc_clock_boundary,
        test_now_soc_retry_guards,
        test_now_waits_for_draw,
        test_now_recovery_clocks,
        test_now_recovers_idle_stop,
        test_ev_charging_messages,
        test_recover_silent_breaker,
        test_vehicle_finishes_full_charge,
        test_active_cost_meter_race,
        test_blocked_arrival_publishes_only_conditional_demand,
        test_recurring_native_ready_and_dst,
        test_recurring_stored_baseline_and_real_timestamps,
        test_recurring_absence_and_reconnection,
        test_recurring_counter_failure_survives_restart_and_rollover,
        test_recurring_meter_epoch_survives_restart,
        test_recurring_unmarked_counter_requires_interval_evidence,
        test_recurring_live_meter_lease,
        test_recurring_live_meter_guards,
        test_recurring_legacy_meter_epoch_requires_history,
        test_recurring_meter_epoch_is_bound_to_the_saved_session,
        test_recurring_storage_and_unauthorised_gates,
        test_recurring_rollover_preserves_energy_and_evidence,
        test_recurring_fetch_does_not_read_vehicle_soc,
        test_recurring_invalid_measurements_never_become_baselines,
        test_recurring_stale_full_is_not_observed_completion,
        test_recurring_cannot_escape_legacy_contradiction,
        test_recurring_absent_deadline_is_not_hidden,
        test_recurring_soft_deadline_preserves_bounded_execution_window,
        test_recurring_now_cost_finish_after_ready_time,
        test_recurring_relay_ack_keeps_catch_up_lease,
        test_recurring_zero_off_interval_keeps_live_guards,
        test_recurring_catch_up_guards,
        test_recurring_soft_deadline_does_not_extend_an_attainable_target_or_override_permission,
        test_real_cache_force_update_and_gaps,
        test_real_bulk_preserves_only_identical_present_entities,
        test_recurring_observes_between_cycle_unplug_and_charging_states,
        test_recurring_cold_connection_cache_recovers_proven_recorder_continuity,
        test_recurring_cold_connection_cache_fails_closed_without_complete_history,
        test_inactive_recurring_session_recovers_after_proven_unplug_and_telemetry_gap,
        test_recurring_baseline_is_not_reset_by_cache_heartbeat,
        test_recurring_meter_stall_ignores_attribute_freshness,
        test_recurring_changed_soc_anchor_persists_after_measurement_ages,
        test_recurring_actual_storage_persistence_and_corruption,
        test_recurring_native_planning_and_execution,
        test_recurring_current_target_change_invalidates_staged_authority,
        test_recurring_native_electrical_gates_remain_authoritative,
        test_recurring_native_fetch_capability_reset_keeps_bounded_lease,
        test_recurring_effective_control_changes_still_revoke,
        test_recurring_acknowledged_stop_preserves_baseline,
        test_recurring_stop_acknowledgement_scope,
        test_recurring_acknowledged_stop_native_lease,
        test_recurring_stop_acknowledgement_keeps_electrical_guards,
        test_recurring_measured_rate_and_late_batch,
        test_recurring_batch_failures,
        test_midnight_ev_handoff,
        test_recurring_domestic_boundary_keeps_only_bounded_ev_handoff,
        test_recurring_handoff_cannot_waive_independent_guards,
        test_recurring_acknowledgement_survives_proven_cold_home_heartbeat,
        test_recurring_cold_home_history_fails_closed_before_soc,
        test_recurring_meter_batches_use_energy_interval_not_poll_interval,
        test_recurring_delayed_meter_uses_genuine_publication_time,
        test_recurring_connection_only_ignores_gps_and_preserves_meter,
        test_recurring_connection_only_keeps_availability_and_fault_guards,
        test_recurring_connection_only_native_lease_and_revocation,
        test_recurring_removing_home_requires_explicit_policy_reconciliation,
        test_recurring_connection_only_acknowledgement_keeps_exact_event_scope,
        test_recurring_telemetry_gap_keeps_meter_baseline_and_late_batch,
        test_recurring_gap_does_not_hide_a_real_unplug_or_retained_fault,
        test_recurring_unavailable_connection_revokes_lease_without_losing_energy,
        test_recurring_meter_stop_recovers_after_proven_recorder_disconnect_and_reconnect,
        test_recurring_meter_stop_persists_the_observed_stall_time,
        test_recurring_meter_stop_rejects_error_then_ready_without_unplug_evidence,
        test_recurring_meter_stop_requires_an_explicit_unplug_state,
        test_recurring_meter_stop_uses_the_configured_vehicle_unplug_code,
        test_recurring_meter_stop_rejects_ha_republished_stale_low_soc,
        test_recurring_meter_stop_rejects_zero_soc_even_with_fresh_source_time,
        test_recurring_meter_stop_migrates_only_added_unplug_state_and_preserves_evidence,
        test_recurring_meter_stop_rejects_unplug_before_stall_even_if_ready_returns_later,
        test_recurring_meter_stop_requires_post_reconnect_physical_observations,
        test_recurring_meter_stop_rejects_stale_1211_live_readback,
        test_recurring_legacy_meter_stop_without_latch_time_stays_closed,
        test_recurring_meter_stop_latch_survives_a_blocked_reconnect_baseline,
        test_recurring_meter_stop_rejects_recorder_history_without_unplug,
        test_recurring_meter_stop_rejects_connection_cycle_before_stall,
        test_recurring_meter_stop_rejects_unavailable_connection_without_unplug,
        test_recurring_meter_stop_rejects_recorder_telemetry_gap_without_unplug,
        test_recurring_meter_stop_rejects_changed_counter_as_new_baseline,
        test_recurring_meter_stop_escalates_counter_reset_to_contradiction,
        test_recurring_meter_stop_requires_relay_and_power_to_be_idle,
        test_recurring_meter_stop_rejects_reconnect_with_relay_on,
        test_recurring_meter_stop_fails_closed_without_complete_recorder_history,
        test_recurring_allowlisted_stop_state_is_log_warning_only,
        test_recurring_delayed_lower_arrival_soc_before_delivery,
        test_recurring_arrival_correction_cannot_hide_delivery_or_newer_baseline,
        test_recurring_arrival_correction_does_not_clear_retained_fault,
        test_recurring_arrival_correction_rejects_cycle_before_first_baseline,
        test_recurring_arrival_correction_waits_for_physical_clock,
        test_recurring_new_arrival_waits_before_granting_energy_authority,
        test_recurring_arrival_clock_failures_preserve_evidence,
        test_recurring_stable_preconnection_soc_is_estimated_not_a_deadlock,
        test_recurring_preconnection_baseline_rejects_genuine_relay_cycle,
        test_recurring_recent_lower_preplug_sample_is_only_an_estimate,
        test_recurring_preconnection_soc_opt_in_uses_retained_value_as_estimate,
        test_recurring_preconnection_estimate_accepts_restored_off_republication,
        test_recurring_preconnection_estimate_rejects_incomplete_relay_history,
        test_recurring_preconnection_estimate_requires_history_when_relay_is_unchanged,
        test_recurring_unchanged_off_cannot_hide_counter_progress,
        test_silent_idle_arrival_needs_continuous_off_lease,
        test_arrival_after_idle_recorder_restart,
        test_recurring_flat_meter_must_remain_in_one_reset_cycle,
        test_recurring_preconnection_soc_opt_in_accepts_a_real_zero,
        test_recurring_preconnection_soc_opt_in_rejects_invalid_values_and_clocks,
        test_recurring_old_full_preconnection_soc_is_not_observed_completion,
        test_recurring_preconnection_estimate_keeps_the_configured_target,
        test_recurring_preconnection_soc_opt_in_does_not_bypass_other_gates,
        test_recurring_preconnection_soc_option_requires_a_boolean,
        test_vehicle_policy_contract,
    ):
        fresh = create_predbat()
        with patch("car_charging_plan._observation_clock", side_effect=lambda: fresh.now_utc):
            test(fresh)
    return False


def _manual_start(base, recent_idle=False):
    """Reproduce the silent breaker and the first authorised slot, with a REST lease readback."""
    from car_charging_execute import _publish_ev

    settings, store, _ = manual_metered_inputs(base, consent_minutes=None)
    start = base.now_utc
    histories = manual_metered_idle_history(base, settings, start)
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    if recent_idle:
        _set_entity(base, settings["recurring_session"]["power_entity"], "0", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=start)
    with patch.object(base.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: histories.get(entity, [])):
        first = resolve_recurring_session(base, settings, now=start)
        assert first["status"] == "ready", first

    def publish(entity, state, attributes):
        """Return the lease with the HA server's state change time."""
        if entity == lease:
            stamp = start + timedelta(milliseconds=40)
            _set_entity(base, entity, state, attributes=attributes, last_changed=stamp, last_updated=stamp)

    # Dispatch captures its clock before the final fingerprint rechecks idle.
    # HA records the real grant after both, even with a slightly earlier valid_from.
    issued = start - timedelta(milliseconds=20)
    with patch.object(base, "dashboard_item", side_effect=publish):
        _publish_ev(base, {"ev_on": True}, issued, issued + timedelta(seconds=300 if recent_idle else 30))
    return settings, store, first, lease


def _breaker_event(base, entity, state, stamp, linked=True):
    """Feed the actual HA transition tracker an adjacent event or a cold snapshot."""
    sink = cache_sink()
    old = deepcopy(base.ha_interface.dummy_items[entity])
    for key in ("last_changed", "last_updated"):
        if isinstance(old[key], datetime):
            old[key] = old[key].isoformat()
    sink.state_data[entity] = old
    item = {"state": state, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat(), "attributes": old["attributes"]}
    sink.update_state_item(item, entity, True, old_state=old if linked else None)
    base.ha_interface.dummy_items[entity] = sink.state_data[entity]


def test_manual_metered_start_waits_briefly_for_change_only_power(base):
    """Resolve between grant and closure, then accept the real 3 W and 37 mA transition."""
    settings, store, first, lease = _manual_start(base)
    start = base.now_utc
    key = ("car_charging", "manual_metered_session")
    pending = resolve_recurring_session(base, settings, now=start + timedelta(milliseconds=100))
    assert pending["status"] == "ready" and pending["identity"] == first["identity"], pending
    assert store.records[key]["idle_proof"]["at"] == start.isoformat()
    _breaker_event(base, settings["relay_entity"], "on", start + timedelta(milliseconds=415))
    for seconds in (1.7, 2):
        result = resolve_recurring_session(base, settings, now=start + timedelta(seconds=seconds))
        assert result["status"] == "ready" and result["identity"] == first["identity"], result
        assert result["observation"]["start_deadline"] == (start + timedelta(seconds=29.98)).isoformat()
    grace = deepcopy(store.records[key]["start_grace"])
    assert grace["closed_at"] == (start + timedelta(milliseconds=415)).isoformat()
    _breaker_event(base, settings["breaker_witness"]["current_entity"], "0.037", start + timedelta(seconds=2.68))
    _breaker_event(base, settings["recurring_session"]["power_entity"], "0.003", start + timedelta(seconds=2.69))
    live = resolve_recurring_session(base, settings, now=start + timedelta(seconds=3))
    assert live["status"] == "ready" and live["observation"]["ev_power_kw"] == 0.003, live
    assert store.records[key]["start_grace"] is None and store.records[key]["idle_proof"] is None
    assert not live["observation"].get("start_deadline")


def test_manual_metered_start_requires_real_edges(base):
    """No migration, restart, re-stamp or relay bounce can manufacture another start."""
    from car_charging_manual_metered import _load_record
    from unit_test import create_predbat

    key = ("car_charging", "manual_metered_session")
    for case in ("legacy", "bad_record", "no_lease", "restored_lease", "order", "cold_relay", "fault", "stale_voltage", "bad_current", "old_current", "power_stamp", "zero_again", "bounce", "expired", "write"):
        local = create_predbat()
        settings, store, _, lease = _manual_start(local)
        start = local.now_utc
        relay = settings["relay_entity"]
        power = settings["recurring_session"]["power_entity"]
        items = local.ha_interface.dummy_items
        witness = settings["breaker_witness"]
        record = store.records[key]
        if case == "legacy":
            record["version"] = 1
            record.pop("idle_proof", None)
            record.pop("start_grace", None)
            migrated = _load_record(store, start)
            assert migrated.get("idle_proof", False) is None and migrated.get("start_grace", False) is None
        if case == "bad_record":
            record["start_grace"] = {"closed_at": start.isoformat(), "deadline": (start + timedelta(hours=1)).isoformat()}
        if case == "no_lease":
            items[lease]["state"] = "off"
        if case == "restored_lease":
            items[lease]["last_changed"] = items[lease]["last_updated"] = start + timedelta(milliseconds=120)
        if case == "fault":
            items[witness["fault_entity"]]["state"] = "on"
        if case == "stale_voltage":
            items[witness["voltage_entity"]]["last_changed"] = start - timedelta(minutes=3)
        if case == "bad_current":
            items[witness["current_entity"]]["state"] = "nan"
        if case == "write":
            store.fail_save = True
        _breaker_event(local, relay, "on", start + timedelta(milliseconds=10 if case == "order" else 415), linked=case != "cold_relay")
        now = start + timedelta(seconds=2)
        if case in ("old_current", "power_stamp", "zero_again", "bounce", "expired"):
            assert resolve_recurring_session(local, settings, now=now)["status"] == "ready", case
            now = start + timedelta(seconds=5)
            if case == "old_current":
                _breaker_event(local, power, "0.003", now)
            if case == "power_stamp":
                items[power]["last_updated"] = now
                now = start + timedelta(seconds=30)
            if case == "zero_again":
                _breaker_event(local, power, "0.0", now)
            if case == "bounce":
                _breaker_event(local, relay, "off", start + timedelta(seconds=3))
                _breaker_event(local, relay, "on", start + timedelta(seconds=4))
            if case == "expired":
                now = start + timedelta(seconds=30)
                items[lease]["attributes"]["valid_until"] = (start + timedelta(seconds=90)).isoformat()
        result = resolve_recurring_session(local, settings, now=now)
        assert result["status"] == "blocked", (case, result)


def _breaker_reports(base, settings, reported):
    """Model the six HA states reported by a single Tuya Local receive cycle."""
    witness = settings["breaker_witness"]
    config = settings["recurring_session"]
    entities = [config["power_entity"], witness["current_entity"], witness["voltage_entity"], settings["relay_entity"], config["energy_entity"], witness["fault_entity"]]
    rows = []
    for entity in entities:
        item = base.ha_interface.dummy_items[entity]
        changed, updated = (item[key] for key in ("last_changed", "last_updated"))
        rows.append([item["state"], str(changed), str(updated), reported.isoformat(), item["attributes"].get("unit_of_measurement"), False])
    return ["tuya_local", "loaded", True, rows]


def _empty_start_history(base):
    """Replay one authorised closure with no new power report, expiry and a later recorded OFF interval."""
    settings, store, first, lease = _manual_start(base)
    key = ("car_charging", "manual_metered_session")
    start = base.now_utc
    relay = settings["relay_entity"]
    granted = start + timedelta(milliseconds=40)
    closed = start + timedelta(milliseconds=374)
    _breaker_event(base, relay, "on", closed)
    assert resolve_recurring_session(base, settings, now=start + timedelta(seconds=29))["status"] == "ready"
    prior = deepcopy(store.records[key])
    assert prior["start_grace"]["closed_at"] == closed.isoformat()
    opened = start + timedelta(seconds=35)
    withdrawn = start + timedelta(seconds=44)
    now = withdrawn + timedelta(minutes=20, seconds=2)
    idle = manual_metered_idle_history(base, settings, now)
    items = base.ha_interface.dummy_items
    items[relay].update(last_changed=opened, last_updated=opened)
    items[lease]["last_changed"] = withdrawn
    for row in idle[lease][0]:
        row["last_changed"] = withdrawn.isoformat()
    anchor = start.replace(microsecond=0) - timedelta(seconds=1)
    attempt = {}
    for entity, rows in idle.items():
        clipped = dict(rows[0][0], last_changed=anchor.isoformat(), last_updated=anchor.isoformat())
        attempt[entity] = [[clipped]]
        if entity not in (relay, lease, "sensor.test_voltage"):
            previous = start - timedelta(hours=2)
            items[entity].update(last_changed=previous, last_updated=previous)

    def edge(entity, state, changed, updated=None):
        """Use the original last_changed for same-value renewals."""
        return dict(attempt[entity][0][0], state=state, last_changed=changed.isoformat(), last_updated=(updated or changed).isoformat())

    attempt[relay][0].extend([edge(relay, "on", closed), edge(relay, "off", opened)])
    attempt[lease][0].extend([edge(lease, "on", granted), edge(lease, "on", granted, start + timedelta(seconds=29.1)), edge(lease, "off", withdrawn), *idle[lease][0][1:]])
    attempt["sensor.test_voltage"][0].extend(idle["sensor.test_voltage"][0][1:])

    def recorder(entity, since, end, *, significant_changes_only):
        """Serve the attempt and the new 20-minute window as distinct evidence."""
        assert not significant_changes_only and end <= now
        return deepcopy((attempt if since < withdrawn else idle).get(entity, []))

    base.ha_interface.get_history_window = recorder
    return settings, store, first, lease, now, prior, attempt, idle


def test_manual_metered_expired_empty_start(base):
    """A consumed start cannot be replayed; a fully proven later idle period can support a new one."""
    from unit_test import create_predbat

    key = ("car_charging", "manual_metered_session")
    for case in ("early", "relay", "grant", "revoked", "renewal", "fault", "amps", "power", "meter", "restored", "idle", "write", "valid"):
        local = create_predbat()
        settings, store, first, lease, now, prior, attempt, idle = _empty_start_history(local)
        config, witness = settings["recurring_session"], settings["breaker_witness"]
        if case == "early":
            now -= timedelta(seconds=3)
            local.ha_interface.dummy_items[lease]["last_updated"] = now
        elif case == "relay":
            attempt[settings["relay_entity"]][0].pop(1)
        elif case == "grant":
            attempt[lease][0][1]["state"] = "off"
        elif case == "revoked":
            revoke_manual_consent(local)
        elif case == "renewal":
            attempt[lease][0][2]["last_changed"] = attempt[lease][0][2]["last_updated"]
        elif case == "fault":
            attempt[witness["fault_entity"]][0][0]["state"] = "on"
        elif case == "amps":
            attempt[witness["current_entity"]][0][0]["state"] = "0.035"
        elif case == "power":
            attempt[config["power_entity"]][0][0]["state"] = "0.003"
        elif case == "meter":
            attempt[config["energy_entity"]][0].clear()
        elif case == "restored":
            attempt[lease][0][1]["attributes"]["restored"] = True
        elif case == "idle":
            idle[lease][0].pop()
        elif case == "write":
            store.fail_save = True
        result = resolve_recurring_session(local, settings, now=now)
        if case != "valid":
            assert result["status"] == "blocked" and store.records[key] == prior, (case, result)
            continue
        assert result["status"] == "ready" and result["identity"] == first["identity"], result
        record = store.records[key]
        assert record["start_grace"] is None and record["idle_proof"]["at"] == now.isoformat()
        assert record["session"] == dict(prior["session"], last_checked=now.isoformat())
        assert record["meter_cycle"] == prior["meter_cycle"]
        assert datetime.fromisoformat(result["observation"]["start_deadline"]) == now + timedelta(seconds=30)
        assert local.ha_interface.dummy_items[lease]["state"] == "off"
        assert resolve_recurring_session(local, settings, now=now)["status"] == "ready"
        assert [value["before"] for (_, name), value in store.records.items() if name.startswith("manual_metered_start_")] == [prior]


def test_manual_metered_stable_breaker_reports(base):
    """A recent common report confirms unchanged readings, never a partial or restored snapshot."""
    settings, store, _ = manual_metered_inputs(base, consent_minutes=None)
    now = base.now_utc
    histories = manual_metered_idle_history(base, settings, now)
    voltage = settings["breaker_witness"]["voltage_entity"]
    old = now - timedelta(hours=2)
    _set_entity(base, voltage, "230", attributes={"unit_of_measurement": "V"}, last_changed=old, last_updated=old)
    histories[voltage][0] = histories[voltage][0][:1]
    valid = _breaker_reports(base, settings, now - timedelta(seconds=33))
    with patch.object(base.ha_interface, "get_history_window", side_effect=lambda entity, *args, **kwargs: histories.get(entity, [])), patch.object(base.ha_interface, "api_call", create=True) as api:
        for case in ("missing", "foreign", "unloaded", "mixed", "partial", "stale", "future", "split", "mismatch", "unit", "restored", "clock", "recorder"):
            data = deepcopy(valid)
            if case == "missing":
                data = None
            elif case == "foreign":
                data[0] = "other"
            elif case == "unloaded":
                data[1] = "setup_retry"
            elif case == "mixed":
                data[2] = False
            elif case == "partial":
                data[3].pop()
            elif case == "stale":
                data = _breaker_reports(base, settings, now - timedelta(seconds=61))
            elif case == "future":
                data = _breaker_reports(base, settings, now + timedelta(seconds=1))
            elif case == "split":
                data[3][4][3] = now.isoformat()
            elif case == "mismatch":
                data[3][0][0] = "6.7"
            elif case == "unit":
                data[3][0][4] = "W"
            elif case == "restored":
                data[3][1][5] = True
            elif case == "clock":
                data[3][2][2] = now.isoformat()
            elif case == "recorder":
                histories[settings["relay_entity"]][0][0]["state"] = "on"
            api.return_value = data
            assert resolve_recurring_session(base, settings, now=now)["status"] == "blocked", case
            assert ("car_charging", "manual_metered_session") not in store.records, case
        histories[settings["relay_entity"]][0][0]["state"] = "off"
        api.return_value = valid
        result = resolve_recurring_session(base, settings, now=now)
        assert result["status"] == "ready" and result["observation"]["ev_metered_ac_kwh"] == 0, result
        assert datetime.fromisoformat(result["observation"]["start_deadline"]) == now + timedelta(seconds=27)
        assert api.call_args.args[0] == "/api/template"
        assert "last_reported" in api.call_args.args[1]["template"]

        def changed_during_request(*args, **kwargs):
            """Do not match a later cache revision to a different power sample used for planning."""
            _breaker_event(base, settings["recurring_session"]["power_entity"], "6.5", now - timedelta(seconds=1))
            return _breaker_reports(base, settings, now)

        api.side_effect = changed_during_request
        assert resolve_recurring_session(base, settings, now=now)["status"] == "blocked"


def test_manual_metered_report_at_closure(base):
    """Reproduce the 1.7 s recheck with stable voltage, then the 10 W / 166 mA reading."""
    settings, _, _, _ = _manual_start(base)
    start = base.now_utc
    witness = settings["breaker_witness"]
    voltage = start - timedelta(seconds=59.9)
    _set_entity(base, witness["voltage_entity"], "239.3", attributes={"unit_of_measurement": "V"}, last_changed=voltage, last_updated=voltage)
    closed = start + timedelta(milliseconds=347)
    _breaker_event(base, settings["relay_entity"], "on", closed)
    with patch.object(base.ha_interface, "api_call", create=True) as api:
        # HA writes the children of one packet in sequence. A sample just
        # before the relay edge cannot extend the original grant.
        report = _breaker_reports(base, settings, closed + timedelta(microseconds=100))
        report[3][2][3] = (closed - timedelta(microseconds=100)).isoformat()
        api.return_value = report
        result = resolve_recurring_session(base, settings, now=start + timedelta(seconds=1.7))
        assert result["status"] == "ready", result
        assert datetime.fromisoformat(result["observation"]["start_deadline"]) == start + timedelta(seconds=29.98)
        _breaker_event(base, witness["current_entity"], "0.166", start + timedelta(seconds=2.5408))
        _breaker_event(base, settings["recurring_session"]["power_entity"], "0.01", start + timedelta(seconds=2.541))
        api.return_value = _breaker_reports(base, settings, start + timedelta(seconds=2.542))
        result = resolve_recurring_session(base, settings, now=start + timedelta(seconds=15))
        assert result["status"] == "ready" and result["observation"]["ev_power_kw"] == 0.01, result


def test_manual_metered_five_minute_start(base):
    """Keep the original grant through five minutes of real zero or standby reports, never through a lost report."""
    from unit_test import create_predbat

    for standby in ("zero", "standby", "recent_idle"):
        local = create_predbat()
        settings, store, first, lease = _manual_start(local, recent_idle=standby == "recent_idle")
        start = local.now_utc
        relay = settings["relay_entity"]
        power = settings["recurring_session"]["power_entity"]
        current = settings["breaker_witness"]["current_entity"]
        _breaker_event(local, relay, "on", start + timedelta(seconds=1))
        if standby != "zero":
            _breaker_event(local, current, "0.037", start + timedelta(seconds=7))
            _breaker_event(local, power, "0.003", start + timedelta(seconds=7))
        with patch.object(local.ha_interface, "api_call", create=True) as api:
            for seconds in range(10, 312, 15):
                now = start + timedelta(seconds=seconds)
                last_report = start + timedelta(seconds=2 + (seconds - 2) // 35 * 35)
                api.return_value = _breaker_reports(local, settings, max(last_report, start + timedelta(seconds=7)))
                result = resolve_recurring_session(local, settings, now=now)
                assert result["status"] == "ready" and result["identity"] == first["identity"], (seconds, standby, result)
                assert result["observation"]["ev_metered_ac_kwh"] == 0
                deadline = result["observation"].get("start_deadline")
                if seconds > 190:
                    assert now < datetime.fromisoformat(deadline) <= last_report + timedelta(seconds=60)
                attrs = local.ha_interface.dummy_items[lease]["attributes"]
                attrs.update(valid_from=now.isoformat(), valid_until=deadline or (now + timedelta(seconds=300)).isoformat())
                local.ha_interface.dummy_items[lease]["last_updated"] = now
            session = store.records[("car_charging", "manual_metered_session")]["session"]
            assert session["last_energy_progress_at"] == start.isoformat()
            api.return_value = _breaker_reports(local, settings, now - timedelta(seconds=65))
            assert resolve_recurring_session(local, settings, now=now)["status"] == "blocked"
            _breaker_event(local, current, "28", now + timedelta(seconds=1))
            _breaker_event(local, power, "6.5", now + timedelta(seconds=1))
            api.return_value = _breaker_reports(local, settings, now + timedelta(seconds=1))
            charging = resolve_recurring_session(local, settings, now=now + timedelta(seconds=2))
            assert charging["status"] == "ready" and charging["observation"]["ev_power_kw"] == 6.5, charging
            assert not charging["observation"].get("start_deadline")
            later = start + timedelta(seconds=602)
            _breaker_event(local, power, "6.4", later - timedelta(seconds=5))
            attrs.update(valid_from=(later - timedelta(seconds=8)).isoformat(), valid_until=(later + timedelta(seconds=8)).isoformat())
            local.ha_interface.dummy_items[lease]["last_updated"] = later - timedelta(seconds=8)
            api.return_value = _breaker_reports(local, settings, later - timedelta(seconds=3))
            with patch.object(local, "async_call_notify") as notify:
                assert resolve_recurring_session(local, settings, now=later)["reason"] == "recurring_meter_stopped"
                notify.assert_called_once()


def test_manual_metered_report_limits(base):
    """A report cannot clear a contradiction, substitute for active power or authorise a second closure."""
    from unit_test import create_predbat

    for case in ("amps_only", "excess_amps", "frozen_load", "cold", "bounce", "order", "fault", "expired"):
        local = create_predbat()
        settings, _, _, lease = _manual_start(local, recent_idle=case in ("cold", "bounce", "order", "expired"))
        start = local.now_utc
        relay = settings["relay_entity"]
        power = settings["recurring_session"]["power_entity"]
        current = settings["breaker_witness"]["current_entity"]
        closed = start + timedelta(milliseconds=10 if case == "order" else 600)
        _breaker_event(local, relay, "on", closed, linked=case != "cold")
        if case == "bounce":
            _breaker_event(local, relay, "off", start + timedelta(seconds=1))
            _breaker_event(local, relay, "on", start + timedelta(seconds=2))
        if case == "fault":
            _breaker_event(local, settings["breaker_witness"]["fault_entity"], "on", start + timedelta(seconds=4))
        if case in ("amps_only", "excess_amps", "frozen_load"):
            _breaker_event(local, current, "28", start + timedelta(seconds=6))
        if case in ("excess_amps", "frozen_load"):
            _breaker_event(local, power, "6.5" if case == "frozen_load" else "0.003", start + timedelta(seconds=7))
        with patch.object(local.ha_interface, "api_call", create=True) as api:
            now = start + timedelta(seconds=10)
            api.return_value = _breaker_reports(local, settings, now)
            if case not in ("fault", "amps_only", "excess_amps"):
                if case == "frozen_load":
                    assert resolve_recurring_session(local, settings, now=now)["status"] == "ready"
                    local.ha_interface.dummy_items[lease]["attributes"]["valid_until"] = (start + timedelta(seconds=290)).isoformat()
                now = start + timedelta(seconds=301 if case == "expired" else 195)
                api.return_value = _breaker_reports(local, settings, now)
            result = resolve_recurring_session(local, settings, now=now)
            assert result["status"] == "blocked", (case, result)


def test_manual_metered_steady_charge(base):
    """Reproduce 184 s at 6.147 kW; corroborate active power independently of the common report."""
    settings, store, first, lease = _manual_start(base, recent_idle=True)
    start = base.now_utc
    witness = settings["breaker_witness"]
    config = settings["recurring_session"]
    _breaker_event(base, settings["relay_entity"], "on", start + timedelta(seconds=1))
    for entity, state in ((config["power_entity"], "6.147"), (witness["current_entity"], "27.698"), (witness["voltage_entity"], "222.6")):
        _breaker_event(base, entity, state, start + timedelta(seconds=9))
    _breaker_event(base, config["energy_entity"], "1489.88", start + timedelta(seconds=28))
    assert resolve_recurring_session(base, settings, now=start + timedelta(seconds=30))["status"] == "ready"
    now = start + timedelta(seconds=193)
    load = "sensor.test_independent_load"
    original = base.get_arg

    def args(name, *args, **kwargs):
        """Resolve the inverter's independent total AC load."""
        if name == "load_power":
            return load
        if name == "load_power_invert":
            return False
        return original(name, *args, **kwargs)

    with patch.object(base, "get_arg", side_effect=args), patch.object(base.ha_interface, "api_call", create=True) as api:
        for case in ("stale", "lower", "wrong_unit", "no_report", "foreign", "bad_current", "good"):
            at = now - timedelta(seconds=61 if case == "stale" else 12)
            _set_entity(base, load, "3200" if case == "lower" else "9320", attributes={"unit_of_measurement": "VA" if case == "wrong_unit" else "W"}, last_changed=at, last_updated=at)
            base.ha_interface.dummy_items[witness["current_entity"]]["state"] = "2" if case == "bad_current" else "27.698"
            api.return_value = _breaker_reports(base, settings, now - timedelta(seconds=65 if case == "no_report" else 6))
            if case == "foreign":
                api.return_value[2] = False
            result = resolve_recurring_session(base, settings, now=now)
            if case != "good":
                assert result["status"] == "blocked", (case, result)
                continue
            assert result["status"] == "ready" and result["identity"] == first["identity"], result
            assert datetime.fromisoformat(result["observation"]["start_deadline"]) == at + timedelta(seconds=60)
            assert load in api.call_args.args[1]["template"]
            assert store.records[("car_charging", "manual_metered_session")]["session"]["last_energy_progress_at"] == (start + timedelta(seconds=28)).isoformat()


def test_manual_metered_load_during_renewal(base):
    """An inverter publication during a live fingerprint check must not look like a changed grant."""
    from car_charging_execute import execution_fingerprint
    from unit_test import create_predbat

    for case in ("renew", "explicit", "future", "slow", "repeated", "expired", "low_load", "fault", "revoked", "bad_report"):
        local = create_predbat()
        settings, store, first, lease = _manual_start(local, recent_idle=True)
        settings["ev_charging_priority"] = "now"
        start = local.now_utc
        witness = settings["breaker_witness"]
        config = settings["recurring_session"]
        _breaker_event(local, settings["relay_entity"], "on", start + timedelta(seconds=1))
        for entity, state in ((config["power_entity"], "5.969"), (witness["current_entity"], "27.634"), (witness["voltage_entity"], "217")):
            _breaker_event(local, entity, state, start + timedelta(seconds=9))
        assert resolve_recurring_session(local, settings, now=start + timedelta(seconds=30))["status"] == "ready"
        now = start + timedelta(seconds=276)
        load = "sensor.test_independent_load"
        prior = now - timedelta(seconds=5)
        _set_entity(local, load, "7980", attributes={"unit_of_measurement": "W"}, last_changed=prior, last_updated=prior)
        original = local.get_arg

        def args(name, *args, **kwargs):
            """Use the independent inverter total for the steady-load proof."""
            if name == "load_power":
                return load
            if name == "load_power_invert":
                return False
            return original(name, *args, **kwargs)

        def report(*args, **kwargs):
            """Deliver a newer inverter value while HA returns the unchanged breaker report."""
            nonlocal now
            if api.call_count == 1 or case == "repeated":
                at = now + timedelta(milliseconds=30 if case == "future" else 3)
                now += timedelta(milliseconds=1100 if case == "slow" else 11)
                _breaker_event(local, load, "5900" if case == "low_load" else str(7980 - 10 * api.call_count), at)
                if case == "fault":
                    _breaker_event(local, witness["fault_entity"], "on", at)
                if case == "revoked":
                    _set_entity(local, settings["permission_entity"], "off", last_changed=at, last_updated=at)
            if api.call_count > 1 and case == "bad_report":
                return None
            return reports

        reports = _breaker_reports(local, settings, now - timedelta(seconds=12))
        with patch.object(local, "get_arg", side_effect=args), patch("car_charging_plan._observation_clock", side_effect=lambda: now), patch.object(local.ha_interface, "api_call", create=True, return_value=reports) as api:
            if case == "expired":
                local.ha_interface.dummy_items[lease]["attributes"]["valid_until"] = (now + timedelta(milliseconds=8)).isoformat()
            original_hash = execution_fingerprint(local)
            key = ("car_charging", "manual_metered_session")
            before = deepcopy(store.records[key])
            assert before["session"]["last_checked"] == now.isoformat()
            api.reset_mock()
            api.side_effect = report
            if case == "renew":
                assert execution_fingerprint(local) == original_hash
                assert api.call_count == 2
                saved = store.records[key]["session"]
                assert saved == {**before["session"], "last_checked": now.isoformat()}
                assert saved["identity"] == first["identity"]
                with patch.object(local, "forecast_minutes", local.forecast_minutes + 5):
                    assert execution_fingerprint(local) != original_hash
            else:
                result = resolve_recurring_session(local, settings, now=now if case == "explicit" else None)
                assert result["status"] == "blocked" and store.records[key] == before, (case, result)
                assert 1 <= api.call_count <= 2, case
                if case == "revoked":
                    assert local.ha_interface.dummy_items[settings["permission_entity"]]["state"] == "off"


def test_manual_metered_voltage_during_idle_check(base):
    """Recheck a voltage change during an OFF Recorder flush against the complete new history."""
    from unit_test import create_predbat

    for case in ("stable", "explicit", "future", "slow", "missing", "fault", "revoked", "bad_voltage", "changed_again"):
        local = create_predbat()
        settings, store, _ = manual_metered_inputs(local, consent_minutes=None)
        now = clock = local.now_utc
        histories = manual_metered_idle_history(local, settings, now)
        lease = "binary_sensor." + local.prefix + "_car_charging_slot"
        voltage = settings["breaker_witness"]["voltage_entity"]
        key = ("car_charging", "manual_metered_session")
        pending = False
        reads = 0

        def history(entity, since, end, *, significant_changes_only):
            """Keep the original interval closed while Recorder catches up with the live OFF renewal."""
            nonlocal reads
            assert significant_changes_only is False
            if entity == lease and pending:
                return [histories[entity][0][:-1]]
            if entity == lease and end > now:
                reads += 1
                if case == "changed_again":
                    _breaker_event(local, voltage, "239.3", end + timedelta(milliseconds=1))
            rows = deepcopy(histories[entity][0])
            anchor = since.replace(microsecond=0).isoformat()
            rows[0]["last_updated"] = anchor
            if entity != lease:
                rows[0]["last_changed"] = anchor
            return [[row for row in rows if datetime.fromisoformat(row["last_updated"]) <= end]]

        def flush(seconds):
            """Deliver the voltage update between two reads of the OFF history."""
            nonlocal clock, pending
            assert pending and seconds == 1
            pending = False
            clock = now + timedelta(seconds=8 if case == "slow" else 3.18)
            at = now + timedelta(seconds=4 if case == "future" else 1.35)
            value = "265" if case == "bad_voltage" else "244.6"
            _breaker_event(local, voltage, value, at)
            if case != "missing":
                row = histories[voltage][0][-1]
                histories[voltage][0].append(dict(row, state=value, last_changed=at.isoformat(), last_updated=at.isoformat()))
            if case == "fault":
                _breaker_event(local, settings["breaker_witness"]["fault_entity"], "on", at)
            if case == "revoked":
                _set_entity(local, settings["permission_entity"], "off", last_changed=at, last_updated=at)

        with patch.object(local.ha_interface, "get_history_window", side_effect=history), patch("time.sleep", side_effect=flush), patch("car_charging_plan._observation_clock", side_effect=lambda: clock):
            first = resolve_recurring_session(local, settings, now=now)
            assert first["status"] == "ready", first
            saved = deepcopy(store.records[key])
            pending = True
            result = resolve_recurring_session(local, settings, now=now if case == "explicit" else None)
            assert not pending and reads <= 1, case
            if case == "stable":
                assert result["status"] == "ready" and result["identity"] == first["identity"], result
                assert reads == 1 and store.records[key]["session"] == {**saved["session"], "last_checked": clock.isoformat()}
            else:
                assert result["status"] == "blocked" and store.records[key] == saved, (case, result)


def test_manual_metered_batch_clock(base):
    """A five-minute batch spans meter publications, excluding idle time before closure."""
    from unit_test import create_predbat

    for case in ("normal", "too_much", "late_closure", "reverse"):
        local = create_predbat()
        settings, store, _ = manual_metered_inputs(local, consent_minutes=None)
        start = local.now_utc
        first = resolve_recurring_session(local, settings, now=start)
        config = settings["recurring_session"]
        closed = start + timedelta(seconds=330 if case == "late_closure" else 1)
        _set_entity(local, settings["relay_entity"], "on", attributes={}, last_changed=closed, last_updated=closed)
        if case != "late_closure":
            _breaker_event(local, config["power_entity"], "6.049", start + timedelta(seconds=70))
            _breaker_event(local, config["energy_entity"], "100.03", start + timedelta(seconds=90))
            assert resolve_recurring_session(local, settings, now=start + timedelta(seconds=91))["status"] == "ready"
        at = start + timedelta(seconds=345)
        _set_entity(local, config["power_entity"], "6.147", attributes={"unit_of_measurement": "kW"}, last_changed=at, last_updated=at)
        assert resolve_recurring_session(local, settings, now=start + timedelta(seconds=375))["status"] == "ready"
        _breaker_event(local, config["energy_entity"], {"too_much": "100.95", "reverse": "99.9"}.get(case, "100.52"), start + timedelta(seconds=380))
        result = resolve_recurring_session(local, settings, now=start + timedelta(seconds=390))
        if case == "normal":
            assert result["status"] == "ready" and result["identity"] == first["identity"], result
            assert abs(result["observation"]["ev_metered_ac_kwh"] - 0.52) < 1e-8
        else:
            assert result["reason"] == "recurring_meter_contradiction", (case, result)


def test_manual_metered_delayed_batch(base):
    """Reconcile precisely one proven post-OFF batch without reissuing consent or resetting energy."""
    from unit_test import create_predbat

    restores = ("restore_gap", "restore_current", "restore_again", "restore_total", "restore_on", "restore_late", "restore_fault", "restore_lease", "restore")
    for case in ("gap", "fault", "wrong_energy", "drop", "bounce", "lost_lease", "other_stop", "missing", "write", "short", "tiny_amps", "renewed", "active", "retained", *restores):
        local = create_predbat()
        settings, store, token = manual_metered_inputs(local, consent_minutes=None, target_kwh=22)
        start = local.now_utc.replace(microsecond=0)
        now = start + timedelta(seconds=3200 if case in restores else 1800)
        history = manual_metered_idle_history(local, settings, now)
        config, witness = settings["recurring_session"], settings["breaker_witness"]
        key = ("car_charging", "manual_metered_session")
        relay, energy, power = settings["relay_entity"], config["energy_entity"], config["power_entity"]
        lease = "binary_sensor." + local.prefix + "_car_charging_slot"
        _set_entity(local, power, "0", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=start)
        first = resolve_recurring_session(local, settings, now=start + timedelta(seconds=1))
        assert first["status"] == "ready", first
        progress = start + timedelta(seconds=90.06)
        checked = start + timedelta(seconds=377.64)
        record = store.records[key]
        record["session"].update(last_checked=checked.isoformat(), last_energy=1489.88, last_energy_progress_at=progress.isoformat())
        record["meter_cycle"]["publication"] = [progress.isoformat()] * 2
        if case not in ("active", "short"):
            record.update(active=False, invalid="recurring_meter_stopped" if case == "other_stop" else "recurring_meter_contradiction")
        prior = deepcopy(record)

        def series(entity, points, unit=None):
            """Set an exact clipped Recorder anchor with live endpoint."""
            rows = []
            attributes = {"unit_of_measurement": unit} if unit else {}
            for seconds, state in points:
                stamp = start + timedelta(seconds=seconds)
                rows.append(dict(entity_id=entity, last_changed=stamp.isoformat(), last_updated=stamp.isoformat(), state=state, attributes=attributes))
            _set_entity(local, entity, state, attributes=attributes, last_changed=stamp, last_updated=stamp)
            history[entity] = [rows]

        series(energy, [(90, "1489.85"), (90.06, "1489.88")] + ([(200, "0")] if case == "drop" else []) + [(379.57, "1490.18" if case == "wrong_energy" else "1490.32")], "kWh")
        switches = [(90, "off"), (343, "on")] if case == "short" else [(90, "on")]
        series(relay, switches + ([(158, "off"), (175, "on")] if case == "bounce" else []) + [(347.89, "off")])
        series(power, [(90, "6.049"), (163, "unknown" if case == "gap" else "6.147"), (349.58, "0")], "kW")
        series(witness["current_entity"], [(90, "28.009"), (163, "0.01" if case == "tiny_amps" else "27.698"), (349.58, "0")], "A")
        series(witness["fault_entity"], [(90, "off")] + ([(172, "on"), (173, "off")] if case == "fault" else []))
        renewals = [(t, "off" if case == "lost_lease" and t == 165 else "on") for t in range(90, 346, 15)]
        series(lease, renewals + [(347.44, "off"), (347.46, "off"), (347.6 if case == "renewed" else 373, "on"), (392, "off")])
        # HA records the updated plan separately from the OFF state on the same edge.
        history[lease][0][-3]["last_changed"] = history[lease][0][-4]["last_changed"]
        history[lease][0] = history[lease][0][: -1 if case == "renewed" else -2]
        if case in restores:
            recovered = 1681 if case == "restore_late" else 1636
            series(energy, [(90, "1489.85"), (90.06, "1489.88"), (379.57, "1490.32"), (1500, "1490.33" if case == "restore_total" else "1490.32")], "kWh")
            series(relay, [(90, "on"), (347.89, "off")] + ([(1200, "on")] if case == "restore_on" else []) + [(1500.003, "off")])
            series(witness["fault_entity"], [(90, "off"), (1500, "on" if case == "restore_fault" else "off")])
            series(power, [(90, "6.049"), (163, "6.147"), (349.58, "0"), (1500.002, "unknown"), (recovered, "0")] + ([(1760, "0")] if case == "restore_again" else []), "kW")
            series(witness["current_entity"], [(90, "28.009"), (163, "27.698"), (349.58, "0"), (1490 if case == "restore_gap" else 1500.001, "unknown"), (recovered, "0.1" if case == "restore_current" else "0")], "A")
            _set_entity(local, lease, "off", attributes={}, last_changed=start + timedelta(seconds=1516), last_updated=start + timedelta(seconds=3100))

        def recorded(entity, since, end, **kwargs):
            """Keep the original ON interval distinct from the later synchronised idle restart."""
            if case not in restores or since <= progress:
                return history.get(entity, [])
            anchor = since.replace(microsecond=0)
            if entity == lease:
                rows = [(anchor, anchor)] + [(start + timedelta(seconds=392 if t < 1516 else 1516), start + timedelta(seconds=t)) for t in (600, 1100, 1490, 1516, 2000, 2400, 2800, 3100)]
                return [[dict(entity_id=lease, state="on" if case == "restore_lease" and stamp == start + timedelta(seconds=1100) else "off", last_changed=changed.isoformat(), last_updated=stamp.isoformat()) for changed, stamp in rows]]
            rows = history[entity][0]
            head = [row for row in rows if row["last_updated"] < anchor.isoformat()][-1]
            return [[dict(head, last_changed=anchor.isoformat(), last_updated=anchor.isoformat())] + [row for row in rows if row["last_updated"] >= anchor.isoformat()]]

        if case == "missing":
            del history[power]
        if case == "write":
            store.fail_save = True
        # The regular, independent 20-minute OFF check is exercised by the idle tests.
        with (
            patch.object(local.ha_interface, "get_history_window", side_effect=recorded),
            patch("car_charging_recurring._silent_breaker_idle", return_value=True),
            patch("car_charging_recurring._recovery_breaker_witness", return_value=True),
        ):
            result = resolve_recurring_session(local, settings, now=now)
        if case not in ("active", "retained", "restore"):
            assert result["status"] == "blocked", (case, result)
            if case == "short":
                assert result["reason"] == "recurring_meter_contradiction"
            else:
                assert store.records[key] == prior, (case, result)
            continue
        assert result["status"] == "ready" and result["identity"] == first["identity"], (case, result)
        assert abs(result["observation"]["ev_metered_ac_kwh"] - 0.47) < 1e-8
        saved = store.records[key]["session"]
        assert saved["consent_id"] == token and saved["meter_baseline"] == 1489.85 and saved["last_energy"] == 1490.32
        published = (start + timedelta(seconds=379.57)).isoformat()
        assert saved["last_energy_progress_at"] == published
        if case == "restore":
            assert store.records[key]["meter_cycle"]["publication"] == [(start + timedelta(seconds=1500)).isoformat()] * 2
        if case != "active":
            assert any(value.get("before") == prior and value.get("published") == published for (module, filename), value in store.records.items() if filename.startswith("manual_metered_batch_"))


def _late_meter_inputs(base):
    """Model a final 112 seconds at 6 kW, posted after a confirmed idle check."""
    settings, store, token = manual_metered_inputs(base, consent_minutes=None, target_kwh=22)
    start = base.now_utc.replace(microsecond=0)
    now = start + timedelta(seconds=1900)
    idle = manual_metered_idle_history(base, settings, now)
    config, witness = settings["recurring_session"], settings["breaker_witness"]
    energy, power, relay = config["energy_entity"], config["power_entity"], settings["relay_entity"]
    lease = "binary_sensor." + base.prefix + "_car_charging_slot"
    key = ("car_charging", "manual_metered_session")
    _set_entity(base, energy, "100", attributes={"unit_of_measurement": "kWh"}, last_changed=start, last_updated=start)
    _set_entity(base, power, "0", attributes={"unit_of_measurement": "kW"}, last_changed=start, last_updated=start)
    first = resolve_recurring_session(base, settings, now=start + timedelta(seconds=1))
    assert first["status"] == "ready", first
    progress = start + timedelta(seconds=90.5)
    batch = start + timedelta(seconds=601.5)
    record = store.records[key]
    record["session"].update(last_checked=(start + timedelta(seconds=376)).isoformat(), last_energy=100.06, last_energy_progress_at=progress.isoformat())
    record["meter_cycle"]["publication"] = [progress.isoformat()] * 2
    assert record["session"]["consent_id"] == token and record["session"]["meter_baseline"] == 100
    history = {}

    def series(entity, points, unit=None):
        """Publish the cache endpoint and the matching whole-second Recorder window."""
        attrs = {"unit_of_measurement": unit} if unit else {}
        rows = []
        for seconds, state in points:
            stamp = start + timedelta(seconds=seconds)
            rows.append(dict(entity_id=entity, state=state, attributes=attrs, last_changed=stamp.isoformat(), last_updated=stamp.isoformat()))
        _set_entity(base, entity, state, attributes=attrs, last_changed=stamp, last_updated=stamp)
        history[entity] = [rows]

    series(energy, [(90, "100.02"), (90.5, "100.06"), (601.5, "100.25")], "kWh")
    series(relay, [(90, "on"), (202.5, "off")])
    series(power, [(90, "6"), (204, "0")], "kW")
    series(witness["current_entity"], [(90, "27.7"), (204, "0")], "A")
    series(witness["fault_entity"], [(90, "off")])
    series(lease, [(t, "on") for t in range(90, 201, 10)] + [(205, "off")])
    withdrawn = start + timedelta(seconds=205)
    for row in history[lease][0][1:-1]:
        row["last_changed"] = (start + timedelta(seconds=10)).isoformat()
    idle[energy][0][0]["state"] = "100.25"
    for row in idle[lease][0]:
        row["last_changed"] = withdrawn.isoformat()
    _set_entity(base, lease, "off", last_changed=withdrawn, last_updated=now)
    history[lease][0].extend(deepcopy(idle[lease][0][1:]))
    return settings, store, key, history, idle, progress, batch, now


def test_manual_metered_recorder_lag(base):
    """A newly published total missing only from Recorder must block without retiring the budget."""
    settings, store, key, history, idle, progress, batch, now = _late_meter_inputs(base)
    energy = settings["recurring_session"]["energy_entity"]
    before = deepcopy(store.records[key])
    notices = []

    async def notify(message):
        """Check that only a persistent gap stops the session and notifies the owner."""
        notices.append(message)

    base.async_call_notify = notify
    with patch.object(base.ha_interface, "get_history_window", return_value=[history[energy][0][:-1]]):
        result = resolve_recurring_session(base, settings, now=batch + timedelta(seconds=1))
        assert result["status"] == "blocked" and store.records[key] == before and not notices, result
        result = resolve_recurring_session(base, settings, now=batch - timedelta(milliseconds=50))
        assert result["status"] == "blocked" and store.records[key] == before and not notices, result
        result = resolve_recurring_session(base, settings, now=batch + timedelta(seconds=11))
        assert result["reason"] == "recurring_meter_cycle_unproven" and not store.records[key]["active"] and len(notices) == 1, result
    store.records[key] = before
    with patch.object(base.ha_interface, "get_history_window", return_value=[[history[energy][0][0]]]):
        result = resolve_recurring_session(base, settings, now=batch + timedelta(seconds=1))
        assert result["reason"] == "recurring_meter_cycle_unproven" and not store.records[key]["active"] and len(notices) == 2, result


def test_manual_metered_recover_recorded_batch(base):
    """Recover a stopped ledger only after the meter, supply, permission and idle history agree."""
    from unit_test import create_predbat

    for case in ("missing", "unknown", "reset", "on_gap", "late_off", "new_grant", "fault", "wrong_power", "no_idle", "write", "still_on", "restored", "early_check", "revoked", "bad_current", "grant_change", "no_endpoint", "restored_meter", "valid"):
        local = create_predbat()
        settings, store, key, history, idle, progress, batch, now = _late_meter_inputs(local)
        record = store.records[key]
        record.update(active=False, invalid="recurring_meter_cycle_unproven", notice_sent=True)
        before = deepcopy(record)
        lease = "binary_sensor." + local.prefix + "_car_charging_slot"
        totals = history[settings["recurring_session"]["energy_entity"]][0]
        grants = history[lease][0]
        if case == "missing":
            totals.pop()
        if case in ("unknown", "reset"):
            at = (progress + timedelta(seconds=1)).isoformat()
            totals.insert(2, dict(totals[1], state="unknown" if case == "unknown" else "0", last_updated=at, last_changed=at))
        if case == "on_gap":
            del grants[1:9]
        if case == "late_off":
            grants[12]["last_changed"] = grants[12]["last_updated"] = (progress + timedelta(seconds=118)).isoformat()
        if case == "new_grant":
            grants[13]["state"] = "on"
        if case == "still_on":
            grants[12]["state"] = "on"
        if case == "restored":
            grants[2]["attributes"] = {"restored": True}
        if case == "grant_change":
            grants[3]["last_changed"] = grants[3]["last_updated"]
        if case == "no_endpoint":
            grants.pop()
        if case == "restored_meter":
            totals[1]["attributes"] = {"unit_of_measurement": "kWh", "restored": True}
        if case == "bad_current":
            history[settings["breaker_witness"]["current_entity"]][0][0]["state"] = "1"
        if case == "early_check":
            record["session"]["last_checked"] = (progress + timedelta(seconds=90)).isoformat()
            before = deepcopy(record)
        if case == "fault":
            history[settings["breaker_witness"]["fault_entity"]][0][0]["state"] = "on"
        if case == "wrong_power":
            history[settings["recurring_session"]["power_entity"]][0][0]["state"] = "3"
        if case == "no_idle":
            del idle[lease]
        store.fail_save = case == "write"

        def recorded(entity, since, end, *, significant_changes_only):
            """Keep the original delivery distinct from the final twenty minutes of rest."""
            assert end == now and not significant_changes_only
            if case == "revoked" and entity == lease:
                _set_entity(local, settings["permission_entity"], "off", last_changed=now, last_updated=now)
            return deepcopy((history if since <= progress else idle).get(entity, []))

        with patch.object(local.ha_interface, "get_history_window", side_effect=recorded):
            result = resolve_recurring_session(local, settings, now=now)
            if case != "valid":
                assert result["status"] == "blocked" and store.records[key] == before, (case, result)
                continue
            assert result["status"] == "ready" and result["identity"] == before["session"]["identity"], result
            assert result["observation"]["ev_metered_ac_kwh"] == 0.25 and store.records[key]["idle_proof"]
            assert store.records[key]["session"] == dict(before["session"], last_energy=100.25, last_checked=now.isoformat(), last_energy_progress_at=batch.isoformat())
            assert not store.records[key]["notice_sent"] and store.records[key]["active"] and not store.records[key]["invalid"]
            assert resolve_recurring_session(local, settings, now=now)["observation"]["ev_metered_ac_kwh"] == 0.25
            archives = [value for (_, name), value in store.records.items() if name.startswith("manual_metered_batch_")]
            assert archives == [{"before": before, "published": batch.isoformat(), "total": 100.25}]


def test_manual_metered_meter_gap_stops_once(base):
    """A gap can hide a reset even at the same total; retain the cause across later checks."""
    for state, total in (("unknown", "100"), ("unavailable", "100"), ("unknown", "100.02"), ("unknown", "99"), ("broken", "100"), ("unknown", "unknown")):
        settings, store, _ = manual_metered_inputs(base, consent_minutes=None)
        notices = []

        async def notify(message):
            """Record only notifications sent by the session resolver."""
            notices.append(message)

        base.async_call_notify = notify
        start = base.now_utc
        energy = settings["recurring_session"]["energy_entity"]
        attributes = {"unit_of_measurement": "kWh"}
        _set_entity(base, energy, "100", attributes=attributes, last_changed=start, last_updated=start)
        first = resolve_recurring_session(base, settings, now=start)
        assert first["status"] == "ready", first
        lost, back, now = (start + timedelta(minutes=minutes) for minutes in (10, 11, 12))
        _set_entity(base, energy, total, attributes=attributes, last_changed=back, last_updated=back)
        _set_entity(base, settings["recurring_session"]["power_entity"], "0", attributes={"unit_of_measurement": "kW"}, last_changed=now, last_updated=now)
        rows = [{"entity_id": energy, "state": value, "attributes": attributes, "last_changed": stamp.isoformat(), "last_updated": stamp.isoformat()} for value, stamp in (("100", start), (state, lost), (total, back))]
        with patch.object(base.ha_interface, "get_history_window", return_value=[rows]):
            result = resolve_recurring_session(base, settings, now=now)
        reason = "recurring_meter_contradiction" if total == "99" else "recurring_meter_cycle_unproven"
        assert result["reason"] == reason, (state, total, result)
        assert resolve_recurring_session(base, settings, now=now)["status"] == "blocked"
        record = store.records[("car_charging", "manual_metered_session")]
        assert not record["active"] and record["invalid"] == reason, record
        assert record["session"]["identity"] == first["identity"] and record["session"]["last_energy"] == 100
        if total != "99":
            assert len(notices) == 1 and "meter" in notices[0] and "continuity" in notices[0], notices


def test_manual_metered_live_counter_requires_continuity(base):
    """Only a linked counter can advance an active manual session ahead of Recorder."""
    start = base.now_utc
    attributes = {"unit_of_measurement": "kWh"}

    async def notify(message):
        """Capture the first cause even when the displayed total stays the same."""
        notices.append(message)

    for case in ("linked", "attributes", "cold_attributes", "cold_then_rise", "missing_anchor", "cold_flat", "cold_increase", "lost_then_linked", "unknown", "drop", "truncated", "no_history", "missing_endpoint"):
        settings, store, _ = manual_metered_inputs(base, consent_minutes=None)
        notices = []
        base.async_call_notify = notify
        energy = settings["recurring_session"]["energy_entity"]
        _set_entity(base, energy, "100", attributes=attributes, last_changed=start, last_updated=start)
        first = resolve_recurring_session(base, settings, now=start)
        assert first["status"] == "ready", first
        closed = start + timedelta(seconds=1)
        _set_entity(base, settings["relay_entity"], "on", last_changed=closed, last_updated=closed)
        _breaker_event(base, settings["recurring_session"]["power_entity"], "6.77", start + timedelta(seconds=3))
        if case in ("lost_then_linked", "unknown", "drop"):
            middle = {"lost_then_linked": "100.01", "unknown": "unknown", "drop": "0"}[case]
            _breaker_event(base, energy, middle, start + timedelta(seconds=10), linked=case != "lost_then_linked")
        now = start + timedelta(seconds=20)
        if case in ("attributes", "cold_attributes", "cold_then_rise", "missing_anchor"):
            sink = cache_sink()
            old = {"state": "100", "attributes": attributes, "last_changed": start.isoformat(), "last_updated": start.isoformat()}
            sink.update_state_item(old, energy, True)
            for seconds in (10, 20):
                stamp = start + timedelta(seconds=seconds)
                item = {**old, "attributes": {**attributes, "sequence": seconds}, "last_updated": stamp.isoformat()}
                sink.update_state_item(item, energy, True, old_state=None if case.startswith("cold_") else old)
                base.ha_interface.dummy_items[energy] = sink.state_data[energy]
                if case == "missing_anchor":
                    sink.state_data[energy]["value_history"].clear()
                if case != "attributes":
                    break
                unchanged = resolve_recurring_session(base, settings, now=stamp)
                assert unchanged["status"] == "ready" and unchanged["identity"] == first["identity"], unchanged
                record = store.records[("car_charging", "manual_metered_session")]
                assert record["meter_cycle"]["publication"] == [start.isoformat(), stamp.isoformat()]
                assert record["session"]["last_energy_progress_at"] == start.isoformat() and not notices
                old = item
        if case in ("linked", "attributes"):
            now += timedelta(seconds=10)
        if case not in ("cold_attributes", "missing_anchor"):
            _breaker_event(base, energy, "100" if case == "cold_flat" else "100.02", now, linked=case not in ("cold_flat", "cold_increase"))
        raw = base.ha_interface.dummy_items[energy]
        if case == "no_history":
            raw.pop("value_history")
        if case == "truncated":
            raw["value_history"].pop(0)
        if case == "missing_endpoint":
            raw["value_history"].pop()
        with patch.object(base.ha_interface, "get_history_window", side_effect=AssertionError("unexpected Recorder wait")) as history:
            result = resolve_recurring_session(base, settings, now=now)
            history.assert_not_called()
        if case in ("linked", "attributes"):
            assert result["status"] == "ready" and abs(result["observation"]["ev_metered_ac_kwh"] - 0.02) < 1e-8, result
            assert not notices
            continue
        reason = "recurring_meter_contradiction" if case == "drop" else "recurring_meter_cycle_unproven"
        assert result["reason"] == reason, (case, result)
        assert resolve_recurring_session(base, settings, now=now)["reason"] == reason
        record = store.records[("car_charging", "manual_metered_session")]
        assert not record["active"] and record["invalid"] == reason and record["session"]["last_energy"] == 100
        assert record["session"]["identity"] == first["identity"]
        if case != "drop":
            assert len(notices) == 1 and "continuity" in notices[0], (case, notices)


def run_car_charging_manual_metered_tests(base):
    """Run focused AC-only recurring tests against fresh native fixtures."""
    from unit_test import create_predbat

    tests = (
        test_manual_metered_route_does_not_read_vehicle_soc,
        test_manual_metered_reconsent_does_not_replace_changed_policy_record,
        test_manual_metered_accepts_stale_idle_only_with_recorder_corroboration,
        test_manual_metered_invalid_observation_clock_revokes_consent,
        test_manual_metered_now_start_window,
        test_manual_metered_now_dispatch_window,
        test_manual_metered_now_start_boundary,
        test_manual_metered_cost_and_now_keep_their_schedule_semantics,
        test_manual_metered_consent_revocation_hands_back_without_soc,
        test_manual_metered_allows_only_stale_connection_override,
        test_manual_metered_revokes_for_permission_fault_and_meter_reset,
        test_persistent_manual_metered_session_plans_past_scheduled_departure,
        test_manual_metered_restart_expiry_and_stall_notification,
        test_manual_metered_start_waits_briefly_for_change_only_power,
        test_manual_metered_start_requires_real_edges,
        test_manual_metered_expired_empty_start,
        test_manual_metered_stable_breaker_reports,
        test_manual_metered_report_at_closure,
        test_manual_metered_five_minute_start,
        test_manual_metered_report_limits,
        test_manual_metered_steady_charge,
        test_manual_metered_load_during_renewal,
        test_manual_metered_voltage_during_idle_check,
        test_manual_metered_batch_clock,
        test_manual_metered_delayed_batch,
        test_manual_metered_recorder_lag,
        test_manual_metered_recover_recorded_batch,
        test_manual_metered_meter_gap_stops_once,
        test_manual_metered_live_counter_requires_continuity,
        test_manual_metered_ac_target_default_boundaries_and_completion,
        test_manual_metered_staged_lease_dies_with_consent,
    )
    for test in tests:
        test(create_predbat())
    return False
