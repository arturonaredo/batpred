"""Check an immutable home update before testing or packaging it; never deploy or fetch."""

import argparse
import ast
from pathlib import Path
import re
import subprocess

CASES = {
    "car_planning_recurring": [
        "test_inactive_recurring_session_recovers_after_proven_unplug_and_telemetry_gap",
        "test_recurring_meter_stop_rejects_zero_soc_even_with_fresh_source_time",
        "test_arrival_after_idle_recorder_restart",
        "test_silent_idle_arrival_needs_continuous_off_lease",
        "test_recurring_relay_ack_keeps_catch_up_lease",
        "test_recurring_zero_off_interval_keeps_live_guards",
    ],
    "power_readiness": [
        "test_cost_rejection_keeps_the_cheap_household_buffer",
        "test_full_first_night_does_not_exhaust_second_night_retries",
        "test_current_cheap_charge_does_not_worsen_later_household_peak",
        "test_later_peak_comparison_rejects_worse_or_missing_evidence",
    ],
}


def check_release(root, candidate, installed, canonical, cases=CASES):
    """Block lost ancestry and missing regression registrations, even with a green smaller suite."""
    for commit in (candidate, installed, canonical):
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("Supply exact commit IDs, not branch names")
    for parent in (installed, canonical):
        if subprocess.run(["git", "merge-base", "--is-ancestor", parent, candidate], cwd=root).returncode:
            raise ValueError(f"Candidate does not contain required history: {parent}")
    for group, required in cases.items():
        source = subprocess.check_output(["git", "show", f"{candidate}:apps/predbat/tests/test_{group}.py"], cwd=root)
        functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        runner = functions.get(f"run_{group}_tests")
        references = {node.id for node in ast.walk(runner) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)} if runner else set()
        missing = set(required) - (references & functions.keys())
        if missing:
            raise ValueError(f"Missing home regression definitions or registrations: {sorted(missing)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("candidate", "installed", "canonical"):
        parser.add_argument(name, help=f"Full {name} commit ID")
    args = parser.parse_args()
    check_release(Path(__file__).resolve().parents[1], args.candidate, args.installed, args.canonical)
    print("Home lineage and regression registrations verified; run the full suite on this commit.")
