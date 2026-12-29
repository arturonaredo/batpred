---
type: guide
---

# EV and battery planning

Predbat can plan a fixed-rate EV and the home battery together using native tariffs,
household forecasts, solar forecasts and battery constraints. The objective is a
low-cost whole-house outcome by departure, not just the cheapest rate for the car.
Household demand is never silently shifted or shed; the EV remains off or at its
configured full charging power.

This is an opt-in planning and execution path, currently limited to **one car and
one inverter**. Software validation does not establish physical commissioning,
electrical safety, sustained charging delivery or completion by departure. Those
remain unverified until separately demonstrated on the installation.

## Modes and native integration

Set the flat `apps.yaml` argument `car_charging_plan_mode`:

Quote the literal `"off"` in YAML so it is not parsed as a boolean.

| Value | Behaviour |
| --- | --- |
| `off` (default, including omission) | Preserve ordinary Predbat planning, execution and publication. |
| `shadow` | Search and replay on isolated inputs; no candidate actuator commands or executable EV authority. Ordinary native execution remains unchanged. |
| `apply` | Explicitly request execution through native plan, inverter execution and car-slot publication seams, subject to every execution guard. |

The planning report is carried by the **existing car charging slot attributes**,
with `source: predbat`; no separate planning sensor or second EV controller is
introduced. A report or a future charging window is not permission to energise.
Only the current accepted command and a valid expiring lease can grant authority
in apply mode. The sole external EV executor retains physical relay ownership.

Apply rejects configured native `hypervolt_control`, `gateway_evc_control`,
`myenergi_zappi_control`, `ge_cloud_evc_control`, `ohme_control` or `wallbox_control`,
including control retained by an already initialised component. These independent
polling loops do not rely on the plan-executed hook and cannot share ownership
with the external executor. A temporary native control switch being off is not
sufficient: configure those control options off before requesting apply. Enabling
them later invalidates the candidate or lease on its next validation. Automatic
shared control and outstanding held-charger state also block apply until ownership
has been released and settled outside this path. Shared ownership records must be
restored successfully and pending saves settled, even with control disabled. This
includes Wallbox's retained pause/schedule releases. Hypervolt's own outstanding
releases (including absent chargers) and unread or unsaved ownership records must
likewise settle first. This gate
does not disable, release or commission either controller, and cannot discover
every unrelated external writer.

Native forecasts supply battery capacity, reserve, energy, charge/discharge rates,
losses, car capacity/rate/target, tariffs and household/PV demand. Existing
`car_charging_soc`, `car_charging_plugged` and `import_limit` mappings are reused.
The car's existing `car_charging_rate` and `car_charging_loss` supply explicit power
and efficiency; no installation-specific charger rating is assumed.

## Flat configuration

All arguments below sit beside the existing car and inverter arguments in the
Predbat profile, **not in a new feature-specific YAML block**. Nested values such
as session evidence remain values of their documented flat argument.

| Argument | Meaning |
| --- | --- |
| `car_charging_plan_mode` | `off`, `shadow` or explicitly authorised `apply`. |
| `import_limit` | Positive whole-site import ceiling used by planning; not an electrical clamp. |
| `load_limit` | Explicit aggregate household plus EV AC load-port limit, distinct from import. |
| `car_charging_control_model` | `native`, hypothetical shadow-only `deye_tou`, or capability-constrained `deye_solarman`. Selecting a model does not enable hardware capabilities. |
| `car_charging_session` | Dated expected availability: offset-aware `available_from`, `departure`, observed `soc_kwh` and `soc_observed_at`. |
| `car_charging_soc_max_age_minutes` | Maximum SOC observation age; default 60 minutes, maximum 1440. |
| `car_charging_battery_pause_soc` / `car_charging_battery_restart_soc` | Domestic-battery EV pause/restart thresholds; defaults 15 / 25 percent. |
| `car_charging_min_off_minutes` | Minimum EV OFF interval: 5–60 whole minutes (default 10), or explicitly `0` for no fixed delay. Use zero only if the charger allows immediate restart. |
| `car_charging_priority` | `cost` (default), `asap`, `now`, `solar`, or a watched HA dropdown. |
| `car_charging_self_consumption_first` | Default false; with shared grid support, first try a complete continuous candidate using native Demand in the current step. COST also compares the separately validated ordinary candidate and keeps Demand on cost ties; a feasible Demand step must not repeatedly defer cheaper charging now. Both native replays must pass. Other priorities retain the Demand-first fallback. Not a ban on economically useful import. |
| `battery_terminal_min_soc` | End-of-horizon domestic floor; defaults to the configured reserve. |
| `car_charging_search_beam_width` | Initial bounded search width; default 128, maximum 512. APPLY/COST also refines at most four representative continuous starts at width 512, even if the initial search is feasible; all earlier candidates remain eligible and both native replays must pass. The configured value is unchanged and actual per-attempt widths are reported. |
| `car_charging_soc` / `car_charging_soc_unit` | Current EV SOC mapping; `%` by default, or explicitly configured `kWh`. The native fetch path uses the same units. Existing explicit manual EV SOC retains precedence, without substituting for physical execution evidence. |
| `car_charging_relay` | Actual relay state and transition time; not a command target owned by this planner. |
| `car_charging_plugged` / `car_charging_plugged_response` | Connection observation and accepted states, separate from permission. |
| `car_charging_warning_states` | Additional exact connection states accepted with a deduplicated log-only warning; default empty. |
| `car_charging_state_validity` | Optional `{attribute, valid_states}` telemetry quality policy; no vendor-specific marker is assumed. |
| `car_charging_permission` | Schedule permission observation; only exact `on` grants permission. |
| `car_charging_allow_stale_soc_preview` | Default false; allow a labelled last-known SOC assumption in shadow only, retaining freshness blockers. |
| `car_charging_use_preconnection_soc_estimate` | Default false; for recurring sessions, allow an old but valid numeric SOC as an explicitly labelled starting estimate when both actual SOC and connection timestamps are configured. Republishing the cached value is not a new observation, and an old 100% never marks the target observed. |
| `car_charging_control_verified` | Default false; operator attestation of commissioning for the selected hardware, topology, limits and controller. Not physical proof. |
| `car_charging_executor_verified` | Default false; separate attestation that the sole external executor independently rejects invalid and expired version-1 leases, even if Predbat stops. |
| `car_charging_plugged_observed_at` / `car_charging_soc_observed_at` | Offset-aware timestamps of the actual field observations, not cache-read times or unrelated messages. |
| `inverter_grid_support` | Cached peak-shaving `enabled_entity` and `limit_entity` observations for the optional sharing model; not a hardware write. |
| `car_charging_confirmed_session` | Explicit operator baseline: `confirmed_at`, unchanged `departure`, `soc_kwh`, dedicated cumulative `energy_entity` / `energy_kwh`, and `power_entity`. |
| `car_charging_control_authorised` | Default false; explicit execution request for the metered shared-support path, distinct from commissioning verification. |
| `car_charging_error_acknowledgement` | Exact configured `state`, original `observed_at`, `acknowledged_at` and unchanged `departure` for an operator-attributed interruption event. Never a general error allowlist. |
| `car_charging_household_fallback` | Default false; withdraw EV authority before household execution. Legacy handback requires observed relay OFF. |
| `car_charging_household_economic_fallback` | Default false and requires `car_charging_household_fallback: true`. Separately opts into domestic-only optimization after the joint EV plan is absent or rejected. Requires the shared Deye/Solarman profile, explicit execution authorization or commissioning attestation, configured grid-support observations and complete nominal/PV10 native replays. It does not require EV SOC, meter or permission reads. |
| `car_charging_home` | Optional vehicle tracker; only `home` counts as present. |
| `car_charging_partial_target` | Default false; separately authorise a validated partial shared-support apply target while retaining the original request and shortfall. |
| `car_charging_recurring_session` | Off-by-default standing policy, mutually exclusive with dated and confirmed sessions; see below. |
| `car_charging_manual_consent` | Off by default. Manual AC-meter preference without a timer; not a relay command. |
| `car_charging_ac_energy_kwh` | Native UI AC-meter target for the manual route; 1–22 kWh, default 22. This is not a vehicle SoC target. |
| `battery_min_window_minutes` | Optional override of the native saved battery minimum-window select; see below. |

