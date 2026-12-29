# EV A Manual Metered Recurring Session Implementation Plan

> **For agentic workers:** Implementation and verification were carried out in this worktree; an independent read-only review was completed. Tasks use test-first cycles.

**Goal:** Add an opt-in recurring EV charging route that uses an operator's temporary consent and a dedicated AC energy counter without fabricating a vehicle SoC observation.

**Architecture:** Keep the existing recurring-session path unchanged unless `manual_metered: true` is explicitly selected. An edge-triggered Predbat consent switch creates an in-memory, expiring, single-session token; the switch remains on for visibility and explicit revocation, but cannot re-grant after expiry until toggled off and on. A new AC-only resolver uses the configured meter and power readings for progress and revocation. Planning and execution use a session-relative energy target derived from the configurable AC kWh target, while the existing battery, power, lease, permission, and household fallback guards remain authoritative.

**Tech Stack:** Python, Predbat `CONFIG_ITEMS`, Home Assistant state/cache and service wrappers, existing recurring EV planner/executor, native unit-test registry.

**Spec:** User request in the current conversation checkpoint.

## Global Constraints

- Work only in `/root/Documents/Worktrees/batpred-eva-d28`, branch `fix/eva-d28`, based on `654393a4256b964365671ea7c4c1e3dc8eb644d3`.
- Do not deploy, push, or resolve the separate Household conflict.
- Preserve the normal path when the new manual-metered opt-in is absent or false.
- Never label a session-relative or meter-derived value as an observed vehicle SoC; expose no fabricated `soc_observed_at`.
- Revoke manual authority on expiry, restart, permission loss, fresh disconnect/fault, invalid meter/power evidence, and completion; never persist the consent token.
- Permit stale idle telemetry only after clipped Recorder evidence proves stable relay/meter/zero-power, renewed OFF lease, zero current, no breaker fault and recent changing voltage; age or voltage alone is insufficient. Revoke consent on an invalid observation clock.
- Preserve the existing executor lease and household guards, nominal/PV10 power envelope, 6000 W limit, 25/20 domestic battery thresholds, 6.77 kW vehicle model, and measured AC energy accounting.
- Save test output under `/tmp/opencode/eva-d28/`; make a local commit and leave the worktree clean and inactive.

## Review Focus

- A restored or forgotten consent switch must not grant authority at startup; only a new explicit operator action creates a token.
- A stale but valid connection state may be overridden by consent, while a fresh disconnect, invalid state, or configured quality fault revokes it.
- A new token cannot erase a retained ledger after any policy-bound mapping changes; the unchanged policy still permits a fresh session.
- The target is AC energy from the current meter baseline, not an absolute vehicle SoC; target completion must stop further EV charging without inventing observation timestamps.
- Meter reset, rollover, stale/future timestamps, invalid units, out-of-range power, invalid observation clock, and no-draw timeout must withdraw EV authority and preserve household fallback.
- Existing recurring sessions and `car_charging_plan_mode: off` must behave identically when manual metering is not enabled.

---

### Task 1: Temporary consent and native controls

**Files:**
- Modify: `apps/predbat/config.py`
- Modify: `apps/predbat/userinterface.py`
- Create: `apps/predbat/car_charging_consent.py`
- Test: `apps/predbat/tests/test_userinterface.py`
- Test: `apps/predbat/tests/test_car_charging_consent.py`

**Interfaces:**
- `grant_manual_consent(base, minutes, now=None) -> str` stores a fresh runtime-only token and expiry on `base`.
- `current_manual_consent(base, now) -> dict | None` returns `{id, expires_at}` only while that same runtime token remains valid.
- `revoke_manual_consent(base) -> None` removes the token.
- A new turn-on edge for `switch.predbat_car_charging_manual_consent` grants; turn-off revokes. After expiry, a still-on switch does not re-grant. Startup resets the switch to off, and settings-file restores cannot re-arm consent.
- Add `car_charging_manual_consent_minutes` (5–720, default 480) and `car_charging_ac_energy_kwh` (1–22, default 22) input-number controls.

