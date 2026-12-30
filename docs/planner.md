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
in hours of awake demand. The ordinary calculation restarts after gaps.
The `dark_gap` stress case assumes no production during gaps. The endpoints
assume either unchanged demand or zero demand while the rails are off.
Actual standby demand, startup cost and usable battery energy require
independent measurements.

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