Entity-valued car mappings follow native car order. This does not extend the
one-car/one-inverter execution boundary. Unknown or malformed planning inputs,
non-finite values and missing forecasts fail closed.

### Device cadence and measurement tolerances

These flat `car_charging_*` arguments describe device reporting cadence and
measurement uncertainty. Choose them from the actual meter and vehicle behaviour;
loosening a tolerance is not reconciliation of contradictory delivery evidence.
Invalid, non-finite or out-of-range values are rejected.

| Argument | Default | Allowed range |
| --- | --- | --- |
| `car_charging_meter_stall_seconds` | 600 | 30–7200 seconds |
| `car_charging_soc_recent_seconds` | 180 | 1–3600 seconds |
| `car_charging_soc_tolerance_kwh` | 0.5 | 0–5 kWh |
| `car_charging_soc_tolerance_percent` | 5 | 0–20 percent |
| `car_charging_meter_power_tolerance_percent` | 10 | 0–50 percent |
| `car_charging_meter_energy_tolerance_kwh` | 0.1 | 0–2 kWh |
| `car_charging_session_energy_tolerance_kwh` | 0.5 | 0–5 kWh |
| `car_charging_idle_power_kw` | 0.01 | 0–0.1 kW |

### Connection, observations and consent

Expected arrival is a forecast input, not a connection signal. Availability and
departure round inward to five-minute steps; no delivery is allocated before
arrival or after departure. Past arrival is allowed only with a future departure
and suitable evidence. Dated sessions expire rather than silently renewing tomorrow.

Connection codes have no built-in numeric meaning. Configure normal states and
optional warning states using the integration's real vocabulary. Warning states
do not waive permission, metering, telemetry quality or executor checks. Neither
list may accept HA `unknown` or `unavailable`. A configured quality attribute must
be present and valid. Unrecognised error states require exact-event acknowledgement
where that session path supports it; a later error publication is not covered.

Cached state is not proof of device freshness. Retain actual field timestamps and
HA publication times separately; never replace them with cache access time. The
clock used to assess freshness and elapsed OFF time is read after observations,
not rounded to the five-minute forecast start. Configured unavailable observations
do not silently fall back to older dated data. A stale-SOC shadow assumption stays
conditional and blocked from execution; malformed or future data is not substituted.

Relay ON stays ON even after a recent transition. OFF duration is elapsed time,
rounded down, not cooldown remaining. A missing configured relay blocks planning.
Any model-only assumption without a relay observation cannot authorise energising.

## Charging priorities

| Priority | Preference |
| --- | --- |
| `cost` | Compare whole-house economic outcomes over the complete forecast horizon while meeting the EV target by departure, including solar opportunity cost, cycling and terminal energy. A cheaper validated split schedule may beat continuity. |
| `asap` | Prefer nearby useful solar, then the next lower import-rate band, with an earlier deadline-preserving fallback. |
| `now` | Require a validated start in the current control interval, including any separately authorised partial alternative. If that start is rejected, an opted-in household-readiness profile may separately stage a validated later full-target plan; it never authorises a current start. |
| `solar` | Use forecast household PV surplus only, with an independent fresh local-meter gate. No grid/battery fallback for EV charging. |

ASAP checks starts within 30 minutes with conservative surplus covering full EV
power for at least 15 minutes, or the complete shorter block. It then tries the
first lower tariff band, including a current band already below its predecessor.
Up to twelve preferred and twelve earlier fallback starts are considered at
five-minute resolution before the ordinary validated search. Full target and both
native replays still take precedence over waiting for a cheaper opportunity.

On explicit `apply` with the supported shared Deye/Solarman model, a rejected
NOW start may also try one bounded deferred alternative when household fallback,
power readiness and a qualifying cheap band are currently enabled. That profile
uses the current request and forecast; it does not depend on the previous report
or a home-SOC increase. Separately, a recovery retry is available for `now` or
`asap` when the previous evaluation for the same priority, target and departure
ended without a plan and observed home-battery SOC has since risen. Either
alternative starts no earlier than the next five-minute control interval, keeps
the current target and departure, and must meet the full target in both complete
native replays before staging. Neither grants NOW an immediate start. Unsupported
controls, missing cheap/readiness opt-in, changed recovery-session inputs,
unchanged recovery SOC or failed replay leave the corresponding alternative
unavailable. SOLAR has no such grid/battery fallback.

The cost path ranks up to twelve continuous candidates against an unrestricted
schedule. These are bounded searches, not proofs of global optimality.

COST compares independently replayed battery plans with the **same fixed EV
reservation and delivery**, forecasts, initial state, cycle cost and terminal
energy valuation. An unsafe ordinary native battery plan does not approve a
candidate. For a bounded set of schedules, an additional reference search may
instead use the current cycle's native eligible low-rate windows, without reading
the candidate's battery actions. Its whole-percent targets must respect reserve,
manual controls and battery window commitments, and pass both complete native
scenarios before their costs can be used. Reports distinguish this generated
reference from the ordinary native plan and retain the ordinary rejection.

The reference search is bounded and does not establish a global optimum. A safe
reference found before refinement ends remains eligible; an exhausted search
without a fully validated reference does not grant authority. Domestic-plan
replacement still requires material improvement without regression in either
scenario. A selected paired-safe reference may instead be retained as an
explicit equal-cost alternative, with no claimed battery-plan saving. Changes
to its eligible native windows invalidate the economic receipt.

An already active relay first tries continuation without inventing another OFF
interval. When import prices are flat until departure and grid support is enabled,
COST prefers the cheapest accepted plan that keeps an active EV on for the current
step, even if delaying would lower household costs. If no such plan passes both
replays and the economic checks, stopping remains possible. This preference never
extends a lease or bypasses dispatch checks.
NOW still obeys availability, consent, reserve, hysteresis and cooldown;
`immediate_start_not_validated` is a bounded search result, not physical impossibility.
A satisfied target requests no new start. During a vehicle-controlled finish
at 100%, COST only considers continuing the existing draw: it cannot move
those two steps to a cheaper period. Priority changes take effect on the
next update-loop tick, not as direct relay commands.

`car_charging_priority` may reference an HA `input_select` or `select` whose values
are the supported policies. Add that entity to the existing `watch_list` for prompt
replanning. Missing or unavailable selections fail validation. Changes invalidate
the old receipt, including when a selection changes during calculation.
Existing `car_charging_plan_smart` and `car_charging_plan_max_price` do not select
these policies; more expensive eligible energy may still be needed for departure.

### Solar-only delivery

Eligible ON steps require lower-forecast PV, after conversion/caps, to cover the
higher household forecast plus full EV power. They use Demand rather than a
domestic grid-charge request, and independent replay must show no domestic battery
depletion. Whole-house losses and imports remain visible: solar-only EV does not
mean zero whole-house import.

Dispatch and lease renewal also check existing local `pv_power` and `load_power`
mappings with explicit W/kW units, readings under 60 seconds old and alignment
within 30 seconds. Starting requires 200 W extra headroom; continuation still
requires full EV power. When already charging, separately metered EV power is
subtracted from household load. The supported topology is one non-inverted
household power reading including the EV, with the shared single-inverter adapter.
Solar leases last at most 60 seconds and cannot outlive reading freshness. Missing
or lost surplus withdraws authority for the external executor, never switches the
relay directly, and is not an instantaneous electrical clamp.

