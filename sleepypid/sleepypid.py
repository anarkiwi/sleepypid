#!/usr/bin/python3

"""SleepyPi hat manager."""

import argparse
import bisect
import copy
import datetime
import hashlib
import json
import math
import platform
import random
import secrets
import statistics
import subprocess
import sys
import time
import tempfile
import os
import urllib.parse
import urllib.request
from collections import defaultdict
import serial
from prometheus_client import Gauge, Info, start_http_server

MIN_SLEEP_MINS = 15
MAX_SLEEP_MINS = (6 * 60) - MIN_SLEEP_MINS
MEAN_V = "mean1mSupplyVoltage"
MEAN_C = "mean1mRpiCurrent"
SHUTDOWN_TIMEOUT = 60
PROMETHEUS_PREFIX = "sleepypi_"
# An RTC reading before this epoch has lost its time (battery or oscillator).
MIN_VALID_UNIXTIME = 1700000000
RTC_SYSFS = "/sys/class/rtc"
RTC_KERNEL_DRIVER = "pcf8523"
prometheus_prefix = PROMETHEUS_PREFIX
prometheus_gauges = {}
DIAGNOSTICS = {
    "wakeReason": "last_wake_reason",
    "requestedSeconds": "last_sleep_requested_seconds",
    "actualSeconds": "last_sleep_actual_seconds",
    "alarmFallbacks": "alarm_fallback_total",
    "rtcErrors": "rtc_io_errors_total",
    "watchdogResets": "watchdog_resets_total",
    "brownoutResets": "brownout_resets_total",
    "configValid": "config_crc_valid",
    "resetCause": "reset_cause",
}

# Published resting open-circuit volts per cell -> SOC%, ascending (see interp_soc).
OCV_CURVES = {
    "lifepo4": (
        (2.500, 0),
        (3.000, 10),
        (3.175, 20),
        (3.200, 30),
        (3.225, 40),
        (3.250, 50),
        (3.275, 60),
        (3.300, 70),
        (3.325, 80),
        (3.350, 90),
        (3.400, 100),
    ),
    "lead-acid": (
        (1.893, 0),
        (1.918, 10),
        (1.943, 20),
        (1.968, 30),
        (1.993, 40),
        (2.017, 50),
        (2.040, 60),
        (2.062, 70),
        (2.083, 80),
        (2.103, 90),
        (2.122, 100),
    ),
}


class SerialException(Exception):
    """Serial port exception."""


def get_temp():
    """Return CPU temperature."""
    with open("/sys/class/thermal/thermal_zone0/temp", encoding="utf-8") as temp:
        return float(temp.read()) / 1e3


def get_uptime():
    """Return uptime in seconds."""
    with open("/proc/uptime", encoding="utf-8") as uptime:
        return float(uptime.read().split()[0])


def mean_diff(stats):
    """Return mean, of the consecutive difference of list of numbers."""
    return statistics.mean([y - x for x, y in zip(stats, stats[1:])])


def sleep_duty_seconds(duty_cycle, sleep_interval_mins, max_sleep_mins):
    """Sample geometric failures before waking, capped in whole minutes."""
    if duty_cycle >= 100:
        return 0
    probability = duty_cycle / 100
    if probability <= 0:
        return max_sleep_mins
    failures = math.log1p(-random.random()) / math.log1p(-probability)
    if failures >= math.ceil(max_sleep_mins / sleep_interval_mins):
        return max_sleep_mins
    return int(failures) * sleep_interval_mins


def soc_sleep_duty(soc, gamma):
    """Bend the SOC->sleep duty curve so low charge sleeps harder.

    sleep_duty_seconds treats the duty cycle as the SOC directly, which only
    yields long sleeps once SOC is already deep (E[sleep] = interval*(100-d)/d).
    Raising the normalised SOC to gamma>1 lowers the duty across the mid-range
    (e.g. gamma=2 takes 50% SOC down to a 25% duty -> ~3x the sleep) while
    pinning the 0 and 100 endpoints. gamma=1.0 is the original linear behaviour.
    """
    if gamma == 1.0:
        return soc
    return (max(0.0, soc) / 100.0) ** gamma * 100.0


def prune_voltage_history(history, now, max_age_seconds):
    """Drop samples older than max_age_seconds, preserving ascending order."""
    if not isinstance(history, list):
        return []
    clean = []
    for sample in history:
        if not isinstance(sample, (list, tuple)) or len(sample) != 2:
            continue
        if (
            all(nonnegative(v) for v in sample)
            and sample[1] > 0
            and 0 <= now - sample[0] <= max_age_seconds
            and (not clean or sample[0] > clean[-1][0])
        ):
            clean.append(sample)
    return clean


def voltage_trend(history, min_span_seconds):
    """Volts/hour from the newest sample at least min_span old, else None.

    Sleep gaps are an asset: hours of baseline lift dV/dt far above the hat's
    ADC quantisation, which a short in-wake window cannot clear. Both endpoints
    are sampled awake, so the pack's IR drop is common and cancels.
    """
    if len(history) < 2:
        return None
    last_ts, last_v = history[-1]
    baseline = None
    for sample in reversed(history[:-1]):
        if last_ts - sample[0] >= min_span_seconds:
            baseline = sample
            break
    if baseline is None:
        return None
    return (last_v - baseline[1]) * 3600.0 / (last_ts - baseline[0])


def charging_state(trend, threshold, previous):
    """True while the pack is measurably gaining charge.

    Flat is not charging: an idle pack overnight barely moves, so holding a
    previous 'charging' through the flat would keep the node awake till dawn.
    The previous state stands only while no trend is measurable at all.
    """
    if trend is None:
        return previous
    return trend > threshold


def charging_duty_scale(args, charging):
    """Duty scale applied while the pack is not measurably gaining charge.

    Night, or solar failing to carry the load: the node buys the deficit back
    with sleep now, rather than predicting it.
    """
    if charging:
        return 1.0
    return max(0.0, min(1.0, getattr(args, "not_charging_duty_scale", 1.0)))


def policy_duty(soc, args, scales):
    """Duty from measured SOC, reduced by each independent power policy.

    scales multiply because they answer different questions: how dark is the
    season, how cloudy the forecast, is the pack gaining charge right now.
    """
    duty = soc_sleep_duty(soc, args.soc_sleep_gamma)
    for scale in scales:
        duty *= scale
    return duty


def send_command(command, args):
    """Send a JSON command to the SleepyPi hat and parse response."""

    command_error = None

    try:
        pserial = serial.Serial(
            port=args.port,
            baudrate=args.speed,
            timeout=args.timeout,
            write_timeout=args.timeout,
        )
        command_bytes = ("%s\r" % json.dumps(command)).encode()
        pserial.write(command_bytes)
        response_bytes = b""
        while True:
            serial_byte = pserial.read()
            if len(serial_byte) == 0 or serial_byte in (b"\r", b"\n"):
                break
            response_bytes += serial_byte
    except serial.serialutil.SerialException as err:
        raise SerialException from err
    summary = {
        "command": json.loads(command_bytes.decode()),
        "response": {},
    }
    if response_bytes:
        try:
            reply = json.loads(response_bytes)
        except ValueError as err:
            raise SerialException("malformed reply") from err
        if not isinstance(reply, dict):
            raise SerialException("expected a JSON object")
        summary["response"] = reply
        command_error = summary["response"].get("error", None)

    log_json(args.log, summary, args.prometheus)
    return (summary, command_error)


def checked_reply(command, args, sender):
    """Return a successful reply for this command, or an empty mapping."""
    try:
        summary, error = sender(command, args)
    except (SerialException, OSError):
        return {}
    response = summary.get("response", {})
    if error != "" or response.get("command") != command["command"]:
        return {}
    return response


