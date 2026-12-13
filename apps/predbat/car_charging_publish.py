"""Attach planning diagnostics to existing native car entities, never authorise execution."""

from copy import deepcopy


def _charging_message(report):
    """Explain EV availability independently of the domestic handback and actual power flow."""
    reason = report.get("ev_withdrawal_reason") or report.get("household_unavailable_reason") or report.get("execution_reason")
    # cspell:disable -- Spanish dashboard labels
    if reason in ("connection_not_confirmed", "ev_not_home"):
        return "Esperando a que se confirme la conexión del coche."
    if reason == "recurring_meter_stopped":
        return "Carga bloqueada: el contador no avanzó. Comprueba el coche y la conexión."
    if reason == "recurring_power_unconfirmed":
        return "Esperando una lectura de potencia del cargador posterior al encendido."
    if reason in ("ev_pause_threshold", "ev_restart_threshold"):
        return "Carga en pausa para proteger la reserva de la batería de casa."
    if reason == "ev_target_already_reached":
        return "El nivel de carga indicado ya alcanza el objetivo."
    if reason == "recurring_arrival_soc_pending":
        return "Esperando una lectura reciente de la batería del coche."
    if report.get("status") == "applied" and not report.get("domestic_only"):
        if report.get("vehicle_finishing"):
            return "Tramo final al 100 %: el coche decide cuándo dejar de consumir."
        return "Plan de carga aceptado. La potencia medida indica si el coche está cargando."
    return None
    # cspell:enable


def car_plan_attributes(report):
    """Keep forecast diagnostics distinct from the native current-interval lease fields."""
    if not isinstance(report, dict):
        return {}
    full_plan = report.get("status") == "applied" and report.get("requested_ev_target_met") is True and not report.get("domestic_only") and not report.get("vehicle_finishing")
    conflict = report.get("status") == "safety_economics_conflict"
    return {
        "source": "predbat",
        "plan_status": report.get("status"),
        "plan_reason": report.get("execution_reason"),
        "plan_message_es": _charging_message(report),
        "household_message_es": "El plan de casa no supera las comprobaciones de seguridad y coste." if conflict else None,  # cspell:disable-line
        "ev_estimated_finish": report.get("ev_window_end_at") if full_plan else None,
        "plan_generated_at": report.get("generated_at"),
        "plan": deepcopy({key: value for key, value in report.items() if key != "preview"}),
    }


def publish_car_charging_report(base, report):
    """Update diagnostic attributes without changing ON/OFF, planned authority or lease expiry."""
    entity = "binary_sensor." + base.prefix + "_car_charging_slot"
    previous = getattr(base, "dashboard_values", {}).get(entity, {})
    if isinstance(report, dict) and report.get("status") == "disabled" and not previous:
        # Merely importing the optional planner must not create a car entity in
        # an ordinary household installation with no car publication.
        return
    state = previous.get("state", "off")
    attributes = {
        "planned": [],
        "source": "predbat",
        "lease_version": 1,
        "valid_from": None,
        "valid_until": None,
        **previous.get("attributes", {}),
        **car_plan_attributes(report),
    }
    base.dashboard_item(entity, state=state if state in ("on", "off") else "off", attributes=attributes)