Solar may miss departure. Any separately authorised partial plan retains the
original request and shortfall. Choosing solar does not renew consent or authorise
partial delivery; household handback still waits for observed EV OFF.

## Battery window stability

The native **Battery minimum window (minutes)** select uses the setting
`battery_min_window_minutes`, with choices **5, 15, 30 and 60**. New installations
default to **30 minutes**. **Explicitly preserve the previous saved choice during
migration, including 5 minutes; never replace it with the new-install default.**
The existing settings UI and save/restore mechanism own the selection.

The optional flat override accepts one of those integers, its exact string, or
an existing HA `input_select` / `select` entity. Referenced values come from cache
and fail closed when unavailable or malformed. Add external selectors to
`watch_list`; omit the override to use the persisted native select. A change during
calculation or dispatch rejects the previous candidate without an inverter reset.

This constrains planned battery control-mode runs, not actual instantaneous power.
EV decisions remain five-minute steps, independent of the calculation interval,
priority, cooldown and lease expiry. Runs need not align with clock half hours;
the final horizon-truncated run is allowed. The pure solver retains a five-minute
compatibility default; the native planner passes the resolved selection explicitly.

Observed successful dispatch remembers the mode's original start and carries only
its remaining commitment. Updating the same mode's SOC ceiling or EV request does
not restart it. SOC updates may still need a brief adapter source-disable phase;
uninterrupted electrical power is not promised. Manual changes, control drift,
household handback or restart discard continuity. Off/shadow do not start physical
commitments and ordinary household planning is not constrained by this setting.
Safety always wins: no obsolete command is held merely to finish a timer, and the
minimum is not silently shortened to meet departure. Longer windows can cost more
or prevent a validated full target; bounded failure is not proof of infeasibility.

### Replanning an active NOW charge

For explicit NOW on the shared Deye Solarman template, an EV wake can trigger a
new calculation within the same five-minute step. Recalculating a charge ceiling
from the new domestic SOC can cause an unnecessary rewrite of all six programmes.
While the relay is ON, the planner first tries the observed battery settings
with the current EV requirement. It can also try those settings with new EV
timing, for example to pause later for a forecast peak instead of stopping now.
Before keeping a planned pause, NOW tests whether a continuous run is safe
again. Both forecasts must pass before it removes the pause.

The old schedule is a proposal, **not permission**. It must match an unexpired
execution receipt, the same session, controls, configuration and overlapping
import tariffs. Only the same or immediately following step of the observed
run is eligible. A newly exposed forecast step starts in Demand with EV OFF;
current readiness policy still applies. The planner checks the full target,
battery window and both complete native forecasts again, including that step.
If the proposal fails, the normal search must find its own safe plan.

`immediate_revalidated_schedule` means no new solver search was needed.
`new_ev_schedule_with_revalidated_battery_controls` means the solver changed
the EV timing. Neither extends a lease. Dispatch must still observe the
requested controls and confirm consent before issuing a new permission.

For a standing session, the vehicle reading can age out between planning and
dispatch, even when neither the car nor the meter published anything new.
If the planning SOC changes by more than 0.002 kWh, an already active,
explicit NOW charge on shared support can try **one** replacement plan
before any writes. This requires the same session and evidence of a source
change, a meter advance or a changed vehicle value. The last observed
programme remains only a proposal. Both forecasts, current consent, the relay,
the session and the replacement SOC must pass again. A second mismatch
withdraws permission. This path cannot start the relay or retry an inverter
write.

Look for `EV dispatch SOC recheck` in the log or `dispatch_soc_trace` in
the plan. It reports milliseconds from plan generation to the first dispatch
check, whether an estimate was in use, what changed and whether the replacement
passed. `revalidated` does not mean the inverter accepted the command or that
the car drew power. Check the execution result and the physical meter separately.

## Optional grid-charge sharing model

### Optional cheap-period power readiness

An opt-in power service can retain energy for peaks during long cheap periods,
including weekends and holidays, without treating 35% as a new safety reserve.
It uses actual import tariffs rather than a weekday or holiday calendar.
For example, 10 kW of house/EV demand with a 6 kW import setting requires 4 kW of
battery support (less any available solar); one hour needs 4 kWh plus losses.

```yaml
battery_power_readiness:
  enabled: true
  auto_ev_now: false
  full_cheap_charge: false
  target_soc_percent: 35
  maximum_soc_percent: 60
  minimum_cheap_minutes: 360
  cheap_price_ceiling: 10.0
  daily_energy_margin_kwh: 0.0
```

The example ceiling is 10 minor currency units/kWh, or EUR 0.10/kWh for euro
tariffs. These are the defaults when enabled. Missing configuration disables
the feature. Targets are whole percentages below 100%; malformed settings fail
closed. The ceiling is exclusive: 8.10 and 9.99 qualify with a ceiling of 10,
but 10.00 and 11.20 do not. A continuous six-hour band below the ceiling qualifies even if a short
cheaper interval exists later. Known earlier cheap tariffs keep the remaining
hours eligible as a long band ends; missing prior tariffs are not invented.

The 35% target is ordinary bounded shared charge intent, **not** a change to the
physical minimum SOC. During an eligible period the grid/PV can refill it when
headroom permits, while the battery remains usable for deficits down to the
existing safety reserve. Conservative load/PV10 forecasts and the fixed EV
schedule can increase the peak-support target, allowing conversion losses and a
10% energy margin, up to `maximum_soc_percent`. Peak capping is reported and
does not waive import, reserve, inverter power or EV pause/restart failures.
Starting at the minimum does not mean the buffer is instantly available.

Set `full_cheap_charge: true` to request 100% in each qualifying cheap band
when both published and active prices verify the whole period. This overrides
the peak target cap, not the import limit or battery reserve. It does not force
an EV start or prevent the battery supporting demand above the grid limit.

`daily_energy_margin_kwh` optionally adds 0–10 kWh of useful AC-side energy
(default `0`, so existing behaviour is unchanged). For example, `2.0` requests
two useful kWh above the larger of the configured base target, peak-policy
target and forecast daily-energy requirement. The daily requirement is computed
independently from the end of the current cheap band to the next verified cheap
start: it accumulates conservative net household/EV load from zero, credits
lower-forecast solar subject to charge-rate limits, and accounts for conversion
losses. It does not subtract the shared grid-import allowance from daytime load
or carry support debt from the preceding cheap band into this daily calculation.
The existing load forecast is counted once (including PredHeat where already
present).

The next start must have continuous published base-tariff coverage for the full
configured minimum cheap duration; midnight, copied, forecast, adjusted and
gap-filled rates do not qualify. Compact and ordinary tariffs use the same
check: neither the base nor the active tariff may mark a minute as copied.
If the next band starts inside the forecast, published and active cheap prices
beyond its end can complete the minimum duration. This tariff check does not
extend the simulated schedule or authorise actions outside the forecast.
If publication ends after a continuous stretch of higher prices and the
remaining horizon has no published prices, `published_prefix` uses consumption
up to `daily_energy_end_minute` (exclusive). `next_cheap_start_minute` stays
unset. This does not authorise any exception requiring a verified next band.
For a cheap band already in progress, `published_horizon` uses the full
remaining forecast when every later minute has published and active prices
at or above the cheap threshold. It also leaves the next start unset.
The requested daily target may exceed
`maximum_soc_percent` (which caps peak readiness only), but cannot exceed
physical battery capacity. Native higher charge targets are preserved. Reports
separately show the uncapped requirement, peak-cap result, physically capped
target and remaining shortfall. Internal tariff gaps, an unfinished cheap
band at the publication boundary or incomplete forecast coverage leave
the daily addition unapplied; the report shows the deficit. A target that cannot be
reached does not by itself reject a paired-safe best-effort plan or block an
otherwise safe EV schedule; only complete native import, reserve, battery-power
and EV checks decide safety. The 10% physical reserve and EV protections are
unchanged.

