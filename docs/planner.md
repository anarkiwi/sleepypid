# Daylight availability

Run the planner on a workstation. It reads local observations, fits a model
and proposes a monitor-only daemon configuration. The Pi needs no Fronius
credentials or connection to the historical store.

## Prepare inputs

Provide a CSV in increasing time order. The required columns are
`timestamp` (ISO 8601 with UTC offset), `pack_v` (awake battery voltage)
and `fronius_w` (AC production in watts). Optionally include `plane_w_m2`
for irradiance transposed to the panel plane. Use a regular sample interval.
Leave readings blank for stale pushes, inverter errors or missing observations.
Use zero for known darkness. Missing rows become gaps. Exclude battery
readings during load changes, outages and sleep. Keep earlier solar history
for replay even when the battery or array has since changed.

Use a private JSON file accepted by `--argjson`. Include numeric `latitude`
and `longitude`, a positive `panel_tilt` if using tilted irradiance, and
any overrides to the polling window or sleep limits. Leave `sleepscript`
empty. Set the following shell variables to the input directory, sample
interval in seconds, a repeatable recovery voltage and the earliest timestamp
with the current hardware and demand.

```sh
docker build --target planner -t sleepypid-planner .
docker run --rm --network none -v "$INPUT_DIR:/data:ro" sleepypid-planner \
  /data/observations.csv /data/site.json --step "$STEP" --marker "$VOLTS" \
  --calibrate-from "$START" > report.json
```

To export a time series, mount a separate writable directory and pass
`--curve /output/replay.csv`. The output contains Unix timestamps,
generation relative to awake demand and the planned off fraction of each bin.

## Interpret the fit

The planner pairs the last reading at or above the marker each local solar
day with the first such reading on a later day. It excludes incomplete
voltage intervals. The assumption is comparable stored energy at both
crossings under constant awake demand. Voltage alone cannot confirm that
assumption or identify system wattage.

For each source, divide total elapsed time by integrated production across
complete recoveries. The resulting scales express generation relative to
the awake load. A constrained least squares fit chooses the Fronius weight
between zero and one to minimize squared recovery energy errors. Either
source can fill gaps in the other. Both missing leaves an unknown value.
Provide at least four intervals and enough complete Fronius data to fit
two in the first half. The model tests on the later half, then refits on
all eligible intervals. Compare matched errors over the same intervals.
A change in the reference array or seasonal differences in shading can
invalidate a transfer between sites.

Storage is the maximum drop from a running peak of cumulative net energy,
in hours of awake demand. The planner masks bins where neither solar
source is available. These bins contribute no demand, generation or uptime.
The energy deficit carries across gaps without a recharge assumption.
The exported curve marks both fields missing. Compare covered and uncovered
hours before using the results. A gap can hide a depletion or a recovery.

## Solve for a minimum reserve

Add a `reserve` object to the planner JSON to maximize historical awake time
under a minimum remaining fraction of **usable** battery energy. For example,
a 6,144 Wh bank at 80% usable capacity supplies 4,915.2 Wh. A 50% floor
allows 2,457.6 Wh of drawdown.

```json
{
  "reserve": {
    "usable_wh": 4915.2,
    "minimum_fraction": 0.5,
    "awake_watts": 25,
    "standby_watts": 2.5
  }
}
```

The fraction defaults to 0.5. Use battery-side watts for both loads. Supply
`panel_watts` and `panel_yield` at the top level with tilted irradiance to
estimate awake watts from matched recoveries. The planner divides rated watts
times net yield by the fitted plane ratio. An explicit `awake_watts` takes
precedence. Exclude sleep and load changes during calibration. Curtailment
and unequal stored energy at the voltage marker can bias this estimate.
Standby demand remains an independent input.

Use a sample interval no longer than the decision window. The replay starts
full. At the first sleep opportunity after sunset the policy scales its
evening allowance by the fraction of drawdown budget still available,
rounding down to whole decision windows. At the floor it grants no extra
time. The allowance expires at dawn. Regular wake lead and snooze limits
apply after the allowance runs out.