def configure_sleepypi(args):
    """Apply the thresholds together and verify them with a fresh read."""
    query = {"command": "getconfig"}
    response = checked_reply(query, args, send_command)
    if not response:
        sys.exit("getconfig failed")

    pid_config = {
        "shutdownVoltage": args.deepsleepvoltage,
        "startupVoltage": args.shutdownvoltage,
        "snoozeTimeout": SHUTDOWN_TIMEOUT * 2,
        "overrideEnabled": args.overrideenabled,
        "shutdownRpiCurrent": args.shutdowncurrent,
    }
    if pid_config.items() <= response.items():
        return
    command = {"command": "setconfig", **pid_config}
    if not checked_reply(command, args, send_command):
        sys.exit("setconfig failed")
    if not pid_config.items() <= checked_reply(query, args, send_command).items():
        sys.exit("firmware configuration readback failed")


def flatten_telemetry(obj):
    """Flatten a nested telemetry object into scalar key/value pairs."""
    flat = copy.copy(obj)
    if "loadavg" in flat:
        m1, m5, m15 = flat.pop("loadavg")
        flat["loadavg1m"] = m1
        flat["loadavg5m"] = m5
        flat["loadavg15m"] = m15
    response = flat.get("response")
    if isinstance(response, dict) and response.get("command") == "sensors":
        for key, value in response.items():
            flat[key] = value
        del flat["response"]
    if "window_diffs" in flat:
        for key, value in flat.pop("window_diffs").items():
            flat[key + "_window_diffs"] = value
    return flat


def log_prometheus(prometheus, obj):
    """Update Prometheus gauges from a telemetry object."""
    if not prometheus:
        return
    if obj.get("plan_valid") == 0:
        for name, gauge in prometheus_gauges.items():
            if name.startswith("plan_"):
                gauge.set(math.nan)
    if obj.get("solar_forecast_valid") == 0:
        for name, gauge in prometheus_gauges.items():
            if name.startswith("solar_"):
                gauge.set(math.nan)
    for key, value in flatten_telemetry(obj).items():
        if key == "firmware_version" and isinstance(value, str):
            if key not in prometheus_gauges:
                prometheus_gauges[key] = Info(
                    prometheus_prefix + "firmware", "SleepyPi firmware"
                )
            prometheus_gauges[key].info({"version": value})
            continue
        if isinstance(value, bool):
            value = int(value)
        elif not isinstance(value, (int, float)):
            continue
        gauge = prometheus_gauges.get(key)
        if gauge is None:
            gauge = Gauge(
                "%s%s" % (prometheus_prefix, key), "sleepypi telemetry %s" % key
            )
            prometheus_gauges[key] = gauge
        gauge.set(value)


def log_json(log, obj, prometheus=True):
    """Log JSON object."""

    if os.path.isdir(log):
        ns_time = int(time.time_ns() / 1e6)
        log_dir = os.path.join(log, "%s-%u" % (platform.node(), ns_time))
        if not os.path.exists(log_dir):
            os.mkdir(log_dir)
        log_path = os.path.join(log_dir, "sleepypi.%u" % ns_time)
    else:
        log_path = log

    obj.update(
        {
            "timestamp": time.time(),
            "utctimestamp": str(
                datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
            ),
            "loadavg": os.getloadavg(),
            "uptime": get_uptime(),
            "cputempc": get_temp(),
        }
    )
    with open(log_path, "a", encoding="utf-8") as logfile:
        logfile.write(json.dumps(obj) + "\n")

    log_prometheus(prometheus, obj)


def daylength_hours(day_of_year, latitude):
    """Daylight hours for a day-of-year and latitude (Forsythe et al. 1995)."""
    lat = math.radians(latitude)
    theta = 0.2163108 + 2 * math.atan(
        0.9671396 * math.tan(0.00860 * (day_of_year - 186))
    )
    phi = math.asin(0.39795 * math.cos(theta))
    p = 0.8333  # sun's apparent radius + refraction at sunrise/sunset
    arg = (math.sin(math.radians(p)) + math.sin(lat) * math.sin(phi)) / (
        math.cos(lat) * math.cos(phi)
    )
    arg = max(-1.0, min(1.0, arg))
    return 24.0 - (24.0 / math.pi) * math.acos(arg)


def daylight_bounds(solar_day, latitude, longitude):
    """UTC sunrise and sunset for a local mean solar day since the Unix epoch."""
    date = datetime.date(1970, 1, 1) + datetime.timedelta(days=int(solar_day))
    year_days = datetime.date(date.year, 12, 31).timetuple().tm_yday
    day = date.timetuple().tm_yday
    phase = math.tau * (day - 1) / year_days
    equation = 229.18 * (
        0.000075
        + 0.001868 * math.cos(phase)
        - 0.032077 * math.sin(phase)
        - 0.014615 * math.cos(2 * phase)
        - 0.040849 * math.sin(2 * phase)
    )
    noon = solar_day * 86400 + 43200 - longitude * 240 - equation * 60
    half = daylength_hours(day, latitude) * 1800
    return noon - half, noon + half


def night_sleep_minutes(args, now):
    """Longest permitted sleep ending before the next sunrise margin."""
    day = math.floor((now + args.longitude * 240) / 86400)
    sunrise, sunset = daylight_bounds(day, args.latitude, args.longitude)
    if sunrise <= now < sunset:
        return 0
    if now >= sunset:
        sunrise, _ = daylight_bounds(day + 1, args.latitude, args.longitude)
    spare = math.floor((sunrise - now) / 60) - args.wake_lead_mins
    return min(spare, args.maxsleepmins) if spare >= args.minsleepmins else 0