This service requires the existing explicitly authorised shared Deye/Solarman
apply installation and grid-support observations. It does not enable control
when car planning is off. With household handback enabled it can prepare the
house battery while the EV is unavailable, without enabling the separate
household economic optimiser or waiting for the EV relay to report OFF.
No vehicle SOC or permission is needed to justify domestic-only energy storage.
Both complete native scenarios must pass, the existing minimum mode duration
and manual protections remain in force, and solar-only EV-on slots do not
acquire grid-charge mode.

If adding cheap charging would make a battery mode too short, the planner
keeps as many eligible minutes as possible, preferring earlier ones on ties.
It can only remove optional charging and restore the original mode at that
step. For example, a ten-minute Demand gap before a planned charge can be
extended to thirty minutes by ending optional charging twenty minutes earlier.
The adjustment never buys extra minutes outside the cheap band.

`power_readiness.window_adjustment` and the `EV readiness window` log entry
identify the first conflicting transition, its offset from the forecast start,
the minimum and remaining minutes, and how many optional minutes were omitted
(`deferred_minutes`). If no allowed combination works, the planner rejects the
proposal and reports `readiness_window_conflict` on a terminal planning error.

Candidate and native/generated reference receive the same power obligation
before economic replay. Domestic-only service costs are disclosed, not labelled
as savings against an unprepared battery. Changing the policy, tariff or forecast
withdraws stale authority. No new relay writer, BMS/current/ToU/peak-shaving
setting change, physical import clamp or hardware commissioning is implied.

Optionally set `auto_ev_now: true` to use **effective NOW** instead of a selected
COST or ASAP priority while the current cheap band lasts at least six hours
(or the configured minimum, if longer). A band only in the future does not
activate this preference. The selector itself is never written: when the band
ends the selected priority applies again, including any intervening user change.
SOLAR is never overridden. Reports retain the selected `ev_charging_priority`
and disclose `effective_ev_charging_priority` and `readiness_now_override`.

NOW still requires an independently safe immediate EV start. If the battery is
too low or the EV candidate is otherwise rejected, an eligible readiness service
can prepare domestic energy with the EV OFF instead of blocking its own recovery.
ASAP and COST rejections can use the same independent household service. A
qualifying cheap band may be current or upcoming within the forecast; targets
are staged only for that band, not as immediate off-band charging. This does not
enable the household economic optimiser, relax EV pause/restart or cooldown, or
grant EV permission. Without a qualifying band, the rejected EV plan remains
rejected and no domestic readiness plan is staged.

In COST, if no joint candidate passes the economic checks, the same domestic
service can run during a current or upcoming qualifying cheap band. This requires both
`car_charging_household_fallback` and `battery_power_readiness.enabled`, not
`auto_ev_now` or the separate household economic optimiser. The EV stays OFF
and the report keeps the joint rejection. The buffer (35% by default) is a
charging target, not a hard reserve or a promise to meet the EV deadline.

Domestic readiness first replays the normal targets. If that would be unsafe
before a later household peak, it raises the lowest eligible target in
five-point steps without reducing higher targets. Each cheap band has its own
ceiling: `maximum_soc_percent` for peak-only readiness or physical capacity for
a tariff-verified daily target. A full first night does not prevent trying a
higher target for the second night.

With the daily margin enabled, if both simulations are complete and the only
remaining failure is excessive import, one last trial can preserve higher
targets from a valid, unexpired native plan without exports. Each such target
must cover its whole cheap band. This trial adds no charging minutes and
inherits no permission to operate the EV. It replays the proposed controls
against the current forecasts, not the forecasts used to make the earlier plan.

These trials keep the EV OFF, charge only in the same eligible cheap bands and
use Demand outside them. They do not invoke the household economic optimiser
or add expensive charging. A reported service-target shortfall alone does
not block a safe best-effort candidate.

If even a full target cannot cover a **later household peak**, a narrowly
scoped exception applies only to the current five-minute domestic charge.
It requires the daily margin, a published cheap band already in progress,
no peak precharge option, and a domestic-only plan without EV authority. Both complete native
replays must stay within the import limit throughout charging. The only
permitted failure is a later import excess in Demand between the end of
this band and the next cheap start. In each scenario, each such interval
must already exceed the limit without grid charging, with neither its raw
peak nor its average increased. Missing evidence blocks the command.
`published_horizon` never qualifies for this exception: both scenarios
must pass over the entire forecast.

The failing checks remain visible alongside `future_import_warning`; this
is **not** a safe rating for the rest of the day. The comparison runs again
before dispatch, and the next cycle must qualify independently. It never
grants EV permission, changes the import limit or waives a reserve check.

Before the first future `full_cheap_charge` band, the same paired comparison
can authorise **Demand only for the current five minutes**. The current
interval and every interval from the first charge onwards must pass the
import check. An intervening excess must already exist on all-Demand,
without increasing either peak or average. The failed forecast remains
visible; each new command needs fresh validation.

If the service replay fails, the ordinary native schedule is evaluated
separately. Returning control requires a matching schedule and a fresh,
complete, passing replay in both scenarios. Missing evidence still blocks it.

`power_readiness_target_attempts` records the trials and shortfalls, including
`period_targets` in chronological order for cheap-band trials. These are
preparation limits, not a rigid reserve or an instruction to keep the battery
permanently at that percentage.

For a short household peak that the cheap bands cannot cover, optionally set
`peak_precharge_price_ceiling` inside `battery_power_readiness`. Omit it to
disable extra charging. **This option can buy energy outside cheap hours.**
For example, `21.0` permits a trial only if every minute in the extra window
costs **less than** 21 minor units/kWh on both the published base tariff and
the current tariff. A single minute at 21 or a copied price disqualifies it.

The planner uses the grid peaks remaining **after** battery support, not
gross household demand. It adds at most one window. Normally this starts
up to 30 minutes before the first excess and ends with the last affected
slot, shortening the lead to fit 60 minutes. If the peaks alone span
60 minutes or more, or the first peak is in an expensive band,
it instead tests progressively longer runs ending before the peak or
before that band, up to 60 minutes. It keeps the shortest passing run.
`first_peak_minute` records the projected peak offset from local midnight.
With less than 30 minutes left before the peak it
replays only the remaining time, using the current battery level. This is
only for a household plan with EV OFF, after
the normal attempts fail solely on grid import. The extra charge target is
capped by `maximum_soc_percent`; existing cheap targets are preserved. Both
the normal and lower-solar forecasts must pass again over the full horizon.
The attempt is recorded as `bounded_peak_precharge`. No higher import
limit, new EV permission or guaranteed savings are implied.

With the Deye/Solarman adapter, `inverter_grid_support` can name the existing local
peak-shaving enable and limit observations. Missing, disabled, excessive or invalid
cached settings block the candidate. A grid-charge request can leave available
grid/PV headroom for domestic charging while household and EV demand take priority;
the battery may supply a deficit within its energy, rate and reserve limits.
Insufficient support remains a real import violation, never a clipped graph.
Within this explicit sharing model, reaching the charge target ends domestic
charging, not bounded battery support for the remaining charge window. The
support model does not depend on the presence of an EV slot. Solver-derived
charge targets include a small whole-percent guard and are independently
replayed; they are not an unconditional request to charge the home battery fully.

No hold, Program Power, current-limit or work-mode writes are implied. Opt-in
nominal and PV10 Python replay models this sharing; ordinary native plans and
unmodified kernel semantics remain unchanged. Cached settings are neither physical
commissioning nor a guaranteed instantaneous grid clamp.

For the household economic fallback, the configured 6 kW import/support value is
model-only: it is a solver constraint, not an electrical clamp or a promise that
site import cannot exceed 6 kW. This change does not alter Predheat settings,
commands or heating policy; existing heating demand remains part of the normal
household forecast. Real-home use remains on HOLD until the installed inverter
model/firmware and physical enforcement of the import limit are independently
commissioned and verified. An opt-in or an HA state match is not that evidence.