- [x] Write and run failing tests for explicit grant, expiry, revocation, startup-restored switch, and no re-grant without an off/on edge.
- [x] Implement the helper and controls, then rerun the focused tests.

### Task 2: AC-only recurring session reconciliation

**Files:**
- Modify: `apps/predbat/car_charging_config.py`
- Modify: `apps/predbat/car_charging_recurring.py`
- Test: `apps/predbat/tests/test_car_planning_recurring.py`

**Interfaces:**
- Only `recurring_session.manual_metered is True` selects the new resolver; absent/false preserves the existing resolver.
- The new resolver requires a live in-memory consent token, explicit policy/control/permission, a stable AC meter, and valid power evidence. It stores a token ID with the single session but never persists token authority.
- A session-relative delivered-energy estimate and meter delta are reported with `ev_soc_is_estimate: true`, a non-observation source label, and `soc_observed_at: None`.
- Stale, recognized connection telemetry can be accepted while consent is valid. Fresh disconnects, invalid/fault states, permission loss, invalid measurements, meter contradiction, expiry, and restart/re-consent mismatch revoke authority.
- No-progress while the relay is on reaches the existing stall interval, blocks the session, and sends at most one configured HA notification for that stopped session.

- [x] Add failing tests for fresh/stale connection handling, no-SOC operation, expiry/restart, permission and fault revocation, meter validation, no-draw stop/notice, target completion, retained policy, corroborated idle history, and invalid observation clocks.
- [x] Implement the isolated resolver and rerun the recurring-session tests.

### Task 3: Session-relative planning and dispatch

**Files:**
- Modify: `apps/predbat/car_charging_config.py`
- Modify: `apps/predbat/car_charging_plan.py`
- Modify: `apps/predbat/car_charging_execute.py`
- Test: `apps/predbat/tests/test_car_planning_recurring.py`
- Test: `apps/predbat/tests/test_car_planning_actual.py`

**Interfaces:**
- In the manual-metered mode, derive the simulated battery target from the requested AC kWh and existing EV efficiency, capped/validated against vehicle battery capacity; use the meter delta for actual completion.
- `cost` continues to use the configured ready-by deadline; `now` continues to force immediate charging regardless of price.
- Execution revalidates the live consent, configured AC target, session identity, meter evidence, and all existing independent EV and household safeguards before dispatch/lease renewal.

- [x] Write and run failing tests for 1 kWh and default 22 kWh targets, price-sensitive COST versus price-insensitive NOW, target completion, lease revocation, household-only fallback, and unchanged opt-out behavior.
- [x] Implement the minimal target plumbing and rerun the focused planning/execution tests.

### Task 4: User documentation and examples

**Files:**
- Modify: `docs/car-battery-planning.md`
- Modify: `docs/car-charging-examples.md`
- Modify: `templates/deye_solarman.yaml`

- [x] Document manual consent and expiry, the AC-only estimate and non-observed SoC semantics, Tuya counter requirements, revocation/notification behavior, corroborated stale-idle evidence, and the 05:40 ready-by / NOW examples.
- [x] Add a concrete YAML example and a Home Assistant card for the two controls; keep all new behavior explicitly opt-in.

### Task 5: Full verification and local close-out

**Files:**
- Review all changed files and the final diff.

- [x] Run the focused recurring and actual-execution tests, then the required full suite with `PREDBAT_JOINT_TEMPLATE_REQUIRED=1`; save complete outputs under `/tmp/opencode/eva-d28/`.
- [x] Run the repository pre-commit checks and resolve only task-owned failures.
- [x] Run GitNexus `detect-changes --scope all --repo .`, verify its 16-file result matches the staged worktree, then review the final diff. It reports 414 affected processes and `CRITICAL` risk; this warning remains unwaived.
- [ ] Commit only the task-owned paths on `fix/eva-d28`; verify the commit, clean status, branch reference, and that no task process is still using the worktree.
