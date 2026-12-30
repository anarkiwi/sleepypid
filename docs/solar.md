# Solar monitoring

Use a private JSON object with `--argjson /path/to/settings.json`. Keys use
underscores and override command-line values. Keep this file readable only
by the service account. Set `solar_monitor` to true and supply numeric
`latitude` and `longitude` in degrees, positive north and east.

Solar monitoring uses [Open-Meteo](https://open-meteo.com/en/docs) and sends
coordinates rounded to two decimal places. The forecast cache identifies
the request by a digest. Exact coordinates stay out of metrics and logs.
Set `forecast_url` to use a compatible endpoint.

## Inputs

Choose a calibration method. Omit unknown hardware values.

* For a horizontal irradiance reference, supply `solar_load_ratio`. Estimate
  it over continuous operation by dividing total elapsed hours between
  comparable evening and recovery voltage crossings by total peak-sun-hours
  over those same intervals. Integrate station irradiance in W/m² over
  hours and divide by 1000 for peak-sun-hours. Exclude missing data, load
  changes and shutdowns. Equal voltage can represent different stored
  energy, especially under charge. Validate on independent days.
* For a tilted array, set `panel_tilt` and `panel_azimuth` and fit
  `tilted_load_ratio` using irradiation in that plane over the same recovery
  intervals. Refit after changing geometry. The horizontal reference can
  remain configured for comparisons. Only the matching ratio is used.
* With known hardware, supply `panel_watts`, `panel_yield` (net delivered
  fraction including losses) and `load_watts` (all equipment at the battery).
  Their effective ratio is watts times yield divided by load. This takes
  precedence over the fitted ratio. Optional `panel_tilt` is degrees from
  horizontal, 0 to 90. A nonzero tilt requires `panel_azimuth` clockwise
  from north in [0, 360). The provider then supplies tilted irradiation.
  A horizontal fit cannot be reused on a tilted plane.
* Supply `battery_ah`, `battery_volts` (nominal) and `battery_usable`
  (usable fraction) with a known load to compare storage with demand.

## Forecast metrics

Names omit the configurable Prometheus prefix. Each UTC forecast timestamp
ends the preceding hour. The daemon prorates the first and last hours of
the rolling 24-hour window. It assumes constant load and estimates potential
output before curtailment. A panel current sensor would be needed to measure
actual production.

| Gauge | Meaning |
| --- | --- |
| `solar_forecast_valid` | 1 when the full window has usable data. Missing hours invalidate the estimate. |
| `solar_output_load_ratio` | Current forecast hour's mean irradiance divided by 1000 times the effective ratio. One covers the assumed load. |
| `solar_peak_sun_hours`, `solar_break_even_sun_hours` | Forecast resource and daily resource required to cover continuous demand. |
| `solar_balance_load_hours` | Potential generation minus demand in hours of site load. |
| `solar_storage_load_hours` | Largest drop from a running peak of cumulative energy balance, including a peak at the start. |
| `solar_nameplate_output_watts`, `solar_nameplate_energy_wh` | Current hour and rolling day at nameplate rating scaled by irradiance, before losses. Requires only `panel_watts` in addition to a calibrated ratio. |
| `battery_nominal_wh` | Nominal bank voltage times ampere-hours, before usable capacity limits. |
| `solar_effective_peak_watts`, `solar_output_watts` | Effective peak and current forecast output with known load. |
| `solar_energy_wh`, `solar_balance_wh` | Forecast generation and net balance with known load. |
| `battery_usable_wh`, `solar_storage_margin_wh` | Usable capacity and its excess over the largest forecast drawdown. These assume a full starting pack. |

A positive storage margin does not guarantee adequate current charge.
Pi branch current alone cannot establish total demand, panel rating or
pack capacity. Neither the budget nor history changes shutdown thresholds.

The forecast is shared with optional duty scaling. `forecast_days` selects
the daily averaging horizon. `forecast_refresh_hours` schedules retrieval
and `forecast_max_age_hours` bounds fallback on failure. Expiration restores
neutral forecast scaling. `forecast_cache` stores the forecast across wakes.
Daily scaling alone also supports `forecast_provider` set to `metservice`
with a `forecast_key`. Verify that parser against the service before use.

## Power cycles

Set `power_history` to true for firmware 1.2.0 or later. On startup the
daemon logs [RAM records](rtc.md#ram-history) and exports `history_ok`,
`history_seq`, `last_power_on_unixtime`, `last_power_off_unixtime`,
`last_on_seconds`, `last_off_seconds` and `last_cycle_duty` when available.
The duty is the fraction of the last completed on/off interval spent on.
The policy gauge `duty` is a target in percent. A controller boot does
not count as a completed cycle. An unavailable RTC yields zero timestamps.

`off_voltage_ok` indicates usable voltage data. `off_voltage_samples` counts
retained readings. `off_voltage_min_volts`, `off_voltage_mean_volts` and
`off_voltage_max_volts` summarize the retained hours of the last off period.
The mean weights hourly averages by sample count. Off-load readings stay
out of the awake charging trend. Unsupported firmware returns unavailable
history and ordinary sensor polling continues.