## Sessions, household routing and partial targets

`car_charging_household_fallback` opts into availability-first routing in apply.
Away, disconnected, unpermitted, unauthorised and expired sessions are checked
before vehicle SOC or metered delivery. EV authority is revoked. Legacy native
handback waits for observed relay OFF. Shared Deye domestic readiness and
economic plans do not require vehicle telemetry or relay feedback. An OFF
permission is not proof of zero physical load. Ordinary absence
does not turn into a global error or override read-only/manual controls.

`car_charging_household_economic_fallback` is a distinct, default-false opt-in.
When the joint EV candidate is missing or rejected, it may stage a domestic-only
candidate for the complete configured horizon (up to 48 hours). Candidates must
pass both nominal and PV10 native replays and improve on the snapshotted, valid
ordinary native household charge plan without regressing either scenario beyond
the 0.002 cost-unit comparison tolerance. Per-scenario costs include cycle cost and
the same terminal-SOC value. If the ordinary plan cannot be reconstructed from
its valid native charge windows and limits, the fallback is not staged. The
direct all-Demand schedule remains a separately labeled, non-executable
counterfactual only; it is not the economic reference. The bounded 128/512
search is not a proof of global optimality. Planning and new-charge dispatch
require both configured grid-support controls from HA's
current-state endpoint; unchanged entity timestamps are not treated as fresh
evidence and no timestamp TTL is invented.

Activation authorization is `car_charging_control_authorised` set to `true`
**or** `car_charging_control_verified` set to `true`. These are separate
settings: execution authorization does not attest to commissioning and does not
modify the commissioning value.

If a domestic candidate or its execution checks fail, this route never falls
through to an unrelated native charge plan. Even with the relay ON or unknown
it can cancel a previous target using only the shared-template Demand intent
after live transport and
template validation; cancelling an existing target does not require grid support
to remain ON or its limit to remain valid. A failed cancellation reports
`hardware_stop_not_observed`, blocks execution and never falls through to native
charging. Grid-support ON and a valid limit remain mandatory for every new
economic charge candidate. HA state observations are still not physical hardware
confirmation.

An operator-confirmed session is an explicit baseline, **not fresh vehicle
telemetry**. Dedicated cumulative AC energy and power, with configured efficiency,
estimate delivery until coherent changed vehicle data arrives. Meter resets,
implausible delivery, contradictory SOC and an energised stalled meter fail closed.
Age, restart and deadline rollover cannot erase invalidation. Recovery requires
explicit reconciliation and, where required, a strictly newer confirmation, keeping
the original physical baseline, delivery evidence and failed record.

With `car_charging_control_authorised: true`, the narrowly scoped metered
shared-support path may be requested while `car_charging_control_verified` is
false. This distinguishes authorisation from physical verification, not a bypass
of lease verification, native-template validation, paired replay or safety guards.
It does not extend to hypothetical hold/discharge controls or other adapters.

`car_charging_partial_target` separately permits a lower validated planning target
for shared-support apply. The requested kWh/percentage remains unchanged. Paired
delivery evidence is bound to the exact staged commands and rechecked at dispatch,
including SOC changes. Shadow and authorised shared-support apply may try up to
eight partial searches. The result is the best validated alternative found, not
the maximum physically achievable delivery. No valid partial evidence means no
partial execution; deployment itself never renews consent.

### Optional standing daily policy

`car_charging_recurring_session` accepts `enabled: true`, an offset-aware
`policy_authorised_at`, and dedicated `energy_entity` and `power_entity` mappings.
Wh/kWh/MWh and W/kW/MW are normalised through the native unit converter, without
changing observation timestamps or resetting the physical energy baseline.
It is mutually exclusive with `car_charging_session` and
`car_charging_confirmed_session`. It requires apply, shared local grid support,
`car_charging_control_authorised: true` and `car_charging_household_fallback: true`.
It does not attest to commissioning or manufacture daily operator confirmations.

Set the optional `manual_metered: true` member only when vehicle SoC is not
available or trusted and a dedicated charger-side AC meter is configured. This
selects an AC-meter route. `switch.predbat_car_charging_manual_consent` saves
the original grant in Storage across restarts, never from HA switch history.
Switch it off to cancel. A newer, recent physical observation confirming
disconnection or vehicle SoC at the configured target clears it automatically.
Missing or old vehicle data cannot clear it. A stopped or completed AC session
does not restart just because the switch remains on: switch off and on for a new budget.

Manual COST excludes minutes above `car_charging_plan_max_price` (zero disables
the ceiling). With a ceiling, missing rates also block charging. A lease cannot
extend into a prohibited minute. NOW ignores that ceiling. The preference can
be enabled during the day to wait for cheaper rates overnight.

The route requires a cumulative AC-energy counter and normally requires a fresh
charger-power reading with compatible Wh/kWh and W/kW units. It establishes a
counter baseline while the relay is OFF and power is idle. If relay, counter and
zero-power readings are stale, a baseline is accepted only when a 20-minute
Recorder window proves their clipped values stayed unchanged and the independent
Predbat lease stayed OFF with renewed rows. A configured
`car_charging_breaker_witness` must also corroborate zero current, no fault and a
recent voltage change. Old timestamps or voltage activity alone never prove idle.
Before a new session, if only the voltage change is pending, Predbat reports
`recurring_voltage_pending` and retries without granting a lease or extending consent.
The configured AC target (1–22 kWh, default 22) is measured from that baseline.
This is energy at the socket, not usable pack capacity. Only the private solver
copy can expand to represent that budget; the configured battery size is unchanged.
Changing the budget requires a fresh grant with the relay off. Departure bounds
each short lease. The next departure retains the same counter baseline and budget.
A new grant invalidates old plans.
Predbat uses delivered AC energy times the configured `car_charging_loss` only
as a **planning estimate**; reports keep `soc_observed_at` empty and label the
value `manual_metered_ac_estimate`. The estimate is never presented as observed
vehicle SoC. Counter resets, contradictory or invalid readings, uncorroborated
stale power, invalid connection-quality data, fresh disconnects, permission loss
and missing consent block the session.

A stale but otherwise valid connection state can be overridden only while this
manual token remains active. A fresh disconnection or invalid/unavailable state
cannot. If the relay is ON without meter progress for
`car_charging_meter_stall_seconds` (default 600), Predbat stops that session and
sends one stop notification through configured `notify_devices`; meter evidence
is not an instantaneous electrical safety cutoff.

This mode still uses the normal coupled battery/EV solver, native nominal and
PV10 replays, dispatch lease, current connection/permission/relay checks and
household handback. It does not relax the 6000 W site limit or domestic battery
pause/restart thresholds. Keep the existing 6.77 kW car charge model and the
configured AC counter as the source of actual delivered energy. `cost` schedules
against the next configured departure time (for example 05:40); `now` requests a
validated immediate start without ranking by tariff. Neither bypasses the
electrical guards or directly switches the charger.

Minimal opt-in `apps.yaml` fragment (replace every example entity and refresh the
policy timestamp when you explicitly approve the standing configuration):

```yaml
car_charging_plan_mode: "apply"
car_charging_control_model: "deye_solarman"
car_charging_control_authorised: true
car_charging_executor_verified: true  # only after independently commissioning the lease consumer
car_charging_household_fallback: true
car_charging_priority: "cost"  # choose "now" for an immediate, price-independent request
car_charging_plan_time:
  - "05:40:00"
car_charging_recurring_session:
  enabled: true
  manual_metered: true
  policy_authorised_at: "2026-12-29T00:00:00+00:00"  # replace with the current offset-aware approval time
  energy_entity: sensor.tuya_ev_energy
  power_entity: sensor.tuya_ev_power
# Optional, required only to corroborate stale-but-idle breaker telemetry:
car_charging_breaker_witness:
  voltage_entity: sensor.ev_breaker_voltage
  current_entity: sensor.ev_breaker_current
  fault_entity: binary_sensor.ev_breaker_fault
```