The solver compares all caps in decision-window increments up to one day.
Wake and observation overhead can change discontinuously with the cap.
The winning cap maximizes covered awake hours among feasible policies.
A full-day cap can keep the site awake all night when charged. If no cap
works, `feasible` is false and the cap is null. The curve then shows the
smallest reserve violation. Review masked hours and test alternative loads.
The result is an offline estimate. The daemon overlay retains its normal
daylight policy and does not apply the adaptive cap.

## Configure the daemon

Merge the report's `settings` object into the private daemon arguments.
Review the fitted ratio before replacing an existing calibration. Leave
`sleepscript` empty to observe `planned_sleep_minutes` without powering off.
This mode requires a daemon supporting `--daylight-priority`. Older releases
ignore unknown JSON settings. Confirm the planned duration appears before
enabling any shutdown script.

The policy gives daytime service first priority. At each decision window it
requests the longest permitted overnight sleep ending at least
`wake_lead_mins` before estimated sunrise. A shorter remainder than
`minsleepmins` stays awake. This minimizes overnight running time under
the configured sleep cap and observation window. The wake lead defaults
to 15 minutes. The schedule uses longitude, latitude, the existing daylight
formula and the [NOAA equation of time](https://gml.noaa.gov/grad/solcalc/solareqns.PDF).
Local terrain and boot time can change actual availability.

This mode replaces randomized duty decisions. The seasonal, charge and
forecast factors remain visible for comparison. At or below
`shutdownvoltage`, a minimum sleep can interrupt daytime service. The
firmware retains its independent cutoff and restart gate. The replay
models the regular schedule with a full shutdown timeout and a new
observation window after each wake. It excludes boot latency, emergency
shutdowns, missing sensor windows and failed wakes. Validate RTC ownership
and recovery locally before enabling scheduled shutdown.

## Live predictive scheduling

Enable `predictive` alongside `daylight_priority` and `solar_monitor`.
Use 15-minute sample windows and a 15-minute minimum sleep. Configure
at least four forecast days. Five cover a rolling 72 hours across UTC
midnight with a six-hour refresh and a twelve-hour expiry.

Set these independent planning assumptions in the argument JSON.

| Setting | Meaning |
| --- | --- |
| plan_capacity_hours | Effective full battery energy divided by awake demand |
| plan_reserve | Protected fraction of that capacity |
| plan_standby_fraction | Fraction of demand still powered during sleep |
| plan_yield_factor | Fraction of forecast generation credited to the pack |

The scheduler integrates hourly irradiance over quarter hours, applies
the fitted solar-to-load ratio and discounts forecast production.
Working backwards from the reserve, it calculates the charge required
for continuous operation and for daylight service with bounded night
sleeps. A night window needs the continuous budget. A daytime window
needs the daylight budget. A window with enough generation to run the
site can stay awake while the battery recovers. The forward projection
clips energy at capacity and includes an observation window after each
sleep. Daytime conservation sleeps last at most one hour. Each decision
uses the current voltage-based charge estimate. The reserve is a target
and cannot prevent discharge from loads that remain powered.

A missing, expired, gapped or invalid forecast restores the local
daylight schedule. The low-voltage rule takes precedence. Hardware
cutoff and restart protection are independent.

`plan_reason` reports fallback (0), daylight (1), night awake (2),
night sleep (3), daytime conservation (4) or low voltage (5).
When `plan_valid` is 1, `plan_soc_0h` through `plan_soc_72h` give
six-hour charge estimates in percent. Compare `plan_min_pct` with
`plan_reserve_pct`. `plan_awake_hours` includes `plan_extra_hours`
during normal night sleep opportunities, including wake checks.
`plan_solar_24h`, `plan_solar_48h` and `plan_solar_72h` are successive
daily peak sun hours before applying `plan_yield_factor`.
