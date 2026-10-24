# Verification evidence - Predbat CT150, 2026-10-24

All logs live in `coverage/logs/`. Every run used `PREDBAT_JOINT_TEMPLATE_REQUIRED=1` and was executed
from `coverage/`, as `AGENTS.md` requires.

## Full suite

| Log | Unique groups run | PASSED | FAILED |
|---|---|---|---|
| `run_all_final.log` | **395 / 395** | 404 | **0** |
| `run_all_complete.log` | 387 / 395 | 395 | 0 |
| `run_all_verified.log` | 387 / 395 | 395 | 0 |
| `run_remaining_final.log` | 8 | (see below) | 0 |
| `run_remaining_ml_debug.log` | 8 | (see below) | 0 |

`run_all_final.log` is the single complete run of the whole registry: **395 of 395 groups executed,
0 FAILED**, finishing with `**** All tests passed (total time: 216.99s) ****`.

The two later runs are a re-verification of the same tree after the documentation and dictionary
changes. The harness restarted twice during them and cut the tail of the long ML groups; the
remaining 8 groups were then run on their own and all passed:

```
**** Test load_ml PASSED in 108.77s ****
**** Test load_ml_rollout PASSED in 1.07s ****
**** Test ml_memory PASSED in 0.12s ****
**** Test ml_training_perf PASSED in 12.27s ****
**** Test debug_history PASSED in 0.02s ****
**** Test debug_history_capture PASSED in 0.32s ****
**** Test debug_history_capture_alignment PASSED in 0.06s ****
**** Test debug_history_count_range PASSED in 0.01s ****
**** All tests passed (total time: 122.62s) ****
```

Union of the groups executed across the logs: **395 of 395**, with none left out.

## Random scenario suite

`run_random.log`: `--random-run --random-template cases/predbat_debug_agile1.yaml
--random-scenarios cases/random_scenarios.yaml` -> `Wrote 20 result(s) to random_results.json
(20 passed, 0 failed)`.

## Pre-commit

`pre_commit_final7.log`: `pre_commit run --all-files` -> exit 0, **14 / 14 hooks Passed** (ruff,
black, cspell, cspell dictionary sorter, markdownlint, yaml/json/json5 checks, interrogate, and the
repository's own export-limit and triage hooks).

## Regression test for the reconstructed integration adjustments

`apps/predbat/tests/test_car_manual_soc_joint.py`, registered as the `car_manual_soc_joint` group.
`run_car_manual_soc_joint.log` and `run_remaining_final.log` cover it.

It was checked that the test can fail, not only that it passes:

- Reverting the mirror guard (`car_manual_soc_mirror` no longer skipping the joint-managed car)
  -> `ERROR: j4 untouched kwh 0.0`, the group fails.
- Reverting the Octopus battery size branch -> `ERROR: j8 provisional kept soc [75.0]`, the group
  fails.
- With both adjustments in place the group passes.

## Home Assistant install, read-only checks

Verified through the MCP gateway, never modified:

| Check | Value |
|---|---|
| Add-on | `6adb4f0d_predbat`, `installed_version 1.7.1`, `auto_update: false`, `in_progress: false` |
| Self-reported build | `v9.4.6 (main-cca8967f-tree-b6795e715393)` |
| Battery window select | `select.predbat_joint_battery_min_window_minutes` = `5`, options `["5","15","30","60"]` |
| Charging guards | `predbat.control_conflicts` = 0, `predbat.control_failures` = 0 |
| Deye/Solarman | `sensor.predbat_deyesolarman_0_charge_limit` = 10, present |

## Known pre-existing defect, not caused by this work

`predbat.status` intermittently reads
`Error: Exception raised 'float' object cannot be interpreted as an integer`, raised at
`output.py:3365` in `yesterday_reconstruct_car_slots` by `range(start_minutes, end_minutes, PREDICT_STEP)`
over float bounds.

- The function is byte-identical between upstream `v9.4.6` and this workspace (sha256 of the
  function: `7815c8fbf43a5187f7cf019262e589351aa00086f854794a456671e85e677a7c` in both).
- The first occurrence in the Home Assistant history is `2026-10-23T23:40:04Z`. This workspace was
  created at `2026-10-24T00:17Z`, 37 minutes later, and nothing was ever deployed from here.
- It is intermittent and self-recovering: the state returns to Demand about 35 seconds later.

Not fixed, because fixing it would require changing `output.py` and possibly deploying, which is
outside the scope of this initialisation.