The surrounding one-car profile must also provide the existing supported
`car_charging_relay`, `car_charging_plugged`, `car_charging_permission`,
`inverter_grid_support`, inverter and household/PV mappings. The AC meter must
measure the EV branch, not an unrelated household total. Keep control verification,
the independent executor lease verification and all inverter/site protections
truthful for the installation; this example is not a commissioning procedure.

The first car's native `car_charging_plan_time` and configured `timezone` define
the next local deadline, including 23/25-hour days. Target, priority and partial
authorisation stay independent. Presence is checked only when `car_charging_home`
is configured; unknown or away then blocks. Omitting the tracker avoids reliance
on GPS but does not establish the charger location from connection alone. Changing
policy identity requires explicit retained-record reconciliation, never erasing
baseline, delivered energy or latched faults.

For recurring **NOW** and **COST**, the ready time is a target, not proof the
car left. If the car remains plugged in below target, Predbat keeps the original
ready time and allows enough planning time for the remaining energy and relay
cooldown, up to the current forecast horizon. A delay that has already elapsed
at observation time does not consume another five-minute step. Setting the delay
to zero allows the next safe plan to start immediately, not a direct relay command.
The restart SOC, permission, connection, metering and power checks still apply.

Acknowledging relay ON, metered progress and a new forecast step can move the
estimated finish without changing the configured ready time or the plug session.
These estimates do not invalidate an otherwise valid lease. A renewal cannot
run past the original dispatch's session end or the current, earlier estimate.
A late charge does not count as having met the original deadline:
each new plan must still pass the normal checks, including the paired cost
comparison for COST. Unplugging or withdrawing permission still stops authority.
ASAP's configured grace period and dated sessions are unchanged.

New arrival/connection baselines need observed relay OFF and zero EV power.
Unknown/unavailable telemetry withdraws the lease but is not proof of physical
unplug. A complete cached chain of eligible transitions can retain the baseline
across telemetry interruption and late energy batches. An ineligible state or
missing chain requires a new session. Storage retains physical evidence across
midnight, restart and deadline rollover; unreadable records fail closed, not as
first use. Metered SOC stays labelled as estimated. Old SOC cannot establish a
new completed session, and later energy is never assigned retroactively to an
earlier deadline. Missing durable storage blocks EV authority, not safe household
handback after OFF.

Connection and SOC publications need not arrive together. Configure both native
`car_charging_soc_observed_at` and `car_charging_plugged_observed_at` mappings with
the actual offset-aware field times, not HA publication times. A positive retained
SOC that predates a new connection waits up to `car_charging_soc_recent_seconds`
for the arrival fields to settle before creating a baseline. Unknown configured
clocks withdraw authority rather than inventing a fresh observation.
After that interval, a retained preconnection value may form an **estimated**
baseline only if the relay remained OFF since both physical connection and its
HA transition. Change-only integrations need not publish an identical SOC again
to avoid a deadlock; this never relabels the retained reading as fresh.

Households may explicitly set
`car_charging_use_preconnection_soc_estimate: true` to skip that settling wait
for a recurring-session baseline. Both
`car_charging_soc_observed_at` and `car_charging_plugged_observed_at` must report
the actual field times; the SoC time is retained in the estimate and is never
replaced with the HA republish time. Numeric 0% remains valid, while unknown,
unavailable, invalid, future or out-of-range values fail closed. Relay, power,
meter, fault/recovery, target and execution-authorisation checks remain
independent. No manual SOC confirmation or extra Storage record is introduced.
Even if the relay's OFF timestamp has not changed, Recorder must show OFF
at plug-in and no later activation, and the independent AC counter must stay
exactly flat from plug-in to its latest cached publication. That publication
normally must be after plug-in and no older than `car_charging_meter_stall_seconds`.
For a change-only breaker there are two alternatives during the first 24 hours:
all three cached readings (relay off, zero power and the AC total) must predate
plug-in. Recorder must independently return only the matching initial state
for each, and Predbat's slot must have remained off with recorded renewals
after plug-in and no gap longer than `car_charging_meter_stall_seconds`.
The live slot must still be off, with the same transition time as the
renewals and the same last update as Recorder. A lagging history must wait.
Alternatively, Recorder can prove a single restart: the relay and unchanged
AC total were restored together, power went from zero to unknown at that
instant and recovered to zero within three minutes, and renewed OFF slots
span the restart with a single matching transition and no gap over the
stall interval or ten minutes, whichever is shorter. Any conflicting
transition or missing endpoint blocks this route. A telemetry gap in an
incomplete connection cache never proves a disconnect: replacing an inactive
baseline also needs an independent recorded unplug and unchanged meter.
This alone cannot recover a stopped meter. The lease history corroborates absence
of a command, not device availability or delivered energy. The original SOC
clock and meter publication stay unchanged; normal execution and stall checks
still apply.
If the counter reports `last_reset`, it must identify the same cycle in every
recorded reading and in the current cache. A changed or inconsistent cycle,
missing interval evidence or an increase leaves arrival SOC pending even if
the first and last totals match.
This establishes no **metered delivery**, not uninterrupted physical relay
continuity. A stale 100% reading is never an observed completion.

Every recurring session retains the AC counter's `last_reset` (or its absence)
with the session identity. A later change blocks the session before any new
kWh are credited, even if the total appears stable or increases plausibly.
Restarting Predbat or rolling over a deadline does not clear this fault.
For a counter without `last_reset`, Predbat saves the timestamps of the
accepted meter reading. While the relay is ON in an established session,
Predbat compares new live readings with that saved sample and checks any
intervening values in the Home Assistant cache. It does not wait for Recorder
to store the latest reading. A decrease observed live still blocks the session,
even if the total has since recovered. A reset and recovery absent from the
live samples can go undetected. Invalid timestamps, implausible energy gains
and a stalled meter still prevent charging.

A vehicle SOC update may already include energy still missing from the AC
counter. Predbat displays that reading but waits until the meter catches up
before pairing it with a new energy baseline. This avoids counting the next
batch twice.

For a recurring `now` session, **waiting for the car is not a stalled meter**.
A power reading since switch-on at or below `car_charging_idle_power_kw`
(default 10 W) allows the car to wait without advancing the energy counter.
An unchanged standby reading does not have to be republished. A reading from
before switch-on cannot establish standby: at timeout, Predbat withdraws
permission with `recurring_power_unconfirmed` rather than saving a meter fault.

When demand appears, the meter watch counts from the last confirmed wait.
Power changes alone cannot restart it. A late batch is checked against the
charging interval, not the preceding wait. Predbat never adds energy for
waiting or changes a meter timestamp. Normal permission, connection, target,
grid and battery checks still run. This does not change `cost`, `asap` or
`solar`, or relax the checks for an acknowledged connection error.

For a recurring `now` or `cost` session targeting **100%**, a rounded or
estimated full battery is not a stop command while the car still draws power.
With the relay already ON and a draw above the idle threshold measured since
switch-on and updated within 120 seconds, the planner allows for at least two
five-minute steps of demand near the target. It replays that demand against
both forecasts without changing the displayed SOC, meter ledger or lease
expiry. `vehicle_finishing` identifies this allowance. It cannot start a full
car, override a lower target or bypass permission, stall, battery or grid
limits. Once the draw stops the allowance disappears.

With the relay OFF, when reconciling a delayed batch or a stopped meter, or
when relying on an acknowledged connection error, Predbat still checks the
recorded interval for a new reading. Missing evidence blocks the estimate
without advancing the saved sample.
For a session saved by an older version, Predbat checks Recorder from the
original numeric baseline through the current reading instead of assuming they
share a cycle. Missing evidence leaves the old baseline intact and blocks
the estimate. A new, independently established session uses its own baseline.