def forecast_slots(args, hourly, now):
    """Integrate hour-ending irradiance over consecutive 15-minute windows."""
    if not isinstance(hourly, dict):
        return []
    slots = []
    for index in range(72 * 4):
        start = now + index * 900
        end = start + 900
        boundary = (int(start // 3600) + 1) * 3600
        first = hourly.get(str(boundary))
        last = hourly.get(str(boundary + 3600)) if end > boundary else first
        if not all(nonnegative(x) and x <= 2000 for x in (first, last)):
            return []
        overlap = max(0, end - boundary)
        slots.append((first * (900 - overlap) + last * overlap) / 3600000)
    return slots


def required_energy(outputs, demands, reserve):
    """Minimum energy after each slot to cover subsequent deficits."""
    needed = reserve
    floors = []
    for generation, demand in reversed(list(zip(outputs, demands))):
        floors.append(needed)
        needed = max(reserve, needed + demand - generation)
    return floors[::-1]


def energy_plan(args, slots, now, soc):
    """Reserve daytime service before allocating optional night windows."""
    capacity = args.plan_capacity_hours
    reserve = capacity * args.plan_reserve
    energy = minimum = capacity * soc / 100
    outputs = [x * solar_ratio(args) * args.plan_yield_factor for x in slots]
    nights = [night_sleep_minutes(args, now + i * 900) for i in range(len(slots))]
    standby = args.plan_standby_fraction / 4
    # Budget a full observation window after each bounded sleep.
    daytime = []
    observe_at = -1
    for i, night in enumerate(nights):
        if night and i > observe_at:
            observe_at = i + night // 15
        daytime.append(standby if night and i < observe_at else 0.25)
    priority = required_energy(outputs, daytime, reserve)
    continuous = required_energy(outputs, [0.25] * len(slots), reserve)
    result = dict(
        plan_valid=1,
        plan_soc_0h=soc,
        plan_reserve_pct=args.plan_reserve * 100,
        plan_yield_factor=args.plan_yield_factor,
    )
    awake = extra = remaining = 0
    sleeping = False
    for i, generation in enumerate(outputs):
        night = nights[i]
        floor = continuous[i] if night else priority[i]
        affordable = energy + generation - 0.25 >= floor
        if remaining:
            remaining -= 1
            sleeping = True
        else:
            observe = sleeping
            sleeping = not (observe or affordable or generation >= 0.25)
            if sleeping:
                # Recheck daytime deficits within an hour, or before recovery.
                limit = night // 15 if night else min(4, args.maxsleepmins // 15)
                while remaining + 1 < limit and i + remaining + 1 < len(outputs):
                    j = i + remaining + 1
                    if bool(nights[j]) != bool(night) or outputs[j] >= 0.25:
                        break
                    remaining += 1
            if i == 0:
                result["planned_sleep_minutes"] = (
                    (remaining + 1) * 15 if sleeping else 0
                )
                result["plan_reason"] = (
                    (3 if night else 4) if sleeping else (2 if night else 1)
                )
        if not sleeping:
            awake += 0.25
            if night:
                extra += 0.25
        energy = min(
            capacity, max(0, energy + generation - (standby if sleeping else 0.25))
        )
        minimum = min(minimum, energy)
        if (i + 1) % 24 == 0:
            result[f"plan_soc_{(i+1)//4}h"] = energy * 100 / capacity
        if (i + 1) % 96 == 0:
            result[f"plan_solar_{(i+1)//4}h"] = sum(slots[i - 95 : i + 1])
    result.update(
        plan_min_pct=minimum * 100 / capacity,
        plan_extra_hours=extra,
        plan_awake_hours=awake,
    )
    return result


def scheduled_plan(args, forecast, now, voltage, soc):
    """Keep local daylight scheduling on stale or incomplete input."""
    valid_time = now >= MIN_VALID_UNIXTIME
    night = night_sleep_minutes(args, now) if valid_time else 0
    low = voltage <= args.shutdownvoltage
    duration = night or (args.minsleepmins if low and valid_time else 0)
    if not args.predictive:
        return dict(planned_sleep_minutes=duration)
    if (
        valid_time
        and not low
        and forecast.origin is not None
        and 0 <= now - forecast.origin < args.forecast_max_age_hours * 3600
    ):
        slots = forecast_slots(args, forecast.hourly, now)
        if slots:
            return energy_plan(args, slots, now, soc)
    return dict(
        planned_sleep_minutes=duration, plan_valid=0, plan_reason=5 if low else 0
    )


def seasonal_light(args, when=None):
    """Today's clear-sky solar energy as a fraction of the year's range [0,1].

    Energy, not daylength, drives this: winter's low sun angle cuts daily charge
    far more than the shorter day implies.
    """
    latitude = getattr(args, "latitude", 0)
    when = when or datetime.date.today()
    energies = [clearsky_radiation(day, latitude) for day in range(1, 366)]
    emin, emax = min(energies), max(energies)
    today = clearsky_radiation(when.timetuple().tm_yday, latitude)
    light = (today - emin) / (emax - emin) if emax > emin else 1.0
    return max(0.0, min(1.0, light))


def ramp_scale(floor, fraction):
    """Interpolate a duty scale between floor (fraction 0) and 1.0 (fraction 1)."""
    return floor + max(0.0, min(1.0, fraction)) * (1.0 - floor)


def seasonal_duty_scale(args, when=None):
    """Duty scale that banks energy into the pack as the season darkens.

    Winter offers less energy than the pack can be relied on to replace, so the
    same SOC must buy a lower duty. This is a policy about reserve, kept
    separate from SOC, which stays a measurement.
    """
    floor = getattr(args, "winter_duty_scale", 1.0)
    if floor >= 1.0:
        return 1.0
    return ramp_scale(floor, seasonal_light(args, when))


def forecast_duty_scale(args, factor):
    """Duty scale that banks energy ahead of a forecast cloudy spell.

    factor is the expected clear-sky fraction [0,1]; less light -> lower duty,
    so the node sheds load BEFORE the pack sags rather than after.
    """
    floor = getattr(args, "forecast_duty_scale", 1.0)
    if floor >= 1.0 or factor is None:
        return 1.0
    return ramp_scale(floor, factor)


def interp_soc(volts_per_cell, curve):
    """Interpolate a resting-OCV curve -> SOC%, clamped to the curve's ends.

    Charge is not linear in voltage, so a chemistry curve reads a pack far more
    faithfully than a ramp between two policy voltages: on LiFePO4's plateau a
    linear ramp calls a half-empty pack nearly full.
    """
    volts = [point[0] for point in curve]
    socs = [point[1] for point in curve]
    i = bisect.bisect_left(volts, volts_per_cell)
    if i == 0:
        return float(socs[0])
    if i == len(volts):
        return float(socs[-1])
    span = volts[i] - volts[i - 1]
    frac = (volts_per_cell - volts[i - 1]) / span if span else 0.0
    return socs[i - 1] + frac * (socs[i] - socs[i - 1])


def calc_soc(mean_v, args):
    """Measure battery SOC, by OCV curve when a chemistry is configured.

    Falls back to the legacy linear ramp between --shutdownvoltage and
    --fullvoltage when --battery-chemistry is 'linear'. SOC is a measurement:
    policy belongs in the duty scales, not in a moved goalpost here.
    """
    # TODO: IR-compensate with MEAN_C; a loaded reading sits below true OCV.
    curve = OCV_CURVES.get(getattr(args, "battery_chemistry", "linear"))
    if curve:
        return interp_soc(mean_v / args.battery_cells, curve)
    if mean_v >= args.fullvoltage:
        return 100
    if mean_v <= args.shutdownvoltage:
        return 0
    return (
        (mean_v - args.shutdownvoltage)
        / (args.fullvoltage - args.shutdownvoltage)
        * 100
    )


def extraterrestrial_radiation(day_of_year, latitude):
    """Daily top-of-atmosphere radiation Ra in MJ/m^2 (FAO-56 eq. 21).

    The astronomical upper bound on a day's solar energy at this latitude;
    used as the clear-sky reference the forecast is normalised against.
    """
    lat = math.radians(latitude)
    dr = 1 + 0.033 * math.cos(2 * math.pi * day_of_year / 365)
    decl = 0.409 * math.sin(2 * math.pi * day_of_year / 365 - 1.39)
    arg = max(-1.0, min(1.0, -math.tan(lat) * math.tan(decl)))
    sunset = math.acos(arg)
    gsc = 0.0820  # solar constant, MJ/m^2/min
    ra = (
        (24 * 60 / math.pi)
        * gsc
        * dr
        * (
            sunset * math.sin(lat) * math.sin(decl)
            + math.cos(lat) * math.cos(decl) * math.sin(sunset)
        )
    )
    return max(0.0, ra)


def clearsky_radiation(day_of_year, latitude):
    """Clear-sky surface solar radiation Rso in MJ/m^2 (FAO-56, ~0.75*Ra)."""
    return 0.75 * extraterrestrial_radiation(day_of_year, latitude)


def forecast_light_factor(daily_ghi, when, latitude):
    """Expected fraction of clear-sky sunlight over the forecast days [0,1].

    daily_ghi is the per-day forecast global horizontal irradiation (MJ/m^2),
    the first entry for `when`. Each day is divided by its clear-sky reference
    and capped at 1.0; a missing day (None) counts as 0.0 so we err sleepy.
    Returns 1.0 (neutral, no bump) when there is nothing usable to act on.
    """
    ratios = []
    for offset, ghi in enumerate(daily_ghi):
        day = when + datetime.timedelta(days=offset)
        clearsky = clearsky_radiation(day.timetuple().tm_yday, latitude)
        if clearsky <= 0:
            continue
        if ghi is None:
            ratios.append(0.0)
            continue
        ratios.append(max(0.0, min(1.0, ghi / clearsky)))
    if not ratios:
        return 1.0
    return statistics.mean(ratios)


def parse_open_meteo(payload):
    """Open-Meteo daily payload -> per-day GHI in MJ/m^2 (shortwave_radiation_sum)."""
    daily = payload.get("daily", {})
    values = daily.get("shortwave_radiation_sum", [])
    return [None if v is None else float(v) for v in values]


def parse_metservice(payload):
    """MetService/MetOcean point/time payload -> per-day GHI in MJ/m^2.

    Integrates the hourly radiation.shortwave flux (W/m^2) over each UTC day:
    W/m^2 sustained for one hour is W/m^2 * 3600 s = J/m^2, /1e6 -> MJ/m^2.

    NOTE: coded against the documented CF-JSON shape but UNVERIFIED against a
    live response (MetService is a paid plan). Confirm the field layout before
    relying on it; only this parser and forecast_request should need changing.
    """
    dims = payload.get("dimensions", {})
    times = dims.get("time", {}).get("data", [])
    var = payload.get("variables", {}).get("radiation.shortwave", {})
    values = var.get("data", [])
    nodata = payload.get("noData")
    daily = defaultdict(float)
    for ts, val in zip(times, values):
        if val is None or (nodata is not None and val == nodata):
            continue
        day = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()
        daily[day] += float(val) * 3600 / 1e6
    return [daily[day] for day in sorted(daily)]


FORECAST_PARSERS = {
    "open-meteo": parse_open_meteo,
    "metservice": parse_metservice,
}


def nonnegative(value):
    """Finite nonnegative scalar from JSON or a command line option."""
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def solar_options(parser):
    """Register optional monitoring inputs in battery-side units."""
    parser.add_argument(
        "--power-history",
        action="store_true",
        help="read firmware RAM history on startup",
    )
    parser.add_argument(
        "--solar-monitor",
        action="store_true",
        help="forecast the rolling 24-hour solar energy budget",
    )
    parser.add_argument(
        "--predictive",
        action="store_true",
        help="schedule from a rolling 72-hour forecast",
    )
    for name, help_text in {
        "plan-capacity-hours": "effective full pack capacity in awake load hours",
        "plan-reserve": "protected fraction of the effective pack",
        "plan-standby-fraction": "fraction of awake demand remaining during sleep",
        "plan-yield-factor": "fraction of forecast generation credited",
        "solar-load-ratio": "effective horizontal peak output divided by site demand",
        "tilted-load-ratio": "effective peak output relative to load fitted at the configured tilt and bearing",
        "panel-watts": "array nameplate watts",
        "panel-yield": "net delivered fraction of nameplate output",
        "panel-tilt": "degrees from horizontal",
        "panel-azimuth": "degrees clockwise from north",
        "load-watts": "whole-site continuous demand at the pack",
        "battery-ah": "pack capacity in ampere hours",
        "battery-volts": "nominal pack voltage",
        "battery-usable": "usable fraction of nominal pack energy",
    }.items():
        parser.add_argument("--" + name, type=float, help=help_text)


def validate_solar(args, parser):
    """Require an explicit resource basis and avoid mixing calibration planes."""
    if args.predictive and not (
        args.solar_monitor
        and args.daylight_priority
        and args.forecast_days >= 4
        and args.polltime * args.window_samples == 900
        and args.minsleepmins == 15
        and nonnegative(args.plan_capacity_hours)
        and args.plan_capacity_hours > 0
        and all(
            nonnegative(x) and 0 < x <= 1
            for x in (
                args.plan_reserve,
                args.plan_standby_fraction,
                args.plan_yield_factor,
            )
        )
    ):
        parser.error(
            "predictive scheduling requires solar monitoring, daylight priority, 4+ days, 15-minute windows and minimum sleep, capacity and fractions"
        )
    if not args.solar_monitor:
        return
    if (
        args.forecast_provider != "open-meteo"
        or args.latitude is None
        or args.longitude is None
    ):
        parser.error("solar monitoring requires Open-Meteo, latitude and longitude")
    if not (-90 <= args.latitude <= 90 and -180 <= args.longitude <= 180):
        parser.error("invalid site coordinates")
    for key in (
        "panel_watts",
        "panel_yield",
        "load_watts",
        "battery_ah",
        "battery_volts",
        "battery_usable",
        "solar_load_ratio",
        "tilted_load_ratio",
        "forecast_refresh_hours",
        "forecast_max_age_hours",
        "forecast_days",
    ):
        value = getattr(args, key)
        if value is not None and (not nonnegative(value) or not value):
            parser.error(f"{key} must be positive and finite")
    if (args.panel_yield or 0) > 1 or (args.battery_usable or 0) > 1:
        parser.error("yield and usable fractions must be at most one")
    if (
        not 0 <= (args.panel_tilt or 0) <= 90
        or not 0 <= (args.panel_azimuth or 0) < 360
    ):
        parser.error("invalid panel angles")
    if args.panel_tilt and args.panel_azimuth is None:
        parser.error("a tilted panel requires an azimuth")
    if not solar_ratio(args):
        option = "--tilted-load-ratio" if args.panel_tilt else "--solar-load-ratio"
        parser.error(f"provide panel watts, yield and load watts or {option}")


def solar_ratio(args):
    """Use the fitted ratio for the forecast plane until all physical inputs exist."""
    if args.panel_watts and args.panel_yield and args.load_watts:
        return args.panel_watts * args.panel_yield / args.load_watts
    return args.tilted_load_ratio if args.panel_tilt else args.solar_load_ratio


def solar_query(args):
    """Request UTC hour-ending irradiance at the forecast grid location."""
    query = {
        "latitude": round(args.latitude, 2),
        "longitude": round(args.longitude, 2),
        "forecast_days": max(3, args.forecast_days),
        "timeformat": "unixtime",
        "hourly": "shortwave_radiation",
    }
    if args.panel_tilt:
        query.update(
            hourly="global_tilted_irradiance",
            tilt=args.panel_tilt,
            azimuth=args.panel_azimuth - 180,
        )
    return query


def solar_budget(args, hourly, now):
    """Integrate hourly mean flux over [now, now + 24h), clipping both ends."""
    end = now + 86400
    stamp = first_hour = (int(now // 3600) + 1) * 3600
    ratio = solar_ratio(args)
    resource = balance = drawdown = peak = 0.0
    result = {"solar_forecast_valid": 0}
    if not isinstance(hourly, dict):
        return result
    while stamp - 3600 < end:
        flux = hourly.get(str(stamp))
        if not nonnegative(flux):
            return {"solar_forecast_valid": 0}
        hours = (min(stamp, end) - max(stamp - 3600, now)) / 3600
        output = ratio * flux / 1000
        result.setdefault("solar_output_load_ratio", output)
        resource += hours * flux / 1000
        balance += hours * (output - 1)
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
        stamp += 3600
    result.update(
        solar_forecast_valid=1,
        solar_peak_sun_hours=resource,
        solar_balance_load_hours=balance,
        solar_storage_load_hours=drawdown,
        solar_break_even_sun_hours=24 / ratio,
    )
    if args.panel_watts:
        result.update(
            solar_nameplate_output_watts=args.panel_watts
            * hourly[str(first_hour)]
            / 1000,
            solar_nameplate_energy_wh=args.panel_watts * resource,
        )
    if args.battery_ah and args.battery_volts:
        result["battery_nominal_wh"] = args.battery_ah * args.battery_volts
    if args.load_watts:
        result.update(
            solar_effective_peak_watts=ratio * args.load_watts,
            solar_output_watts=result["solar_output_load_ratio"] * args.load_watts,
            solar_energy_wh=resource * ratio * args.load_watts,
            solar_balance_wh=balance * args.load_watts,
        )
        if args.battery_ah and args.battery_volts and args.battery_usable:
            usable = args.battery_ah * args.battery_volts * args.battery_usable
            result.update(
                battery_usable_wh=usable,
                solar_storage_margin_wh=usable - drawdown * args.load_watts,
            )
    return result


def forecast_request(args):
    """Build (url, headers, body) for the configured forecast provider."""
    if args.forecast_provider == "open-meteo":
        base = args.forecast_url or "https://api.open-meteo.com/v1/forecast"
        query = urllib.parse.urlencode(
            {
                "latitude": args.latitude,
                "longitude": args.longitude,
                "daily": "shortwave_radiation_sum",
                "forecast_days": args.forecast_days,
                "timezone": "UTC",
                **(solar_query(args) if getattr(args, "solar_monitor", False) else {}),
            }
        )
        return ("%s?%s" % (base, query), {}, None)
    if args.forecast_provider == "metservice":
        base = args.forecast_url or "https://forecast-v2.metoceanapi.com/point/time"
        body = json.dumps(
            {
                "points": [{"lon": args.longitude, "lat": args.latitude}],
                "variables": ["radiation.shortwave"],
                "time": {
                    "from": datetime.datetime.now(datetime.timezone.utc).strftime(
                        "%Y-%m-%dT%H:00:00Z"
                    ),
                    "interval": "1h",
                    "repeat": args.forecast_days * 24,
                },
            }
        ).encode()
        headers = {"x-api-key": args.forecast_key, "Content-Type": "application/json"}
        return (base, headers, body)
    raise ValueError("unknown forecast provider %s" % args.forecast_provider)


def fetch_forecast(args):
    """Fetch and JSON-decode the raw forecast payload (network IO)."""
    url, headers, body = forecast_request(args)
    request = urllib.request.Request(
        url, data=body, headers=headers, method="POST" if body else "GET"
    )
    with urllib.request.urlopen(request, timeout=args.forecast_timeout) as resp:
        return json.loads(resp.read().decode())


def load_json_cache(path):
    """Return the cached JSON object, or None if absent/unreadable."""
    try:
        with open(path, encoding="utf-8") as cache:
            return json.loads(cache.read())
    except (OSError, ValueError):
        return None


def save_json_cache(path, obj):
    """Persist a JSON object so it survives sleep cycles."""
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=parent or ".", delete=False
    ) as cache:
        try:
            json.dump(obj, cache)
            cache.close()
            os.replace(cache.name, path)
        finally:
            if os.path.exists(cache.name):
                os.unlink(cache.name)


def forecast_status(args, factor, age, cache, outcome):
    """Numeric forecast telemetry for Prometheus.

    outcome is 'live' (fresh fetch), 'cache' (reused, no attempt) or 'error'
    (fetch failed). Exposes the applied factor, cache age, the last outcome,
    which provider is active, and a persisted cumulative error count per
    provider so Prometheus can alert on a failing source even though the daemon
    restarts every wake.
    """
    status = {
        "forecast_factor": factor,
        "forecast_age_seconds": -1.0 if age is None else age,
        "forecast_fetch_ok": int(outcome == "live"),
        "forecast_fetch_error": int(outcome == "error"),
    }
    errors = (cache or {}).get("errors", {})
    for provider in FORECAST_PARSERS:
        key = provider.replace("-", "_")
        status["forecast_source_" + key] = int(provider == args.forecast_provider)
        status["forecast_errors_" + key] = errors.get(provider, 0)
    if getattr(args, "solar_monitor", False) and age is not None:
        status["_hourly"] = cache.get("hourly")
    return status


def record_forecast_error(args, cache):
    """Increment and persist the per-provider error count, keeping any cached factor."""
    if cache is None:
        cache = {"ts": 0, "errors": {}}
    errors = cache.setdefault("errors", {})
    errors[args.forecast_provider] = errors.get(args.forecast_provider, 0) + 1
    try:
        save_json_cache(args.forecast_cache, cache)
    except OSError:
        pass
    return cache


def forecast_cache(args, query, now):
    """Reject future and incompatible snapshots before applying their duty scale."""
    cache = load_json_cache(args.forecast_cache)
    identity = hashlib.sha256(
        json.dumps(
            [
                args.forecast_provider,
                query or [args.latitude, args.longitude],
                getattr(args, "forecast_days", None),
                getattr(args, "forecast_url", ""),
            ]
        ).encode()
    ).hexdigest()
    empty = {"identity": identity, "ts": 0}
    if (
        not isinstance(cache, dict)
        or not nonnegative(cache.get("ts"))
        or cache["ts"] > now
    ):
        return empty
    if cache.get("identity", None if query else identity) != identity:
        return empty
    if cache.get("provider", args.forecast_provider) != args.forecast_provider:
        return empty
    if not query and (
        cache.get("lat", args.latitude) != args.latitude
        or cache.get("lon", args.longitude) != args.longitude
    ):
        return empty
    errors = cache.get("errors", {})
    if not isinstance(errors, dict) or not all(nonnegative(n) for n in errors.values()):
        return empty
    if "factor" in cache and (not nonnegative(cache["factor"]) or cache["factor"] > 1):
        return empty
    cache["identity"] = identity
    cache.pop("lat", None)
    cache.pop("lon", None)
    return cache


def update_forecast(args, now=None, fetcher=fetch_forecast):
    """Return (light_factor, status), honouring cache + fail-sleepy semantics.

    Fetches at most once per --forecast-refresh-hours and persists to
    --forecast-cache, so a single fetch covers a whole wake/sleep cycle. On a
    failed fetch the last cached factor is held until --forecast-max-age-hours,
    after which it reverts to 1.0 (seasonal-only) -- never permanently sleepy,
    or the node could never wake long enough to fetch a fresh forecast. status
    is numeric telemetry (see forecast_status) merged into the Prometheus feed.
    """
    if now is None:
        now = time.time()
    query = solar_query(args) if getattr(args, "solar_monitor", False) else {}
    cache = forecast_cache(args, query, now)
    if "factor" in cache:
        age = now - cache.get("ts", 0)
        if age < min(args.forecast_refresh_hours, args.forecast_max_age_hours) * 3600:
            return cache["factor"], forecast_status(
                args, cache["factor"], age, cache, "cache"
            )
    try:
        payload = fetcher(args)
        daily = FORECAST_PARSERS[args.forecast_provider](payload)[: args.forecast_days]
        if (
            not daily
            or not any(value is not None for value in daily)
            or any(
                value is not None and (value < 0 or not math.isfinite(value))
                for value in daily
            )
        ):
            raise ValueError("invalid forecast radiation")
        when = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
        factor = forecast_light_factor(daily, when, args.latitude)
        new_cache = {
            "ts": now,
            "provider": args.forecast_provider,
            "identity": cache["identity"],
            "factor": factor,
            "daily_ghi": daily,
            "errors": (cache or {}).get("errors", {}),
        }
        if query and isinstance(payload.get("hourly"), dict):
            hourly = payload["hourly"]
            times = hourly.get("time", [])
            flux = hourly.get(query["hourly"], [])
            if (
                isinstance(times, list)
                and isinstance(flux, list)
                and all(type(t) is int for t in times)
                and len(times) == len(flux) == len(set(times))
            ):
                new_cache["hourly"] = {str(t): v for t, v in zip(times, flux)}
        save_json_cache(args.forecast_cache, new_cache)
        return factor, forecast_status(args, factor, 0.0, new_cache, "live")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        cache = record_forecast_error(args, cache)
        if "factor" in cache:
            age = now - cache.get("ts", 0)
            if age < args.forecast_max_age_hours * 3600:
                return cache["factor"], forecast_status(
                    args, cache["factor"], age, cache, "error"
                )
        return 1.0, forecast_status(args, 1.0, None, cache, "error")


def forecast_enabled(args):
    """Fetch for either energy monitoring or forecast duty scaling."""
    return (
        getattr(args, "solar_monitor", False)
        or getattr(args, "forecast_duty_scale", 1.0) < 1.0
    ) and getattr(args, "forecast_provider", "none") != "none"


def ntp_synchronized(runner=subprocess.run):
    """Check systemd, then chrony directly on hosts without rtcsync."""
    for command in (
        ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
        ["chronyc", "-n", "waitsync", "1"],
    ):
        try:
            result = runner(
                command, capture_output=True, text=True, check=False, timeout=10
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if result.returncode == 0 and (
            command[0] == "chronyc" or result.stdout.strip() == "yes"
        ):
            return True
    return False


def kernel_rtc_bound(sysfs=RTC_SYSFS):
    """True if the kernel has bound its PCF8523 driver to the hat's RTC."""
    try:
        entries = sorted(os.listdir(sysfs))
    except OSError:
        return False
    for entry in entries:
        if not entry.startswith("rtc"):
            continue
        try:
            with open(os.path.join(sysfs, entry, "name"), encoding="utf-8") as name:
                if RTC_KERNEL_DRIVER in name.read():
                    return True
        except OSError:
            continue
    return False


def step_clock(unixtime):
    """Step the system clock (CLOCK_REALTIME) to unixtime."""
    time.clock_settime(time.CLOCK_REALTIME, float(unixtime))


def firmware_diagnostics(args, sender):
    """Read the optional diagnostics command without requiring it on older hats."""
    response = checked_reply({"command": "getdiag"}, args, sender)
    if not response.get("version") or not DIAGNOSTICS.keys() <= response.keys():
        return {"firmware_diag_ok": 0}
    return {
        "firmware_diag_ok": 1,
        "firmware_version": response["version"],
        **{metric: response[key] for key, metric in DIAGNOSTICS.items()},
    }


def history_records(args, command, limit):
    """Read a bounded newest-first ring through the normal JSON command log."""
    records = []
    for index in range(limit):
        record = checked_reply({"command": command, "index": index}, args, send_command)
        count = record.get("count")
        if (
            not valid_fields(record, "count", "index")
            or not index < count <= limit
            or record.get("index") != index
            or (records and count != records[0]["count"])
        ):
            return []
        records.append(record)
        if len(records) == count:
            break
    return records


def valid_fields(record, *keys):
    """Check unsigned integer fields from the serial protocol."""
    return all(
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= 0xFFFFFFFF
        for value in map(record.get, keys)
    )


def off_voltage_metrics(records, seq):
    """Weight hourly means by sample count, skipping empty hours."""
    if not records:
        return {}
    sampled = []
    for index, record in enumerate(records):
        if (
            not valid_fields(
                record, "seq", "offsetSeconds", "samples", "minMv", "meanMv", "maxMv"
            )
            or record["seq"] != seq
            or record["offsetSeconds"] + index * 3600 != records[0]["offsetSeconds"]
            or not record["minMv"] <= record["meanMv"] <= record["maxMv"] <= 65535
        ):
            return {}
        if record["samples"]:
            sampled.append(record)
    count = sum(v["samples"] for v in sampled)
    if not count:
        return {}
    return {
        "off_voltage_ok": 1,
        "off_voltage_samples": count,
        "off_voltage_min_volts": min(v["minMv"] for v in sampled) / 1000,
        "off_voltage_mean_volts": sum(v["meanMv"] * v["samples"] for v in sampled)
        / (1000 * count),
        "off_voltage_max_volts": max(v["maxMv"] for v in sampled) / 1000,
    }


def history_metrics(args):
    """Summarize the last completed power cycle independently of the RTC."""
    unavailable = {"history_ok": 0, "off_voltage_ok": 0}
    events = history_records(args, "gethistory", 16)
    if (
        not events
        or events[0].get("kind") != "on"
        or not valid_fields(events[0], "seq")
        or len(events) != min(events[0]["seq"], 16)
    ):
        return unavailable
    head = events[0]
    for index, event in enumerate(events):
        if not valid_fields(event, "seq", "seconds", "unixtime"):
            return unavailable
        seq = head["seq"] - index
        kind = "boot" if seq == 1 else "off" if seq % 2 else "on"
        if event["seq"] != seq or event.get("kind") != kind:
            return unavailable
    metrics = {
        "history_ok": 1,
        "history_seq": head["seq"],
        "last_power_on_unixtime": head["unixtime"],
        "off_voltage_ok": 0,
    }
    if events[1]["kind"] == "boot":
        return metrics
    off = events[1]
    metrics.update(
        last_power_off_unixtime=off["unixtime"],
        last_on_seconds=off["seconds"],
        last_off_seconds=head["seconds"],
    )
    duration = off["seconds"] + head["seconds"]
    if duration:
        metrics["last_cycle_duty"] = off["seconds"] / duration
    metrics.update(
        off_voltage_metrics(history_records(args, "getvoltage", 24), off["seq"])
    )
    latest = checked_reply({"command": "gethistory", "index": 0}, args, send_command)
    if any(
        latest.get(key) != head[key] for key in ("seq", "kind", "unixtime", "seconds")
    ):
        return unavailable
    return metrics


def rtc_command(command, args, sender):
    """Send an RTC command; return its response, or None on any failure."""
    try:
        summary, command_error = sender(command, args)
    except SerialException:
        return None
    response = (summary or {}).get("response", {})
    if command_error or command_error is None or "unixtime" not in response:
        return None
    return response


def sync_rtc(
    args,
    now=None,
    synced=None,
    sender=send_command,
    set_clock=step_clock,
    sysfs=RTC_SYSFS,
):
    """Reconcile the system clock and the hat's RTC, which the firmware owns.

    With NTP synchronized the system clock is the reference, and a drifted RTC
    is set over serial (the firmware re-arms any pending alarm). Without NTP the
    RTC restores the system clock, forward only: the clock already carries the
    last saved time, so an RTC behind it is the one that is wrong.
    """
    kernel_bound = kernel_rtc_bound(sysfs)
    if kernel_bound:
        print(
            "warning: kernel rtc-%s driver is bound and can cancel the hat's "
            "wake alarm; see docs/rtc.md" % RTC_KERNEL_DRIVER,
            file=sys.stderr,
        )
    response = rtc_command({"command": "gettime"}, args, sender)
    if now is None:
        now = time.time()
    diagnostics = firmware_diagnostics(args, sender)
    if response is None:
        status = {"rtc_sync_ok": 0, **diagnostics}
        log_json(args.log, dict(status), args.prometheus)
        return status
    if synced is None:
        synced = ntp_synchronized()
    rtc_unixtime = response["unixtime"]
    offset = rtc_unixtime - now
    status = {
        **diagnostics,
        "rtc_sync_ok": 1,
        "rtc_sync_timestamp_seconds": now,
        "rtc_running": response.get("rtcRunning"),
        "rtc_battery_low": response.get("rtcBatteryLow"),
        "rtc_offset_seconds": offset,
        "ntp_synced": int(synced),
        "rtc_set": 0,
        "clock_stepped": 0,
        "rtc_kernel_driver": int(kernel_bound),
    }
    if synced:
        if not kernel_bound and abs(offset) > args.rtc_max_drift:
            settime = {"command": "settime", "unixtime": int(round(now))}
            status["rtc_set"] = int(rtc_command(settime, args, sender) is not None)
    elif (
        response.get("rtcRunning")
        and rtc_unixtime > MIN_VALID_UNIXTIME
        and offset > args.rtc_max_drift
    ):
        try:
            set_clock(rtc_unixtime)
            status["clock_stepped"] = 1
            status["rtc_sync_timestamp_seconds"] = rtc_unixtime
        except OSError:
            pass
    log_json(args.log, dict(status), args.prometheus)
    return status


def call_script(script, timeout=SHUTDOWN_TIMEOUT):
    """Call an external script with a timeout."""
    return subprocess.call(["timeout", str(timeout), script])


def snooze(args, duration):
    """Run poweroff only for a confirmed alarm belonging to this transaction."""
    if kernel_rtc_bound():
        print("kernel owns RTC; skipping snooze", file=sys.stderr)
        return False
    txid = secrets.randbelow(0xFFFFFFFF) + 1
    command = {"command": "snooze", "duration": duration, "txid": txid}
    ack = checked_reply(command, args, send_command)
    if ack.get("duration") == duration and alarm_matches(
        ack, txid, duration, "unixtime"
    ):
        armed = True
    else:
        last = checked_reply({"command": "getlastsnooze"}, args, send_command)
        armed = last.get("alarmset") is True and alarm_matches(
            last, txid, duration, "lastsnoozeunixtime"
        )
    if armed:
        try:
            if call_script(args.sleepscript) == 0:
                return True
        except OSError as err:
            print(f"shutdown script failed: {err}", file=sys.stderr)
    cancel = checked_reply(
        {"command": "cancelsnooze", "txid": txid}, args, send_command
    )
    if cancel.get("txid") != txid or cancel.get("alarmset") is not False:
        print("snooze cancellation unconfirmed", file=sys.stderr)
    return False


def alarm_matches(reply, txid, duration, start_key):
    """Require the requested interval and nonce even when recovering a lost reply."""
    start = reply.get(start_key)
    return (
        reply.get("txid") == txid
        and reply.get("alarmset", True) is True
        and isinstance(start, int)
        and start > 0
        and reply.get("alarmunixtime") == start + duration * 60
    )


def safe_sync_rtc(args):
    """sync_rtc that never raises into the event loop."""
    try:
        return sync_rtc(args)
    except (OSError, ValueError, KeyError, TypeError) as err:
        print("rtc sync failed: %s" % err, file=sys.stderr)
        return None


class ForecastState:
    """Track the origin time of a cached forecast across polls."""

    def __init__(self):
        self.factor = 1.0
        self.telemetry = {}
        self.hourly = None
        self.origin = None
        self.refresh_at = 0

    def refresh(self, args, now):
        """Schedule a cache hit relative to the original fetch."""
        self.factor, self.telemetry = update_forecast(args, now=now)
        self.hourly = self.telemetry.pop("_hourly", None)
        age = self.telemetry.get("forecast_age_seconds", -1)
        self.origin = now - age if age >= 0 else None
        refresh = args.forecast_refresh_hours * 3600
        self.refresh_at = now + refresh
        if self.origin is not None and not self.telemetry.get("forecast_fetch_error"):
            self.refresh_at = self.origin + min(
                refresh, args.forecast_max_age_hours * 3600
            )

    def poll(self, args, now):
        """Refresh on schedule and expire a failed fallback between fetches."""
        limit = args.forecast_max_age_hours * 3600
        if now >= self.refresh_at or (self.origin is not None and now < self.origin):
            self.refresh(args, now)
        if self.origin is not None:
            age = now - self.origin
            if age >= limit:
                self.factor = 1.0
                self.origin = self.hourly = None
                age = -1
            self.telemetry.update(forecast_age_seconds=age, forecast_factor=self.factor)
        if args.solar_monitor:
            budget = solar_budget(args, self.hourly, now)
            log_json(args.log, {**self.telemetry, **budget}, args.prometheus)


def sensor_sample(args):
    """Only complete awake measurement windows can drive sleep decisions."""
    try:
        summary, error = send_command({"command": "sensors"}, args)
    except SerialException:
        return None
    response = (summary or {}).get("response", {})
    if error != "" or response.get("command") != "sensors":
        return None
    if not response.get("meanValid", True) or not response.get("powerState", True):
        return None
    if (
        not all(nonnegative(response.get(k)) for k in (MEAN_C, MEAN_V))
        or not response[MEAN_V]
    ):
        return None
    return {
        MEAN_C: response[MEAN_C],
        MEAN_V: response[MEAN_V],
        "cputempc": summary["cputempc"],
    }


def loop(args):
    """Event loop."""

    next_rtc_sync = 0
    if args.rtc_sync:
        safe_sync_rtc(args)
        next_rtc_sync = time.time() + args.rtc_sync_interval_mins * 60
    sample_count = 0
    window_stats = defaultdict(list)
    window_diffs = {}
    forecast = ForecastState()
    if args.power_history:
        log_json(args.log, history_metrics(args), args.prometheus)
    history_max_age = args.voltage_history_max_age_hours * 3600
    voltage_history = prune_voltage_history(
        load_json_cache(args.voltage_history) or [], time.time(), history_max_age
    )
    # fail awake: an unknown charge state must never strand the node asleep.
    charging = True

    while True:
        if args.rtc_sync and time.time() >= next_rtc_sync:
            safe_sync_rtc(args)
            next_rtc_sync = time.time() + args.rtc_sync_interval_mins * 60
        if forecast_enabled(args):
            forecast.poll(args, time.time())
        response = sensor_sample(args)
        if response:
            sample_count += 1
            for stat, value in response.items():
                window_stats[stat].append(value)
            for stat in window_stats:
                window_stats[stat] = window_stats[stat][-(args.window_samples) :]
                if len(window_stats[stat]) > 1:
                    window_diffs[stat] = mean_diff(window_stats[stat])
            now = time.time()
            voltage_history = prune_voltage_history(
                voltage_history + [[now, response[MEAN_V]]], now, history_max_age
            )
            trend = voltage_trend(voltage_history, args.charge_min_span_mins * 60)
            charging = charging_state(trend, args.charge_trend_threshold, charging)
            if window_diffs and sample_count >= args.window_samples:
                soc = calc_soc(response[MEAN_V], args)
                seasonal_scale = seasonal_duty_scale(args)
                cloud_scale = forecast_duty_scale(args, forecast.factor)
                charge_scale = charging_duty_scale(args, charging)
                duty = policy_duty(
                    soc, args, (seasonal_scale, cloud_scale, charge_scale)
                )
                if args.daylight_priority:
                    plan = scheduled_plan(args, forecast, now, response[MEAN_V], soc)
                    planned = plan["planned_sleep_minutes"]
                    duty = 0.0 if planned else 100.0
                window_summary = {
                    "window_diffs": window_diffs,
                    "soc": soc,
                    "duty": duty,
                    "charging": charging,
                    "seasonal_duty_scale": seasonal_scale,
                    "forecast_duty_scale": cloud_scale,
                    "charging_duty_scale": charge_scale,
                }
                if args.daylight_priority:
                    window_summary.update(plan)
                if trend is not None:
                    window_summary["voltage_trend"] = trend
                if forecast_enabled(args):
                    window_summary.update(forecast.telemetry)
                log_json(args.log, window_summary, args.prometheus)
                # persisted here so the pre-sleep sample survives the poweroff
                try:
                    save_json_cache(args.voltage_history, voltage_history)
                except OSError:
                    pass
                if args.sleepscript and (sample_count % args.window_samples == 0):
                    duration = (
                        planned
                        if args.daylight_priority
                        else sleep_duty_seconds(
                            duty, args.minsleepmins, args.maxsleepmins
                        )
                    )
                    if duration and snooze(args, duration):
                        sys.exit(0)
        time.sleep(args.polltime)


def parse_args(argv=None):
    """Parse command line arguments (sys.argv when argv is None)."""
    DEFAULT_POLL_TIME = int(60)
    DEFAULT_WINDOW_SAMPLES = int(15 * DEFAULT_POLL_TIME / 60)  # 15m
    parser = argparse.ArgumentParser(description="sleepypi hat manager")
    parser.add_argument("--port", default="/dev/ttyAMA1", help="sleepypi serial port")
    parser.add_argument("--speed", default=9600, type=int, help="sleepypi baudrate")
    parser.add_argument(
        "--timeout", default=5, type=int, help="sleepypi serial timeout"
    )
    parser.add_argument(
        "--polltime",
        default=DEFAULT_POLL_TIME,
        type=int,
        help="sleepypi sensor poll period",
    )
    parser.add_argument(
        "--log",
        default="/var/log/sleepypid.log",
        help="if a file, log to this file, if a directory, log telemetry in a subdirectory",
    )
    parser.add_argument(
        "--window_samples",
        default=DEFAULT_WINDOW_SAMPLES,
        type=int,
        help="window size for sample results",
    )
    parser.add_argument(
        "--battery-chemistry",
        default="linear",
        choices=["linear"] + sorted(OCV_CURVES),
        help="battery chemistry; a chemistry interpolates its resting OCV curve "
        "for SOC and ignores --fullvoltage (and so the seasonal/forecast "
        'scaling of it). "linear" keeps the legacy ramp between '
        "--shutdownvoltage and --fullvoltage",
    )
    parser.add_argument(
        "--battery-cells",
        default=0,
        type=int,
        help="cells in series; required with --battery-chemistry (e.g. 8 for a "
        "24V LiFePO4 pack), as OCV curves are per cell",
    )
    parser.add_argument(
        "--not-charging-duty-scale",
        default=1.0,
        type=float,
        help="scale the duty cycle by this while the pack is not charging, so "
        "the node sleeps harder overnight (1.0 disables)",
    )
    parser.add_argument(
        "--charge-trend-threshold",
        default=0.01,
        type=float,
        help="volts/hour above which the pack counts as charging; at or below "
        "it (including flat) it does not",
    )
    parser.add_argument(
        "--charge-min-span-mins",
        default=180,
        type=int,
        help="minimum baseline for a charge trend. A solar pack drifts slowly, "
        "so short spans are mostly sensor noise: on a 24V LiFePO4 pack a "
        "30m span misread ~45%% of the night as charging, 3h under 5%%",
    )
    parser.add_argument(
        "--voltage-history",
        default="/var/lib/sleepypid/voltage.json",
        help="where supply voltage samples persist, so a trend can be measured "
        "across a sleep",
    )
    parser.add_argument(
        "--voltage-history-max-age-hours",
        default=24.0,
        type=float,
        help="discard persisted voltage samples older than this",
    )
    parser.add_argument(
        "--deepsleepvoltage",
        default=12.8,
        type=float,
        help="voltage at which sleepypi will disable power itself",
    )
    parser.add_argument(
        "--shutdownvoltage",
        default=12.9,
        type=float,
        help="voltage at which sleepyid will disable power",
    )
    parser.add_argument(
        "--shutdowncurrent",
        default=250,
        type=int,
        help="current in mA at which the Pi is considered shutdown",
    )
    parser.add_argument(
        "--fullvoltage",
        default=13.3,
        type=float,
        help="voltage considered full for the linear SOC curve",
    )
    parser.add_argument(
        "--winter-duty-scale",
        default=1.0,
        type=float,
        help="duty scale at the darkest day of the year, ramping to 1.0 at the "
        "lightest by clear-sky solar energy. Winter offers less energy "
        "than the pack can be relied on to replace, so the same SOC buys "
        "a lower duty and banks the difference (1.0 disables)",
    )
    parser.add_argument(
        "--latitude",
        default=None,
        type=float,
        help="site latitude in degrees (negative south) for --winter-duty-scale",
    )
    parser.add_argument(
        "--longitude",
        default=None,
        type=float,
        help="site longitude in degrees (negative west) for the solar forecast",
    )
    parser.add_argument(
        "--forecast-duty-scale",
        default=1.0,
        type=float,
        help="duty scale when the solar forecast shows no sunlight, ramping to "
        "1.0 at a clear forecast, so the node banks energy BEFORE a cloudy "
        "spell rather than after it (1.0 disables)",
    )
    parser.add_argument(
        "--forecast-provider",
        default="open-meteo",
        choices=sorted(FORECAST_PARSERS) + ["none"],
        help="solar forecast source; open-meteo is keyless, metservice is the "
        "paid NZ MetService API and needs --forecast-key",
    )
    parser.add_argument(
        "--forecast-key",
        default="",
        help="API key for the forecast provider (required for metservice, a "
        "paid plan from console.metoceanapi.com)",
    )
    parser.add_argument(
        "--forecast-days",
        default=3,
        type=int,
        help="number of forecast days to average available sunlight over",
    )
    parser.add_argument(
        "--forecast-cache",
        default="/var/lib/sleepypid/forecast.json",
        help="file to persist the last forecast across sleep cycles",
    )
    parser.add_argument(
        "--forecast-refresh-hours",
        default=6.0,
        type=float,
        help="re-fetch the forecast no more often than this",
    )
    parser.add_argument(
        "--forecast-max-age-hours",
        default=48.0,
        type=float,
        help="hold the last forecast this long on fetch failure before "
        "reverting to the seasonal-only threshold",
    )
    parser.add_argument(
        "--forecast-timeout",
        default=15,
        type=int,
        help="solar forecast HTTP timeout in seconds",
    )
    parser.add_argument(
        "--forecast-url",
        default="",
        help="override the forecast provider base URL (mainly for testing)",
    )
    parser.add_argument(
        "--soc-sleep-gamma",
        default=1.0,
        type=float,
        help="exponent bending the SOC->sleep curve; >1 sleeps harder at low "
        "charge (e.g. 2.0 ~triples the sleep at 50%% SOC), 1.0 is linear",
    )
    parser.add_argument(
        "--minsleepmins",
        default=MIN_SLEEP_MINS,
        type=int,
        help="sleep interval in whole minutes",
    )
    parser.add_argument(
        "--maxsleepmins",
        default=MAX_SLEEP_MINS,
        type=int,
        help="maximum sleep in whole minutes",
    )
    parser.add_argument(
        "--overrideenabled",
        default=1,
        type=int,
        help="enable the sleepypi power override button",
    )
    parser.add_argument(
        "--sleepscript", default="", help="script to run to clean poweroff"
    )
    parser.add_argument("--startscript", default="", help="script to run on startup")
    parser.add_argument(
        "--argjson", default="", help="file with JSON to override arguments"
    )
    parser.add_argument(
        "--prometheus-port",
        default=9110,
        type=int,
        help="port to expose Prometheus metrics on",
    )
    parser.add_argument(
        "--prometheus-prefix",
        default=PROMETHEUS_PREFIX,
        help="prefix for exported Prometheus metric names (set empty for bare names)",
    )
    parser.add_argument("--prometheus", dest="prometheus", action="store_true")
    parser.add_argument("--no-prometheus", dest="prometheus", action="store_false")
    parser.set_defaults(prometheus=True)
    parser.add_argument(
        "--rtc-sync",
        dest="rtc_sync",
        action="store_true",
        help="sync the system clock and the hat's RTC over serial",
    )
    parser.add_argument("--no-rtc-sync", dest="rtc_sync", action="store_false")
    parser.set_defaults(rtc_sync=True)
    parser.add_argument(
        "--rtc-max-drift",
        default=2.0,
        type=float,
        help="seconds of RTC/system clock offset tolerated before correcting",
    )
    parser.add_argument(
        "--rtc-sync-interval-mins",
        default=60.0,
        type=float,
        help="minutes between RTC syncs",
    )
    parser.add_argument(
        "--daylight-priority",
        action="store_true",
        help="stay awake by day and schedule bounded sleeps at night",
    )
    parser.add_argument(
        "--wake-lead-mins",
        type=int,
        default=MIN_SLEEP_MINS,
        help="minutes to allow for startup before sunrise",
    )
    solar_options(parser)
    main_args = override_args(parser.parse_args(argv))
    validate_solar(main_args, parser)
    if main_args.daylight_priority and not (
        main_args.latitude is not None
        and -90 < main_args.latitude < 90
        and main_args.longitude is not None
        and -180 <= main_args.longitude <= 180
        and type(main_args.wake_lead_mins) is int
        and main_args.wake_lead_mins >= 0
    ):
        parser.error(
            "daylight priority requires site coordinates and a nonnegative wake lead"
        )
    if not (
        isinstance(main_args.minsleepmins, int)
        and isinstance(main_args.maxsleepmins, int)
        and 2 <= main_args.minsleepmins <= main_args.maxsleepmins <= 1438
    ):
        parser.error(
            "require integer minutes: 2 <= minsleepmins <= maxsleepmins <= 1438"
        )
    assert main_args.shutdownvoltage > main_args.deepsleepvoltage
    assert main_args.fullvoltage > main_args.shutdownvoltage
    assert main_args.soc_sleep_gamma > 0
    assert main_args.charge_trend_threshold >= 0
    for scale in (
        "not_charging_duty_scale",
        "winter_duty_scale",
        "forecast_duty_scale",
    ):
        assert 0.0 <= getattr(main_args, scale) <= 1.0, "%s must be 0..1" % scale
    if main_args.battery_chemistry != "linear":
        assert (
            main_args.battery_cells > 0
        ), "--battery-chemistry requires --battery-cells"
    if main_args.winter_duty_scale < 1.0:
        assert main_args.latitude is not None, "--winter-duty-scale requires --latitude"
    if forecast_enabled(main_args) and main_args.forecast_provider == "metservice":
        assert (
            main_args.forecast_key
        ), "--forecast-provider metservice requires --forecast-key"
    main_args.latitude = main_args.latitude or 0.0
    main_args.longitude = main_args.longitude or 0.0
    return main_args


def override_args(main_args):
    """Override parsed arguments from the --argjson file, if any."""
    if main_args.argjson:
        with open(main_args.argjson, encoding="utf-8") as f:
            argjson = json.loads(f.read())
            for k, v in argjson.items():
                if hasattr(main_args, k):
                    setattr(main_args, k, v)
    return main_args


def main(argv=None):
    """Parse arguments, configure the hat and run the event loop."""
    global prometheus_prefix  # pylint: disable=global-statement
    main_args = parse_args(argv)
    if main_args.prometheus:
        prometheus_prefix = main_args.prometheus_prefix
        start_http_server(main_args.prometheus_port)
    if main_args.startscript:
        call_script(main_args.startscript)
    configure_sleepypi(main_args)
    loop(main_args)


if __name__ == "__main__":
    main()