A recent lower SOC can correct an initial sample that predates connection only
with a recent, non-future physical measurement, idle power,
exactly unchanged cumulative energy and relay OFF since before connection, not
merely since baseline creation. A lower preconnection value stays estimated, not
proof of measured completion. Missing or stale field times report
`recurring_arrival_soc_pending` without latching a fault or rewriting the baseline.
This retains the session identity, start time and physical meter baseline. It
cannot correct SOC upwards, hide an energy increment or relay cycle, or clear a
retained fault. A genuine contradiction remains blocked across restart and
reconnection until evidence-backed reconciliation; changing departure is not a reset.
Once the relay has been activated, a delayed inconsistent arrival reading remains
ambiguous delivery evidence and requires explicit reconciliation; it is not silently reset.

A latched meter-stop fault requires a persisted stall time and a Recorder-proven
physical unplug and reconnect after that latch. Normally it also needs fresh
idle relay, meter and power observations and a fresh positive vehicle SOC
measured at or after reconnect. In `now`, when both vehicle clocks are mapped,
Predbat compares the SOC measurement with the physical connection time, not
the later receipt of the plug notification. A measurement before the recorded
unplug cannot qualify. Republishing a cached SOC is not physical SOC evidence.
Recovery keeps the latch and original session evidence until all checks pass.
Add the exact vehicle-specific optional `unplugged_state` when
rolling out this recovery path. The only persisted-policy migration allowed is
adding that field to an already latched meter-stop record; unrelated policy edits
still require explicit reconciliation. Legacy meter-stop records without their
original `meter_stopped_at` remain blocked: do not infer or backfill a stall time.

For a breaker which publishes only on change, an optional mapping can prove
the device is still reporting while **all three** idle readings predate the
reconnect. Use sensors from the **same breaker**, not the house supply:

```yaml
car_charging_breaker_witness:
  voltage_entity: sensor.ev_breaker_voltage
  current_entity: sensor.ev_breaker_current
  fault_entity: binary_sensor.ev_breaker_fault
```

In addition to the reconnect and fresh vehicle SOC above, this requires
the continuous OFF lease and unchanged relay, zero power and counter history
described above. Recorder must agree with the live readings: a real change
of voltage in volts after reconnect within the last 60 seconds, zero current
in amperes and no fault. Contradictory live witness data blocks recovery even
when the normal three readings are fresh. Partial updates, missing history
or an unchanged voltage do not qualify for the silent path. No timestamps
are refreshed artificially and no switch is operated to obtain evidence.

`now` can also distinguish an **old standby-only timeout** from a real meter
failure. Recorder must show a single OFF → ON → OFF cycle around the timeout,
standby measured while ON, no draw above the idle threshold, zero power again
after switch-off and an unchanged counter and reset cycle. The later unplug
and reconnect, all three silent readings and continuous OFF lease are still
required. Any configured breaker witness must also pass.

Within 24 hours of that reconnect, Recorder can corroborate an original
positive SOC sample and both vehicle clocks published within their normal
freshness intervals. A brief unavailable state (up to five seconds) followed
by the same values cannot supply the original readings. Predbat keeps the
original sample time, treats the baseline as an estimate, archives the old
session and credits no energy. Missing or contradictory evidence, a pending
batch or actual unmetered demand cannot use this exception.

### Anticipated arrival is model-only demand

While a recurring-policy car is observed away with relay OFF, native household
prediction may include conditional future EV demand through the existing
**model-only car-slot seam**, never executable charger slots. It does not read
away SOC/energy or advance delivery counters. Without a tracker this forecast is
disabled. Real arrival, connection, consent and executor checks still govern charging.

Native cached Recorder history uses fourteen days of paired departures/returns,
excluding unknown gaps and repeated same-state reports. Similar trip timing and
weekday/weekend samples need at least three examples; sparse long trips can use
completed-day return times still ahead of the current time and before deadline,
also requiring three examples. The 75th percentile gives expected arrival, with
10th/90th percentiles describing uncertainty. History is cached for up to an hour;
a genuine new departure invalidates it without extra hardware polling.

Unknown away SOC is modelled conservatively as empty, explicitly **not measured
zero SOC**. Demand starts after expected arrival and ends by the ready deadline,
with shortfall shown. Show Debug retains confidence, samples and timestamps.
Household forecast totals include the scenario without imposing a new hard reserve.
Missing history, faults, changed intent, stale assumptions or actual return
withdraw it without granting EV authority.

## Native replay and plan display

The car charging slot exposes `plan_message_es` for the vehicle and
`household_message_es` for a separate household conflict. `plan_reason` and
the underlying report remain available for diagnosis. `ev_estimated_finish`
is the end of the last forecast EV window for an applied, target-reaching
plan, not a measured completion time. It is absent or null during the
vehicle-controlled finish, for a partial target or without an accepted plan.

In **Overview**, the electricity pylon marks the grid end of both import
and export paths. While the EV is charging, **Whole site supply** shows
the simultaneous grid import, solar production and battery discharge.
These readings include the rest of the house; they do not measure how
much of each source reached the car. A home plan conflict and an EV
waiting reason can appear together. The estimated finish uses the accepted
plan, not a timer that stops the vehicle.

Every accepted candidate passes fresh complete nominal and PV10 native replay,
including reserves, time-local manual domestic floors, import/rate constraints,
EV thresholds, cooldown and departure. The simplified AC-equivalent search can
miss native conversion details, curves and caps; native rejection is meaningful,
but not proof that another feasible plan cannot exist. A conservative retry uses
higher load, lower PV and PV10 delivery assumptions. Search attempts and forecast
basis remain visible; supported bounded retries do not prove global optimality.
When ordinary native handoff also fails its paired import check, each failing
baseline scenario can include `site_import_exceedance`: the configured watt
limit, first and peak absolute forecast minutes, their peak watts and total
five-minute minutes over the limit. This is replay evidence, not a meter reading
or a physical clamp; a failed PV10 baseline remains a household conflict.

The existing **Plan** table uses the candidate's own native replay, preserving
native columns, colours, precision and totals. Shadow is clearly marked
**simulation only — not executed**, with no executable native-plan replacement.
There is no second table. Five-minute peaks and partial first/last intervals must
not be averaged away. Detailed report metadata belongs in Show Debug, not extra
columns. Stale, failed or rejected reports never reuse an earlier trajectory;
simulation rows cannot edit native overrides. Turning planning off restores the
ordinary native view.

**Active plan** requires a valid observed current-command receipt and complete
paired traces. Expired or blocked execution clears candidate rows. Future rows
remain forecasts; read-back and permission do not establish delivered energy.
Independent native-plan diagnostics and ordinary best-plan graphs remain a
separate baseline, not measurements of the applied trajectory.

In shadow, charge ceilings derive from the highest nominal/PV10 native SOC within
each continuous charge run, plus one percentage point, rounded up and capped at
100%. Both scenarios replay again with those ceilings. Apply retains its model's
full-capacity contract unless explicit shared support allows the same revalidated
integer ceilings above reserve. A marked charge cell can contain several
five-minute modes; its SOC arrow describes the full displayed interval.

Cost reports separate grid cost, cycle-cost/terminal-energy objective and native
horizon energy cost. Native energy cost excludes wear, terminal credit and standing
charges, and reserves full EV power for every ON step, even a partly filled final
step. Solver sub-intervals conserve energy without inventing charger modulation.
Subtracting these different quantities does not establish measured savings.

Typical report states distinguish validated `candidate`, `partial_candidate`,
conditional stale-SOC previews, `applied`, `household_fallback`,
`household_waiting`, `native_rejected`, `no_plan_found`, `unsupported`,
`invalid_input`, `error`, `disabled` and `departure_passed`. A partial result retains
requested target, achievable forecast and shortfall. Rejected proposals are
diagnostic only; unavailable execution clears authority and obsolete output.

## Execution contract

The current supported execution topology is one metered car and one inverter.
Unsupported topology, iBoost, competing dispatch/controller consumers and unsupported
manual modes are rejected, not silently dropped. Read-only and calibration remain
guards. Apply suppresses the legacy plan-executed broadcast, including blocked
cycles; off/shadow preserve ordinary broadcasts.

Execution stages a candidate at native planning, revalidates inside `execute_plan`
and uses `Inverter.adjust_charge_immediate` with the actual adapter's observed
phase barriers. It does not merge incompatible adjacent legacy windows or allow
the legacy executor to run over the accepted command. Fetch-time
`publish_car_plan` cannot leak an unchecked independent EV schedule. Limits,
configuration, manual constraints, consent, freshness, controls and command age
are rechecked before publication and renewal. When EV OFF is required, withdraw
permission first and wait for observed OFF before changing battery support.

The direct-observation execution path requires both physical connection and SOC
timestamps to be no more than 180 seconds old and not future-dated. Expected
arrival, a cached value, an unrelated vehicle message or a manual model SOC is not
a substitute. Operator-confirmed metered sessions use their separately described
baseline and delivery evidence, not a claim that old vehicle fields became fresh.

### Adapter capabilities

The Deye/Solarman six-row source/SOC protocol is an **adapter capability**, not an
installation profile or evidence of physical behaviour. Its actual custom
`Inverter` profile, both verified service sequences and all twelve cached control
entities must validate. All six sources and six targets must match before granting
an EV lease. Model capacity, reserve and raw ceilings must match the real native
inputs; fixed-rate scaling must be 1.0. No speculative repair or silent capability
rewrite is permitted.

This path supports battery-first Demand and full-rate Charge, with optional
explicitly configured grid sharing. It does not support hold/freeze, limited
discharge, forced export, physical ToU-time changes or global-current writes.
Unavailable rows, partial services, changed mappings and observed drift revoke
authority without falling through to another writer. Standing current ceilings,
reserve, shutdown and work-mode settings are not raised or rewritten.

`deye_tou` is a separate counterfactual shadow model for battery-first demand,
hold and limited discharge hypotheses. It is not proof that those controls exist
on hardware and cannot be applied through the six-row adapter. Missing a separately
commissioned native adapter blocks execution; generic capability overrides and
cloud integrations do not acquire local hardware capabilities from a successful
simulation. Command translation on copied HA states proves software translation
under stated assumptions only.

Blocked apply makes no speculative inverter recovery writes. Existing accepted
controls may persist: **receipt expiry is not inverter rollback**. Safe persistence
and recovery require physical commissioning. Even observed matching HA controls
are not hardware confirmation; readiness must not be inferred from tests or a
boolean attestation.

### Sole external EV executor and expiring lease

The existing car-slot publication uses `source: predbat` and version-1 lease
metadata. The sole external EV executor must require offset-aware
`valid_from <= now < valid_until`, positive duration no greater than 300 seconds,
and all existing import, reserve, SOC, cooldown, connection, permission and manual
ownership guards. Missing/invalid metadata fails closed for apply. A cached ON,
future slot or generic fresh Predbat status is not sufficient authority.

The external executor must independently re-evaluate expiry even if Predbat stops.
This feature does not install or replace that automation. Keep
`car_charging_executor_verified: false` until expiry response and maximum timer
delay are tested. Expiry metadata cannot promise instantaneous physical OFF;
independent watchdogs and electrical protection remain essential.

The metered shared-support path may use the existing 15-second timer to revalidate
an unchanged observed command from cache without inverter services or extra polling.
Leases cannot renew beyond ten minutes from immutable plan generation. Normally
they cannot cross command boundaries or departure; the validated continuous-ON
shared path permits at most 30 seconds of non-rolling handoff overlap across a
domestic boundary only when its already validated next step also keeps EV ON.
It cannot start a future run, cross departure, waive checks or survive stalled
calculation. Solar uses the stricter freshness-bound 60-second maximum.

Partial writes withdraw permission. Restart requires new calculation and replay,
not revival of old authority. Leaving read-only can use the narrow confirmed
shared-support reinitialisation route only with EV observed OFF and the exact
paired-safe canonical sequence; failed writes retain the request and other reset
reasons remain blocked.

After a dated departure, shadow reports closure. Apply may calculate a **new**
house-only plan over the full horizon, retaining measured EV SOC and forbidding
all EV ON commands. It needs fresh complete paired replay and all applicable
gates; an old candidate cannot silently change identity at expiry. This does not
renew the session or establish that the departure target was delivered.

## Offline migration

Use `tools/migrate_car_planning.py` only with explicit input/output, profile,
previous settings key and **previous saved battery-window choice**. The following
paths and names are generic placeholders; replace them with your offline copies:

```bash
python tools/migrate_car_planning.py \
  --input <original-apps.yaml> --output <converted-apps.yaml> \
  --profile <profile-name> --settings-key <previous-settings-key> \
  --battery-window-minutes <saved-choice> --offline
```

`--offline` attests that the application is stopped; the utility does not stop it
or independently verify service state. Work on offline copies, not a running
application's evidence store.

When retained Storage evidence also needs copying, supply the optional pair
`--config-root <offline-config-root> --source-module <previous-storage-module>`.
This pair is required for retained confirmed or recurring sessions; missing expected
records block conversion rather than starting with empty evidence.
Do not omit one member of the pair or guess a settings key, source module or saved
choice. Accepted saved window choices are 5, 15, 30 and 60 minutes; preserve the
actual prior value, including 5, rather than selecting the new-install default.

Keep originals and `!secret` references intact; migration must not resolve secret
values or overwrite the original configuration/evidence. Review the converted
flat settings and retained records offline before any separately authorised use.
Copying records must preserve physical meter baseline, delivered energy, real
timestamps and latched invalidation. An unreadable or contradictory record is not
a new empty session. Configuration conversion, record copying and passing software
tests do **not** commission hardware, renew consent, reset faults, authorise apply
or prove that physical charging occurred. The tool writes a companion
`<converted-apps.yaml>.migration.json` receipt for offline review; this receipt is
configuration/evidence-copy verification, not physical execution verification.

## Validation boundary

Focused acceptance groups use the `car_planning_` prefix. From `coverage/`, save
the full log before inspecting results, for example:

```bash
PREDBAT_EV_TEMPLATE_REQUIRED=1 python ../apps/predbat/unit_test.py -k car_planning_ > car-planning-tests.log 2>&1
```

The required-template flag makes missing adapter dependencies fail rather than
counting skipped real-template scenarios as acceptance. Keep solver conservation,
native replay, publication isolation, execution guards and physical commissioning
as separate evidence. Synthetic fixtures use synthetic quantities; for example,
5 kW PV plus 1 kW household demand and a 7 kW fixed-rate EV needs about 3 kW
additional supply, not invented EV modulation. Existing Python/kernel parity and
ordinary disabled-path behaviour still matter. Sustained physical delivery,
independent expiry response and departure success need separate measured evidence.

### Conditional EV demand while waiting for arrival evidence

With the pre-connection estimate enabled, a valid traction-battery reading can
still describe **demand**, even when there is not enough charger history to
open a metered session. The live Plan explanation and the car slot sensor's
`plan.conditional_ev_demand` show the original measurement time, required
battery and AC energy, minimum charging time and next local departure.
If there is time in the forecast, ASAP uses the earliest interval; cost mode
uses the cheapest contiguous interval with complete tariff data (earliest on
a tie). An interval cut short by departure or horizon contains only the AC
energy that fits. Missing prices leave the demand visible without an interval.

This is a request at the configured charge rate, **not** a jointly validated
EV/house schedule or a statement that the target is attainable. It does not
reserve grid capacity, change the domestic reserve, add native EV slots, grant
a lease, or credit any delivery. An observed relay activation, invalid SoC,
unusable vehicle clocks, or withdrawn permission cannot create this forecast.
