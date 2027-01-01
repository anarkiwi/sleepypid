#!/usr/bin/python3

import contextlib
import datetime
import io
import json
import os
import subprocess
import tempfile
import unittest
from collections import namedtuple
from types import SimpleNamespace
from unittest import mock
import serial
from prometheus_client import REGISTRY
import sleepypid
from sleepypid import (
    MIN_VALID_UNIXTIME,
    SerialException,
    configure_sleepypi,
    fetch_forecast,
    forecast_request,
    get_temp,
    kernel_rtc_bound,
    log_json,
    loop,
    main,
    ntp_synchronized,
    record_forecast_error,
    safe_sync_rtc,
    send_command,
    step_clock,
    sync_rtc,
    get_uptime,
    mean_diff,
    sleep_duty_seconds,
    soc_sleep_duty,
    calc_soc,
    flatten_telemetry,
    log_prometheus,
    call_script,
    parse_args,
    override_args,
    daylength_hours,
    seasonal_light,
    seasonal_duty_scale,
    forecast_duty_scale,
    extraterrestrial_radiation,
    clearsky_radiation,
    forecast_light_factor,
    parse_open_meteo,
    parse_metservice,
    update_forecast,
    OCV_CURVES,
    interp_soc,
    prune_voltage_history,
    voltage_trend,
    charging_state,
    charging_duty_scale,
    policy_duty,
)


class SleepyidTestCase(unittest.TestCase):
    """Test sleepypid"""

    def test_call_script(self):
        call_script("ls")
        call_script("/bin/notsogood")
        call_script("cat", timeout=2)

    def test_uptime(self):
        self.assertGreaterEqual(get_uptime(), 0)

    def test_soc(self):
        args = namedtuple("args", ("fullvoltage", "shutdownvoltage"))
        args.fullvoltage = 13.3
        args.shutdownvoltage = 12.9
        self.assertEqual(100, calc_soc(13.3, args))
        self.assertEqual(100, calc_soc(14, args))
        self.assertEqual(0, calc_soc(12.9, args))
        self.assertEqual(0, calc_soc(12.8, args))
        self.assertAlmostEqual(50, calc_soc(13.1, args), places=2)

    def test_calc_soc_linear_static_fullvoltage(self):
        args = namedtuple("args", ("fullvoltage", "shutdownvoltage"))
        args.fullvoltage = 26.0
        args.shutdownvoltage = 24.3
        self.assertAlmostEqual(41.18, calc_soc(25.0, args), places=1)

    def test_daylength_hours(self):
        # southern hemisphere: winter solstice (Jun) shorter than summer (Dec)
        june = daylength_hours(172, -40.0)
        december = daylength_hours(355, -40.0)
        self.assertLess(june, december)
        self.assertAlmostEqual(june, 9.2, delta=0.4)
        self.assertAlmostEqual(december, 15.1, delta=0.4)
        # equator is ~12h year round
        self.assertAlmostEqual(daylength_hours(172, 0.0), 12.0, delta=0.2)

    def test_seasonal_duty_scale(self):
        args = SimpleNamespace(winter_duty_scale=0.5, latitude=-40.0)
        winter = seasonal_duty_scale(args, datetime.date(2026, 6, 21))
        summer = seasonal_duty_scale(args, datetime.date(2026, 12, 21))
        # southern hemisphere: darkest June -> banks hardest, lightest Dec -> free
        self.assertAlmostEqual(0.5, winter, places=2)
        self.assertAlmostEqual(1.0, summer, places=2)
        self.assertLess(winter, summer)

    def test_seasonal_duty_scale_disabled(self):
        off = SimpleNamespace(winter_duty_scale=1.0, latitude=-40.0)
        self.assertEqual(1.0, seasonal_duty_scale(off, datetime.date(2026, 6, 21)))

    def test_seasonal_duty_scale_energy_ramp(self):
        # energy-based interpolation banks harder than a daylength-linear ramp
        # through the dark half: winter's low sun angle cuts charge more than
        # the shorter day implies.
        args = SimpleNamespace(winter_duty_scale=0.5, latitude=-40.0)
        when = datetime.date(2026, 5, 1)
        energy = seasonal_duty_scale(args, when)
        daylengths = [daylength_hours(d, args.latitude) for d in range(1, 366)]
        dmin, dmax = min(daylengths), max(daylengths)
        light = (daylength_hours(when.timetuple().tm_yday, args.latitude) - dmin) / (
            dmax - dmin
        )
        self.assertLess(energy, 0.5 + light * 0.5)

    def test_seasonal_light_bounds(self):
        args = SimpleNamespace(latitude=-40.0)
        self.assertAlmostEqual(
            0.0, seasonal_light(args, datetime.date(2026, 6, 21)), places=2
        )
        self.assertAlmostEqual(
            1.0, seasonal_light(args, datetime.date(2026, 12, 21)), places=2
        )

    def test_extraterrestrial_radiation(self):
        # FAO-56 Example 8: 3 September (day 246) at 20 S -> Ra ~ 32.2 MJ/m^2
        self.assertAlmostEqual(32.2, extraterrestrial_radiation(246, -20.0), delta=0.3)
        # clear-sky surface reference is 0.75 * Ra
        self.assertAlmostEqual(
            0.75 * extraterrestrial_radiation(246, -20.0),
            clearsky_radiation(246, -20.0),
            places=5,
        )

    def test_forecast_light_factor(self):
        when = datetime.date(2026, 6, 21)
        lat = -40.0
        clearsky = clearsky_radiation(when.timetuple().tm_yday, lat)
        # a clear forecast (~ clear-sky energy) -> full light, no extra sleep
        self.assertGreater(forecast_light_factor([clearsky] * 3, when, lat), 0.95)
        # heavily clouded forecast -> little light -> sleepier
        self.assertAlmostEqual(
            0.2, forecast_light_factor([clearsky * 0.2] * 3, when, lat), delta=0.05
        )
        # a missing day counts as zero (err sleepy); empty -> neutral 1.0
        self.assertAlmostEqual(
            0.5, forecast_light_factor([None, clearsky], when, lat), delta=0.05
        )
        self.assertEqual(1.0, forecast_light_factor([], when, lat))

    def test_forecast_duty_scale(self):
        args = SimpleNamespace(forecast_duty_scale=0.5)
        # clear forecast -> no banking; overcast -> full banking
        self.assertAlmostEqual(1.0, forecast_duty_scale(args, 1.0), places=5)
        self.assertAlmostEqual(0.5, forecast_duty_scale(args, 0.0), places=5)
        self.assertAlmostEqual(0.75, forecast_duty_scale(args, 0.5), places=5)

    def test_forecast_duty_scale_disabled(self):
        args = SimpleNamespace(forecast_duty_scale=1.0)
        self.assertEqual(1.0, forecast_duty_scale(args, 0.0))
        args.forecast_duty_scale = 0.5
        self.assertEqual(1.0, forecast_duty_scale(args, None))

    def test_parse_open_meteo(self):
        payload = {
            "daily": {
                "time": ["2026-06-02", "2026-06-03", "2026-06-04"],
                "shortwave_radiation_sum": [6.0, 4.5, None],
            }
        }
        self.assertEqual([6.0, 4.5, None], parse_open_meteo(payload))

    def test_parse_metservice(self):
        # hourly W/m^2 integrated to MJ/m^2 per UTC day; noData filtered out
        payload = {
            "noData": -9999.0,
            "dimensions": {"time": {"data": [0, 3600, 7200]}},
            "variables": {"radiation.shortwave": {"data": [100.0, 200.0, -9999.0]}},
        }
        # two valid hourly W/m^2 samples on the first UTC day integrate to MJ/m^2
        self.assertEqual(1, len(parse_metservice(payload)))
        self.assertAlmostEqual(1.08, parse_metservice(payload)[0], places=5)

    def _forecast_args(self, cache_path):
        return SimpleNamespace(
            forecast_cache=cache_path,
            forecast_refresh_hours=6.0,
            forecast_max_age_hours=48.0,
            forecast_provider="open-meteo",
            latitude=-40.0,
            longitude=120.0,
            forecast_days=3,
        )

    def test_update_forecast_live(self):
        now = 1700000000
        payload = {
            "daily": {
                "time": ["a", "b", "c"],
                "shortwave_radiation_sum": [1.0, 1.0, 1.0],
            }
        }
        with tempfile.TemporaryDirectory() as test_dir:
            args = self._forecast_args(os.path.join(test_dir, "forecast.json"))
            factor, status = update_forecast(args, now=now, fetcher=lambda a: payload)
            when = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
            self.assertAlmostEqual(
                forecast_light_factor([1.0, 1.0, 1.0], when, args.latitude), factor
            )
            self.assertEqual(1, status["forecast_fetch_ok"])
            self.assertEqual(0, status["forecast_fetch_error"])
            self.assertEqual(1, status["forecast_source_open_meteo"])
            self.assertEqual(0, status["forecast_errors_open_meteo"])
            self.assertTrue(os.path.exists(args.forecast_cache))

    def _write_cache(self, path, **kwargs):
        with open(path, "w", encoding="utf-8") as cache:
            cache.write(json.dumps(kwargs))

    def _boom(self, _args):
        raise OSError("forecast unreachable")

    def test_update_forecast_fresh_cache(self):
        now = 1700000000
        with tempfile.TemporaryDirectory() as test_dir:
            args = self._forecast_args(os.path.join(test_dir, "forecast.json"))
            self._write_cache(args.forecast_cache, ts=now, factor=0.3, errors={})
            # fresh cache -> reused without calling the (raising) fetcher
            factor, status = update_forecast(args, now=now, fetcher=self._boom)
            self.assertEqual(0.3, factor)
            self.assertEqual(0, status["forecast_fetch_error"])

    def test_update_forecast_stale_cache_held(self):
        now = 1700000000
        with tempfile.TemporaryDirectory() as test_dir:
            args = self._forecast_args(os.path.join(test_dir, "forecast.json"))
            # older than refresh (6h) but within max-age (48h) -> hold last value
            self._write_cache(
                args.forecast_cache, ts=now - 10 * 3600, factor=0.4, errors={}
            )
            factor, status = update_forecast(args, now=now, fetcher=self._boom)
            self.assertEqual(0.4, factor)
            self.assertEqual(1, status["forecast_fetch_error"])
            # the failure is counted and persisted for Prometheus
            self.assertEqual(1, status["forecast_errors_open_meteo"])
            with open(args.forecast_cache, encoding="utf-8") as cache:
                self.assertEqual(1, json.loads(cache.read())["errors"]["open-meteo"])

    def test_update_forecast_expired_cache_neutral(self):
        now = 1700000000
        with tempfile.TemporaryDirectory() as test_dir:
            args = self._forecast_args(os.path.join(test_dir, "forecast.json"))
            # older than max-age -> revert to seasonal-neutral (factor 1.0)
            self._write_cache(
                args.forecast_cache, ts=now - 100 * 3600, factor=0.4, errors={}
            )
            factor, status = update_forecast(args, now=now, fetcher=self._boom)
            self.assertEqual(1.0, factor)
            self.assertEqual(1, status["forecast_fetch_error"])

    def test_flatten_telemetry(self):
        flat = flatten_telemetry(
            {
                "command": {"command": "sensors"},
                "response": {
                    "command": "sensors",
                    "error": "",
                    "rpiCurrent": 1,
                    "supplyVoltage": 2,
                    "meanValid": True,
                },
                "loadavg": [1, 2, 3],
                "window_diffs": {"cputempc": 0.01},
            }
        )
        # response keys hoisted to the top level
        self.assertEqual(1, flat["rpiCurrent"])
        self.assertEqual(2, flat["supplyVoltage"])
        self.assertNotIn("response", flat)
        # loadavg tuple expanded into per-window keys
        self.assertEqual(1, flat["loadavg1m"])
        self.assertEqual(3, flat["loadavg15m"])
        self.assertNotIn("loadavg", flat)
        # window_diffs flattened with a suffix
        self.assertEqual(0.01, flat["cputempc_window_diffs"])
        self.assertNotIn("window_diffs", flat)

    def test_log_prometheus(self):
        log_prometheus(False, {"soc": 42})
        self.assertIsNone(REGISTRY.get_sample_value("sleepypi_soc"))
        log_prometheus(
            True,
            {
                "command": {"command": "sensors"},
                "response": {
                    "command": "sensors",
                    "error": "",
                    "rpiCurrent": 1,
                    "supplyVoltage": 1,
                    "mean1mSupplyVoltage": 1,
                    "mean1mRpiCurrent": 1,
                    "min1mSupplyVoltage": 1,
                    "min1mRpiCurrent": 1,
                    "max1mSupplyVoltage": 1,
                    "max1mRpiCurrent": 1,
                    "meanValid": True,
                    "powerState": True,
                    "powerStateOverride": False,
                    "uptimems": 1,
                },
                "timestamp": 1,
                "utctimestamp": "2021-01-01 01:11:11.11",
                "loadavg": [1, 1, 1],
                "uptime": 1,
                "cputempc": 5,
            },
        )
        log_prometheus(
            True,
            {
                "window_diffs": {
                    "mean1mRpiCurrent": 0.1,
                    "mean1mSupplyVoltage": -0.01,
                    "cputempc": 0.01,
                },
                "soc": 100,
                "timestamp": 1,
                "utctimestamp": "2021-01-01 01:11:11.11",
                "loadavg": [1, 1, 1],
                "uptime": 1,
                "cputempc": 5,
            },
        )
        # numeric sensor values are exported as gauges
        self.assertEqual(1, REGISTRY.get_sample_value("sleepypi_mean1mSupplyVoltage"))
        # booleans are coerced to 0/1
        self.assertEqual(1, REGISTRY.get_sample_value("sleepypi_powerState"))
        self.assertEqual(0, REGISTRY.get_sample_value("sleepypi_powerStateOverride"))
        # window diffs and derived values are exported
        self.assertEqual(100, REGISTRY.get_sample_value("sleepypi_soc"))
        self.assertAlmostEqual(
            0.01, REGISTRY.get_sample_value("sleepypi_cputempc_window_diffs")
        )
        # non-numeric values (strings/dicts) are not exported
        self.assertIsNone(REGISTRY.get_sample_value("sleepypi_utctimestamp"))

    def test_prometheus_prefix_empty(self):
        # an empty prefix exports bare metric names for drop-in compatibility
        # with the legacy pushgateway series.
        original_prefix = sleepypid.prometheus_prefix
        sleepypid.prometheus_prefix = ""
        try:
            log_prometheus(True, {"window_diffs": {}, "legacyBareMetric": 7})
        finally:
            sleepypid.prometheus_prefix = original_prefix
        self.assertEqual(7, REGISTRY.get_sample_value("legacyBareMetric"))
        self.assertIsNone(REGISTRY.get_sample_value("sleepypi_legacyBareMetric"))

    def test_prometheus_prefix_arg(self):
        args = parse_args([])
        self.assertEqual("sleepypi_", args.prometheus_prefix)

    def test_mean_diff(self):
        self.assertEqual(0, mean_diff([0, 1, 2, 3, 4, 3, 2, 1, 0]))
        self.assertEqual(0, mean_diff([1, 1]))
        self.assertEqual(-0.25, mean_diff([1, 1.5, 0.5]))
        voltages = [12.8, 12.8, 12.8, 12.9, 12.9, 12.9, 13.0, 13.0, 13.0]
        self.assertAlmostEqual(0.025, mean_diff(voltages), places=2)
        self.assertAlmostEqual(-0.025, mean_diff(list(reversed(voltages))), places=2)

    def test_sleep_duty_seconds(self):
        self.assertEqual(0, sleep_duty_seconds(100, 15, 1440))
        self.assertEqual(1440, sleep_duty_seconds(0, 15, 1440))
        pct75_sleep_time = 0
        for _ in range(1000):
            pct75_sleep_time += sleep_duty_seconds(75, 15, 1440)
        pct50_sleep_time = 0
        for _ in range(1000):
            pct50_sleep_time += sleep_duty_seconds(50, 15, 1440)
        pct10_sleep_time = 0
        for _ in range(1000):
            pct10_sleep_time += sleep_duty_seconds(10, 15, 1440)
        self.assertGreater(pct10_sleep_time, pct50_sleep_time)
        self.assertGreater(pct50_sleep_time, pct75_sleep_time)

    def test_bounded_sleep(self):
        with mock.patch.object(
            sleepypid.random, "random", side_effect=[0.25, 0.6, 0.8, 0.95, 0.99]
        ):
            self.assertEqual(
                [0, 15, 30, 35], [sleep_duty_seconds(50, 15, 35) for _ in range(4)]
            )
            self.assertEqual(345, sleep_duty_seconds(0.01, 15, 345))

    def test_sleep_argument_bounds(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for argv in (
                ["--minsleepmins", "1"],
                ["--minsleepmins", "2.5"],
                ["--maxsleepmins", "1440"],
                ["--maxsleepmins", "14"],
            ):
                with self.assertRaises(SystemExit, msg=argv):
                    parse_args(argv)
            with tempfile.NamedTemporaryFile(mode="w") as conf:
                json.dump({"maxsleepmins": 1440}, conf)
                conf.flush()
                with self.assertRaises(SystemExit):
                    parse_args(["--argjson", conf.name])

    def test_soc_sleep_duty(self):
        # gamma 1.0 is the identity (original linear behaviour)
        self.assertEqual(50, soc_sleep_duty(50, 1.0))
        # endpoints are pinned regardless of gamma
        self.assertEqual(0, soc_sleep_duty(0, 2.0))
        self.assertEqual(100, soc_sleep_duty(100, 2.0))
        # gamma>1 lowers the mid-range duty -> sleepier for the same SOC
        self.assertAlmostEqual(25, soc_sleep_duty(50, 2.0), places=5)
        self.assertLess(soc_sleep_duty(75, 2.0), 75)
        # a lower duty yields more sleep through sleep_duty_seconds
        bent = sum(
            sleep_duty_seconds(soc_sleep_duty(50, 2.0), 15, 1440) for _ in range(1000)
        )
        linear = sum(sleep_duty_seconds(50, 15, 1440) for _ in range(1000))
        self.assertGreater(bent, linear)

    def test_soc_sleep_gamma_arg(self):
        self.assertEqual(1.0, parse_args([]).soc_sleep_gamma)

    def test_ocv_curves_wellformed(self):
        for chemistry, curve in OCV_CURVES.items():
            volts = [v for v, _ in curve]
            socs = [s for _, s in curve]
            self.assertEqual(sorted(volts), volts, chemistry)
            self.assertEqual(sorted(socs), socs, chemistry)
            self.assertEqual((0, 100), (socs[0], socs[-1]), chemistry)

    def test_interp_soc_clamps_and_interpolates(self):
        curve = ((3.0, 0), (3.2, 50), (3.4, 100))
        self.assertEqual(0, interp_soc(2.0, curve))
        self.assertEqual(100, interp_soc(4.0, curve))
        self.assertEqual(0, interp_soc(3.0, curve))
        self.assertEqual(50, interp_soc(3.2, curve))
        self.assertAlmostEqual(25, interp_soc(3.1, curve), places=5)

    def test_interp_soc_is_not_linear(self):
        # the point of the curve: equal voltage steps are unequal charge steps
        curve = OCV_CURVES["lifepo4"]
        plateau = interp_soc(3.30, curve) - interp_soc(3.25, curve)
        top = interp_soc(3.40, curve) - interp_soc(3.35, curve)
        self.assertAlmostEqual(20, plateau, places=5)
        self.assertAlmostEqual(10, top, places=5)
        self.assertGreater(plateau, top)

    def test_calc_soc_lifepo4_curve(self):
        args = SimpleNamespace(
            battery_chemistry="lifepo4",
            battery_cells=8,
            fullvoltage=26.0,
            shutdownvoltage=24.3,
        )
        self.assertAlmostEqual(64.5, calc_soc(26.29, args), places=1)
        self.assertAlmostEqual(90.2, calc_soc(26.81, args), places=1)
        linear = SimpleNamespace(
            battery_chemistry="linear", fullvoltage=27.0, shutdownvoltage=24.3
        )
        # the linear ramp calls the same pack fuller, which kept the node awake
        self.assertGreater(calc_soc(26.29, linear), calc_soc(26.29, args))

    def test_calc_soc_curve_ignores_fullvoltage(self):
        args = SimpleNamespace(
            battery_chemistry="lifepo4",
            battery_cells=8,
            fullvoltage=26.0,
            shutdownvoltage=24.3,
        )
        # an OCV curve is a property of the pack, not of a policy voltage
        before = calc_soc(26.4, args)
        args.fullvoltage = 99.0
        self.assertEqual(before, calc_soc(26.4, args))
        self.assertAlmostEqual(70.0, before, places=1)

    def test_prune_voltage_history(self):
        history = [[100, 26.0], [200, 26.1], [300, 26.2]]
        self.assertEqual(history, prune_voltage_history(history, 300, 1000))
        self.assertEqual(
            [[200, 26.1], [300, 26.2]], prune_voltage_history(history, 300, 150)
        )
        self.assertEqual([], prune_voltage_history(history, 10000, 10))

    def test_voltage_trend_needs_a_baseline(self):
        self.assertIsNone(voltage_trend([], 1800))
        self.assertIsNone(voltage_trend([[0, 26.0]], 1800))
        # 10m of samples cannot clear a 30m minimum span
        self.assertIsNone(voltage_trend([[0, 26.0], [600, 26.1]], 1800))

    def test_voltage_trend_across_a_sleep(self):
        # a 2h sleep gap is the baseline: +0.2V over 2h -> +0.1V/h, charging
        charging = voltage_trend([[0, 26.3], [7200, 26.5]], 1800)
        self.assertAlmostEqual(0.1, charging, places=5)
        discharging = voltage_trend([[0, 26.5], [7200, 26.3]], 1800)
        self.assertAlmostEqual(-0.1, discharging, places=5)

    def test_voltage_trend_uses_newest_valid_baseline(self):
        # an old sample must not average day and night together
        history = [[0, 20.0], [3600, 26.3], [7200, 26.5]]
        self.assertAlmostEqual(0.2, voltage_trend(history, 1800), places=5)

    def test_charging_state(self):
        self.assertTrue(charging_state(0.1, 0.01, False))
        self.assertFalse(charging_state(-0.1, 0.01, True))

    def test_charging_state_flat_is_not_charging(self):
        # holding 'charging' through a flat idle night would keep it awake
        self.assertFalse(charging_state(0.0, 0.01, True))
        self.assertFalse(charging_state(0.001, 0.01, True))

    def test_charging_state_holds_when_unmeasurable(self):
        # no baseline yet -> caller's state stands (fail awake at boot)
        self.assertTrue(charging_state(None, 0.01, True))
        self.assertFalse(charging_state(None, 0.01, False))

    def test_charging_duty_scale(self):
        args = SimpleNamespace(not_charging_duty_scale=0.25)
        self.assertEqual(1.0, charging_duty_scale(args, True))
        self.assertEqual(0.25, charging_duty_scale(args, False))
        neutral = SimpleNamespace(not_charging_duty_scale=1.0)
        self.assertEqual(1.0, charging_duty_scale(neutral, False))

    def test_policy_duty_composes_scales(self):
        args = SimpleNamespace(soc_sleep_gamma=2.0)
        base = policy_duty(64.5, args, ())
        self.assertAlmostEqual(41.6, base, places=1)
        # independent policies multiply: dark season AND not charging
        self.assertAlmostEqual(
            base * 0.5 * 0.25, policy_duty(64.5, args, (0.5, 0.25)), places=5
        )
        # neutral scales leave the SOC duty alone
        self.assertAlmostEqual(base, policy_duty(64.5, args, (1.0, 1.0)), places=5)

    def test_charge_args_default_neutral(self):
        args = parse_args([])
        self.assertEqual("linear", args.battery_chemistry)
        self.assertEqual(1.0, args.not_charging_duty_scale)
        self.assertEqual(1.0, args.winter_duty_scale)
        self.assertEqual(1.0, args.forecast_duty_scale)

    def test_parse_args(self):
        with tempfile.TemporaryDirectory() as test_dir:
            argjson_file = os.path.join(test_dir, "asgjson.txt")
            with open(argjson_file, "w", encoding="utf-8") as f:
                argsjson_txt = json.dumps({"shutdowncurrent": 123})
                f.write(argsjson_txt)

            main_args = parse_args([])
            self.assertNotEqual(main_args.shutdowncurrent, 123)
            main_args.argjson = argjson_file
            main_args = override_args(main_args)
            self.assertEqual(main_args.shutdowncurrent, 123)


RTC_NOW = 1750000000.0


def read_log(path):
    """Parse every JSON line of a daemon log file."""
    with open(path, encoding="utf-8") as log:
        return [json.loads(line) for line in log]


class FakeSender:
    """Stand-in for send_command, replying per command name.

    Summaries carry cputempc as send_command's do, because log_json adds it.
    """

    def __init__(self, replies):
        self.replies = replies
        self.commands = []

    def __call__(self, command, _args):
        self.commands.append(command)
        reply = self.replies[command["command"]]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            return reply
        summary = {"command": command, "response": reply, "cputempc": 42.0}
        return (summary, reply.get("error"))


def gettime(unixtime, running=True, error=""):
    """A firmware gettime response."""
    return {
        "command": "gettime",
        "unixtime": unixtime,
        "rtcBatteryLow": False,
        "rtcRunning": running,
        "error": error,
    }


class LoggingTestCase(unittest.TestCase):
    """Base for tests whose code under test writes the daemon log."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, "sleepypid.log")
        patcher = mock.patch.object(sleepypid, "get_temp", return_value=42.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def daemon_args(self, *extra):
        """Parsed daemon args with every persistent path in the temp dir."""
        return parse_args(
            [
                "--log",
                self.log,
                "--no-prometheus",
                "--voltage-history",
                os.path.join(self.tmp.name, "voltage.json"),
                "--forecast-cache",
                os.path.join(self.tmp.name, "forecast.json"),
            ]
            + list(extra)
        )


class NtpSynchronizedTestCase(unittest.TestCase):
    """ntp_synchronized"""

    @staticmethod
    def runner(stdout, returncode=0):
        calls = []

        def run(cmd, **_kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout)

        return run, calls

    def test_yes_is_synchronized(self):
        run, calls = self.runner("yes\n")
        self.assertTrue(ntp_synchronized(runner=run))
        self.assertEqual(
            [["timedatectl", "show", "-p", "NTPSynchronized", "--value"]], calls
        )

    def test_no_is_not_synchronized(self):
        for status in (0, 1):
            runner = mock.Mock(
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout="no\n"),
                    subprocess.CompletedProcess([], status),
                ]
            )
            self.assertEqual(ntp_synchronized(runner), status == 0)
            self.assertEqual(
                runner.call_args.args[0], ["chronyc", "-n", "waitsync", "1"]
            )

    def test_nonzero_rc_is_not_synchronized(self):
        self.assertFalse(ntp_synchronized(runner=self.runner("yes\n", 1)[0]))

    def test_exceptions_are_not_synchronized(self):
        for exc in (
            FileNotFoundError("timedatectl"),
            subprocess.TimeoutExpired("timedatectl", 10),
        ):

            def run(*_args, exc=exc, **_kwargs):
                raise exc

            self.assertFalse(ntp_synchronized(runner=run))


class KernelRtcBoundTestCase(unittest.TestCase):
    """kernel_rtc_bound"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.tmp.cleanup)

    def rtc(self, entry, name=None):
        os.makedirs(os.path.join(self.tmp.name, entry))
        if name is not None:
            with open(
                os.path.join(self.tmp.name, entry, "name"), "w", encoding="utf-8"
            ) as name_file:
                name_file.write(name)

    def test_missing_sysfs(self):
        self.assertFalse(kernel_rtc_bound(os.path.join(self.tmp.name, "absent")))

    def test_empty_sysfs(self):
        self.assertFalse(kernel_rtc_bound(self.tmp.name))

    def test_pcf8523_bound(self):
        self.rtc("rtc0", "rtc-pcf8523 1-0068\n")
        self.assertTrue(kernel_rtc_bound(self.tmp.name))

    def test_other_rtc_not_bound(self):
        self.rtc("rtc0", "rtc-ds1307 1-0068\n")
        self.assertFalse(kernel_rtc_bound(self.tmp.name))

    def test_skips_unreadable_and_non_rtc_entries(self):
        self.rtc("rtc0")
        self.rtc("power", "rtc-pcf8523 1-0068\n")
        self.assertFalse(kernel_rtc_bound(self.tmp.name))
        self.rtc("rtc1", "rtc-pcf8523 1-0068\n")
        self.assertTrue(kernel_rtc_bound(self.tmp.name))


class StepClockTestCase(unittest.TestCase):
    """step_clock"""

    def test_steps_realtime(self):
        with mock.patch.object(sleepypid.time, "clock_settime") as settime:
            step_clock(RTC_NOW)
        settime.assert_called_once_with(sleepypid.time.CLOCK_REALTIME, RTC_NOW)


class SyncRtcTestCase(LoggingTestCase):
    """sync_rtc"""

    def setUp(self):
        super().setUp()
        self.sysfs = os.path.join(self.tmp.name, "rtc")
        self.stepped = []

    def set_clock(self, unixtime):
        self.stepped.append(unixtime)

    def sync(self, sender, synced, now=RTC_NOW, **kwargs):
        sender.replies.setdefault("getdiag", {"error": "unknown command"})
        args = self.daemon_args("--rtc-max-drift", "2")
        kwargs.setdefault("set_clock", self.set_clock)
        return sync_rtc(
            args, now=now, synced=synced, sender=sender, sysfs=self.sysfs, **kwargs
        )

    def test_serial_failure(self):
        sender = FakeSender({"gettime": SerialException()})
        self.assertEqual(
            {"rtc_sync_ok": 0, "firmware_diag_ok": 0}, self.sync(sender, True)
        )
        self.assertEqual(0, read_log(self.log)[-1]["rtc_sync_ok"])

    def test_firmware_error(self):
        sender = FakeSender({"gettime": gettime(RTC_NOW, error="bad")})
        self.assertEqual(
            {"rtc_sync_ok": 0, "firmware_diag_ok": 0}, self.sync(sender, True)
        )

    def test_no_response(self):
        sender = FakeSender({"gettime": ({"response": {}}, None)})
        self.assertEqual(
            {"rtc_sync_ok": 0, "firmware_diag_ok": 0}, self.sync(sender, True)
        )

    def test_synced_within_drift_leaves_rtc(self):
        sender = FakeSender({"gettime": gettime(int(RTC_NOW) + 1)})
        status = self.sync(sender, True)
        self.assertEqual(
            {
                "rtc_sync_ok": 1,
                "firmware_diag_ok": 0,
                "rtc_sync_timestamp_seconds": RTC_NOW,
                "rtc_running": True,
                "rtc_battery_low": False,
                "rtc_offset_seconds": 1.0,
                "ntp_synced": 1,
                "rtc_set": 0,
                "clock_stepped": 0,
                "rtc_kernel_driver": 0,
            },
            status,
        )
        self.assertEqual(
            ["gettime", "getdiag"], [c["command"] for c in sender.commands]
        )
        self.assertEqual(1.0, read_log(self.log)[-1]["rtc_offset_seconds"])

    def test_diagnostics(self):
        diag = dict(
            command="getdiag",
            version="2.0.0",
            error="",
            wakeReason=3,
            requestedSeconds=300,
            actualSeconds=420,
            alarmFallbacks=4,
            rtcErrors=1,
            watchdogResets=2,
            brownoutResets=0,
            configValid=True,
            resetCause=8,
        )
        status = self.sync(
            FakeSender({"gettime": gettime(int(RTC_NOW)), "getdiag": diag}), True
        )
        self.assertEqual(1, status["firmware_diag_ok"])
        self.assertEqual(420, status["last_sleep_actual_seconds"])
        self.assertEqual(3, status["last_wake_reason"])
        log_prometheus(True, status)
        self.assertEqual(
            1, REGISTRY.get_sample_value("sleepypi_firmware_info", {"version": "2.0.0"})
        )
        self.assertEqual(4, REGISTRY.get_sample_value("sleepypi_alarm_fallback_total"))

    def test_synced_drift_sets_rtc_either_direction(self):
        for rtc in (RTC_NOW - 30, RTC_NOW + 30):
            sender = FakeSender(
                {"gettime": gettime(int(rtc)), "settime": gettime(int(RTC_NOW))}
            )
            status = self.sync(sender, True, now=RTC_NOW + 0.6)
            self.assertEqual(1, status["rtc_set"])
            self.assertEqual(
                {"command": "settime", "unixtime": int(RTC_NOW) + 1},
                sender.commands[-1],
            )
            self.assertEqual([], self.stepped)

    def test_synced_settime_failure(self):
        for reply in (gettime(int(RTC_NOW), error="invalid"), SerialException()):
            sender = FakeSender(
                {"gettime": gettime(int(RTC_NOW) - 30), "settime": reply}
            )
            status = self.sync(sender, True)
            self.assertEqual(1, status["rtc_sync_ok"])
            self.assertEqual(0, status["rtc_set"])

    def test_unsynced_steps_clock_forward_to_rtc(self):
        rtc = int(RTC_NOW) + 3600
        status = self.sync(FakeSender({"gettime": gettime(rtc)}), False)
        self.assertEqual([rtc], self.stepped)
        self.assertEqual(1, status["clock_stepped"])
        self.assertEqual(0, status["ntp_synced"])
        self.assertEqual(0, status["rtc_set"])

    def test_unsynced_never_steps_backward(self):
        status = self.sync(FakeSender({"gettime": gettime(int(RTC_NOW) - 3600)}), False)
        self.assertEqual([], self.stepped)
        self.assertEqual(0, status["clock_stepped"])

    def test_unsynced_within_drift_not_stepped(self):
        self.sync(FakeSender({"gettime": gettime(int(RTC_NOW) + 1)}), False)
        self.assertEqual([], self.stepped)

    def test_unsynced_untrusted_rtc_not_stepped(self):
        stopped = gettime(int(RTC_NOW) + 3600, running=False)
        self.sync(FakeSender({"gettime": stopped}), False)
        lost = gettime(MIN_VALID_UNIXTIME - 1)
        self.sync(FakeSender({"gettime": lost}), False, now=MIN_VALID_UNIXTIME - 3600)
        self.assertEqual([], self.stepped)

    def test_unsynced_step_not_permitted(self):
        def deny(_unixtime):
            raise PermissionError("CAP_SYS_TIME")

        status = self.sync(
            FakeSender({"gettime": gettime(int(RTC_NOW) + 3600)}),
            False,
            set_clock=deny,
        )
        self.assertEqual(0, status["clock_stepped"])
        self.assertEqual(1, status["rtc_sync_ok"])

    def test_kernel_driver_bound_warns(self):
        os.makedirs(os.path.join(self.sysfs, "rtc0"))
        with open(
            os.path.join(self.sysfs, "rtc0", "name"), "w", encoding="utf-8"
        ) as name:
            name.write("rtc-pcf8523 1-0068\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = self.sync(
                FakeSender({"gettime": gettime(int(RTC_NOW) - 60)}), True
            )
        self.assertEqual(0, status["rtc_set"])
        self.assertEqual(1, status["rtc_kernel_driver"])
        self.assertIn("docs/rtc.md", stderr.getvalue())
        self.assertEqual(1, stderr.getvalue().count("\n"))

    def test_defaults_query_clock_and_ntp(self):
        sender = FakeSender({"gettime": gettime(int(RTC_NOW) + 100)})
        with mock.patch.object(
            sleepypid, "ntp_synchronized", return_value=False
        ), mock.patch.object(sleepypid.time, "time", return_value=RTC_NOW):
            status = self.sync(sender, None, now=None)
        self.assertEqual(0, status["ntp_synced"])
        self.assertEqual(100.0, status["rtc_offset_seconds"])
        self.assertEqual([int(RTC_NOW) + 100], self.stepped)

    def test_prometheus_names(self):
        log_prometheus(True, {"rtc_offset_seconds": -3.5, "rtc_sync_ok": 1})
        self.assertEqual(-3.5, REGISTRY.get_sample_value("sleepypi_rtc_offset_seconds"))
        self.assertEqual(1, REGISTRY.get_sample_value("sleepypi_rtc_sync_ok"))

    def test_safe_sync_rtc_contains_errors(self):
        args = self.daemon_args()
        with mock.patch.object(sleepypid, "sync_rtc", side_effect=OSError("log")):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(safe_sync_rtc(args))
        with mock.patch.object(sleepypid, "sync_rtc", return_value={"rtc_sync_ok": 1}):
            self.assertEqual({"rtc_sync_ok": 1}, safe_sync_rtc(args))

    def test_rtc_args(self):
        args = parse_args([])
        self.assertTrue(args.rtc_sync)
        self.assertEqual(2.0, args.rtc_max_drift)
        self.assertEqual(60.0, args.rtc_sync_interval_mins)
        args = parse_args(
            ["--no-rtc-sync", "--rtc-max-drift", "0.5", "--rtc-sync-interval-mins", "5"]
        )
        self.assertFalse(args.rtc_sync)
        self.assertEqual(0.5, args.rtc_max_drift)
        self.assertEqual(5.0, args.rtc_sync_interval_mins)


class FakeSerial:
    """pyserial stand-in replying with one byte per read()."""

    instances = []

    def __init__(self, reply=b"", **kwargs):
        self.kwargs = kwargs
        self.written = b""
        self.pending = [reply[i : i + 1] for i in range(len(reply))]
        FakeSerial.instances.append(self)

    def write(self, data):
        self.written += data

    def read(self):
        return self.pending.pop(0) if self.pending else b""


class SendCommandTestCase(LoggingTestCase):
    """send_command"""

    def send(self, reply):
        FakeSerial.instances = []
        args = self.daemon_args("--port", "/dev/null", "--timeout", "3")
        with mock.patch.object(
            sleepypid.serial,
            "Serial",
            side_effect=lambda **kw: FakeSerial(reply, **kw),
        ):
            return send_command({"command": "gettime"}, args)

    def test_round_trip(self):
        summary, error = self.send(
            b'{"command": "gettime", "unixtime": 5, "error": ""}\rtrailing'
        )
        self.assertEqual("", error)
        self.assertEqual(5, summary["response"]["unixtime"])
        self.assertEqual({"command": "gettime"}, summary["command"])
        port = FakeSerial.instances[0]
        self.assertEqual(b'{"command": "gettime"}\r', port.written)
        self.assertEqual(
            {"port": "/dev/null", "baudrate": 9600, "timeout": 3, "write_timeout": 3},
            port.kwargs,
        )
        self.assertEqual([b"t"], port.pending[:1])
        self.assertEqual(5, read_log(self.log)[-1]["response"]["unixtime"])

    def test_malformed_reply(self):
        for reply in (b"{", b"[]", b"\xff"):
            with self.assertRaises(SerialException):
                self.send(reply)

    def test_no_reply(self):
        summary, error = self.send(b"")
        self.assertIsNone(error)
        self.assertEqual({}, summary["response"])

    def test_serial_error(self):
        args = self.daemon_args()
        with mock.patch.object(
            sleepypid.serial,
            "Serial",
            side_effect=serial.serialutil.SerialException("gone"),
        ):
            with self.assertRaises(SerialException):
                send_command({"command": "gettime"}, args)


class ConfigureTestCase(unittest.TestCase):
    """configure_sleepypi"""

    ARGS = SimpleNamespace(
        deepsleepvoltage=24.0,
        shutdownvoltage=24.3,
        overrideenabled=0,
        shutdowncurrent=600,
    )
    MATCHING = {
        "shutdownVoltage": 24.0,
        "startupVoltage": 24.3,
        "snoozeTimeout": sleepypid.SHUTDOWN_TIMEOUT * 2,
        "overrideEnabled": 0,
        "shutdownRpiCurrent": 600,
        "error": "",
    }

    def configure(self, initial, readback=None, error=""):
        responses = [
            dict(initial, command="getconfig"),
            {"command": "setconfig", "error": error},
            dict(readback or {}, command="getconfig"),
        ]
        with mock.patch.object(
            sleepypid,
            "send_command",
            side_effect=[({"response": r}, r.get("error")) for r in responses],
        ) as sender:
            configure_sleepypi(self.ARGS)
        return [call.args[0] for call in sender.call_args_list]

    def test_getconfig_failure_exits(self):
        for reply in ({"error": "bad"}, {}):
            with self.assertRaises(SystemExit):
                self.configure(reply)

    def test_matching_config_unchanged(self):
        self.assertEqual([{"command": "getconfig"}], self.configure(self.MATCHING))

    def test_config_crosses_voltage_ranges_atomically(self):
        stale = dict(self.MATCHING, shutdownVoltage=12.8, startupVoltage=13.0)
        commands = self.configure(stale, self.MATCHING)
        self.assertEqual(
            ["getconfig", "setconfig", "getconfig"], [c["command"] for c in commands]
        )
        self.assertEqual(24, commands[1]["shutdownVoltage"])
        self.assertEqual(24.3, commands[1]["startupVoltage"])
        self.assertLess(len(json.dumps(commands[1])), 192)
        with self.assertRaises(SystemExit):
            self.configure(stale, stale)

    def test_setconfig_failure_exits(self):
        stale = dict(self.MATCHING, overrideEnabled=1)
        with self.assertRaises(SystemExit):
            self.configure(stale, self.MATCHING, error="bad")


class LogJsonTestCase(LoggingTestCase):
    """log_json and get_temp"""

    def test_file_log_appends_context(self):
        log_json(self.log, {"soc": 1}, False)
        log_json(self.log, {"soc": 2}, False)
        lines = read_log(self.log)
        self.assertEqual([1, 2], [line["soc"] for line in lines])
        for key in ("timestamp", "utctimestamp", "loadavg", "uptime"):
            self.assertIn(key, lines[0])
        self.assertEqual(42.0, lines[0]["cputempc"])

    def test_directory_log_writes_per_record(self):
        log_json(self.tmp.name, {"soc": 3}, False)
        subdirs = [d for d in os.listdir(self.tmp.name) if d.startswith(os.uname()[1])]
        self.assertEqual(1, len(subdirs))
        files = os.listdir(os.path.join(self.tmp.name, subdirs[0]))
        self.assertEqual(1, len(files))
        self.assertTrue(files[0].startswith("sleepypi."))
        record = read_log(os.path.join(self.tmp.name, subdirs[0], files[0]))
        self.assertEqual(3, record[0]["soc"])

    def test_get_temp_millidegrees(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="51234\n")):
            self.assertEqual(51.234, get_temp())


class ForecastIoTestCase(unittest.TestCase):
    """forecast_request, fetch_forecast and error persistence"""

    def args(self, provider, **kwargs):
        base = {
            "forecast_provider": provider,
            "forecast_url": "",
            "latitude": -40.0,
            "longitude": 120.0,
            "forecast_days": 3,
            "forecast_key": "k",
            "forecast_timeout": 7,
        }
        base.update(kwargs)
        return SimpleNamespace(**base)

    def test_open_meteo_request(self):
        url, headers, body = forecast_request(self.args("open-meteo"))
        self.assertTrue(url.startswith("https://api.open-meteo.com/v1/forecast?"))
        self.assertIn("latitude=-40.0", url)
        self.assertIn("forecast_days=3", url)
        self.assertEqual(({}, None), (headers, body))
        url, _, _ = forecast_request(
            self.args("open-meteo", forecast_url="http://local")
        )
        self.assertTrue(url.startswith("http://local?"))

    def test_metservice_request(self):
        url, headers, body = forecast_request(self.args("metservice"))
        self.assertEqual("https://forecast-v2.metoceanapi.com/point/time", url)
        self.assertEqual("k", headers["x-api-key"])
        payload = json.loads(body)
        self.assertEqual([{"lon": 120.0, "lat": -40.0}], payload["points"])
        self.assertEqual(72, payload["time"]["repeat"])

    def test_unknown_provider(self):
        with self.assertRaises(ValueError):
            forecast_request(self.args("none"))

    def fetch(self, provider):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"daily": {}}'
        with mock.patch.object(
            sleepypid.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            payload = fetch_forecast(self.args(provider))
        request = urlopen.call_args[0][0]
        self.assertEqual(7, urlopen.call_args[1]["timeout"])
        return payload, request

    def test_fetch_get_and_post(self):
        payload, request = self.fetch("open-meteo")
        self.assertEqual({"daily": {}}, payload)
        self.assertEqual("GET", request.get_method())
        _, request = self.fetch("metservice")
        self.assertEqual("POST", request.get_method())

    def test_update_forecast_error_without_cache(self):
        with tempfile.TemporaryDirectory() as test_dir:
            args = SimpleNamespace(
                forecast_cache=os.path.join(test_dir, "sub", "forecast.json"),
                forecast_refresh_hours=6.0,
                forecast_max_age_hours=48.0,
                forecast_provider="metservice",
                latitude=-40.0,
                longitude=120.0,
            )

            def boom(_args):
                raise ValueError("bad payload")

            factor, status = update_forecast(args, now=RTC_NOW, fetcher=boom)
            self.assertEqual(1.0, factor)
            self.assertEqual(-1.0, status["forecast_age_seconds"])
            self.assertEqual(1, status["forecast_errors_metservice"])
            with open(args.forecast_cache, encoding="utf-8") as cache:
                self.assertNotIn("factor", json.loads(cache.read()))

    def test_record_forecast_error_unwritable_cache(self):
        with tempfile.NamedTemporaryFile() as not_a_dir:
            args = SimpleNamespace(
                forecast_cache=os.path.join(not_a_dir.name, "forecast.json"),
                forecast_provider="open-meteo",
            )
            cache = record_forecast_error(args, {"ts": 1, "errors": {"open-meteo": 2}})
        self.assertEqual(3, cache["errors"]["open-meteo"])


class StopLoop(Exception):
    """Raised by the patched sleep to leave the event loop."""


class SnoozeTestCase(LoggingTestCase):
    """Power off only for this transaction and an acknowledged deadline."""

    def setUp(self):
        super().setUp()
        self.args = self.daemon_args("--sleepscript", "/bin/true")
        self.sender = FakeSender(
            {
                "snooze": {
                    "command": "snooze",
                    "duration": 15,
                    "txid": 10,
                    "unixtime": 100,
                    "alarmunixtime": 1000,
                    "error": "",
                },
                "getlastsnooze": {
                    "command": "getlastsnooze",
                    "txid": 10,
                    "lastsnoozeunixtime": 100,
                    "alarmunixtime": 1000,
                    "alarmset": True,
                    "error": "",
                },
                "cancelsnooze": {
                    "command": "cancelsnooze",
                    "txid": 10,
                    "alarmset": False,
                    "error": "",
                },
            }
        )
        self.enterContext(mock.patch.object(sleepypid, "send_command", self.sender))
        self.enterContext(
            mock.patch.object(sleepypid.secrets, "randbelow", return_value=9)
        )
        self.kernel = self.enterContext(
            mock.patch.object(sleepypid, "kernel_rtc_bound", return_value=False)
        )
        self.script = self.enterContext(
            mock.patch.object(sleepypid, "call_script", return_value=0)
        )

    def test_kernel_bound(self):
        self.kernel.return_value = True
        self.assertFalse(sleepypid.snooze(self.args, 15))
        self.assertFalse(self.sender.commands)
        self.script.assert_not_called()

    def test_recover_lost_ack(self):
        self.sender.replies["snooze"] = SerialException()
        self.assertTrue(sleepypid.snooze(self.args, 15))
        self.script.assert_called_once_with("/bin/true")
        self.assertEqual("getlastsnooze", self.sender.commands[-1]["command"])

    def test_invalid_ack_does_not_power_off(self):
        for response in (
            dict(self.sender.replies["snooze"], alarmset=False),
            {"error": "bad"},
            {},
            SerialException(),
            {
                "command": "snooze",
                "duration": 15,
                "txid": 10,
                "unixtime": 100,
                "alarmunixtime": 500,
                "error": "",
            },
        ):
            self.sender.replies["snooze"] = response
            for stale in ({"txid": 9}, {"alarmset": False}, {"alarmunixtime": 500}):
                with mock.patch.dict(self.sender.replies["getlastsnooze"], stale):
                    self.assertFalse(sleepypid.snooze(self.args, 15))
                    self.assertEqual(
                        {"command": "cancelsnooze", "txid": 10},
                        self.sender.commands[-1],
                    )
        self.script.assert_not_called()

    def test_cancel_on_failed_shutdown(self):
        self.script.side_effect = [124, OSError("missing")]
        for _ in range(2):
            self.assertFalse(sleepypid.snooze(self.args, 15))
            self.assertEqual(
                {"command": "cancelsnooze", "txid": 10}, self.sender.commands[-1]
            )

    def test_unconfirmed_cancel(self):
        self.script.return_value = 1
        self.sender.replies["cancelsnooze"] = {"error": "unknown command"}
        with contextlib.redirect_stderr(io.StringIO()) as stream:
            self.assertFalse(sleepypid.snooze(self.args, 15))
        self.assertIn("unconfirmed", stream.getvalue())


class SolarTest(LoggingTestCase):
    """Synthetic UTC hourly forecasts and storage bounds."""

    def site(self, *extra):
        return self.daemon_args(
            "--solar-monitor",
            "--latitude",
            "12.34567",
            "--longitude",
            "0",
            "--solar-load-ratio",
            "8",
            *extra
        )

    @staticmethod
    def weather():
        return {
            "daily": {"shortwave_radiation_sum": [10, 20, 30]},
            "hourly": {
                "time": [3600 * i for i in range(49)],
                "shortwave_radiation": [500] * 49,
            },
        }

    def test_fractional_hour_and_drawdown(self):
        args = self.site()
        flux = {str(3600 * i): 0 for i in range(1, 26)}
        flux["3600"] = 1000
        flux[str(25 * 3600)] = 500
        result = sleepypid.solar_budget(args, flux, 900)
        self.assertEqual(result["solar_output_load_ratio"], 8)
        self.assertEqual(result["solar_peak_sun_hours"], 0.875)
        self.assertEqual(result["solar_balance_load_hours"], -17)
        self.assertEqual(result["solar_storage_load_hours"], 23)
        self.assertEqual(result["solar_break_even_sun_hours"], 3)
        self.assertNotIn("solar_energy_wh", result)
        for missing in (None, -1, True, "0", float("nan")):
            flux["7200"] = missing
            self.assertEqual(
                sleepypid.solar_budget(args, flux, 900), {"solar_forecast_valid": 0}
            )

    def test_tilted_reference(self):
        args = self.site(
            "--panel-tilt", "30", "--panel-azimuth", "0", "--tilted-load-ratio", "6"
        )
        flux = {str(3600 * i): 500 for i in range(1, 25)}
        result = sleepypid.solar_budget(args, flux, 0)
        self.assertEqual(result["solar_output_load_ratio"], 3)
        self.assertEqual(result["solar_break_even_sun_hours"], 4)

    def test_tilted_reference_requires_tilt(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.daemon_args(
                "--solar-monitor",
                "--latitude",
                "0",
                "--longitude",
                "0",
                "--tilted-load-ratio",
                "6",
            )

    def test_nameplate_without_losses_or_load(self):
        args = self.site(
            "--panel-watts", "200", "--battery-volts", "12", "--battery-ah", "35"
        )
        flux = {str(3600 * i): 250 if i <= 6 else 0 for i in range(1, 25)}
        result = sleepypid.solar_budget(args, flux, 0)
        self.assertEqual(result["solar_nameplate_output_watts"], 50)
        self.assertEqual(result["solar_nameplate_energy_wh"], 300)
        self.assertEqual(result["battery_nominal_wh"], 420)
        self.assertNotIn("solar_output_watts", result)
        self.assertNotIn("solar_energy_wh", result)
        self.assertNotIn("battery_usable_wh", result)

    def test_physical_model(self):
        args = self.site(
            "--panel-watts",
            "100",
            "--panel-yield",
            "0.8",
            "--load-watts",
            "10",
            "--panel-tilt",
            "30",
            "--panel-azimuth",
            "90",
            "--tilted-load-ratio",
            "6",
            "--battery-ah",
            "20",
            "--battery-volts",
            "12",
            "--battery-usable",
            "0.75",
        )
        args.solar_load_ratio = 99
        url = forecast_request(args)[0]
        self.assertIn("hourly=global_tilted_irradiance", url)
        self.assertIn("azimuth=-90", url)
        self.assertNotIn("12.34567", url)
        flux = {str(3600 * i): 500 if i <= 6 else 0 for i in range(1, 25)}
        result = sleepypid.solar_budget(args, flux, 0)
        self.assertEqual(result["solar_output_watts"], 40)
        self.assertEqual(result["solar_balance_wh"], 0)
        self.assertEqual(result["solar_energy_wh"], 240)
        self.assertEqual(result["battery_usable_wh"], 180)
        self.assertEqual(result["solar_storage_margin_wh"], 0)

    def test_monitor_cache(self):
        args = self.site()
        fetch = mock.Mock(return_value=self.weather())
        _, status = update_forecast(args, now=3600, fetcher=fetch)
        self.assertEqual(status["_hourly"]["7200"], 500)
        with open(args.forecast_cache, encoding="utf8") as f:
            self.assertNotIn("12.34567", f.read())
        update_forecast(args, now=3601, fetcher=fetch)
        fetch.assert_called_once()
        update_forecast(args, now=3599, fetcher=fetch)
        args.longitude = 5
        update_forecast(args, now=3600, fetcher=fetch)
        self.assertEqual(fetch.call_count, 3)
        bad = self.weather()
        bad["hourly"]["time"][0] = 3600
        _, status = update_forecast(args, now=36000, fetcher=lambda _: bad)
        self.assertIsNone(status["_hourly"])
        bad["daily"] = {}
        _, status = update_forecast(args, now=72000, fetcher=lambda _: bad)
        self.assertEqual(status["forecast_fetch_error"], 1)

    def test_monitor_expiry(self):
        args = self.site("--forecast-max-age-hours", "2")
        state = sleepypid.ForecastState()
        raw = {
            "forecast_age_seconds": 7100,
            "forecast_fetch_error": 1,
            "_hourly": {str(i * 3600): 0 for i in range(50)},
        }
        with mock.patch.object(
            sleepypid, "update_forecast", return_value=(0.2, raw)
        ) as fetch:
            state.poll(args, 10000)
            state.poll(args, 10010)
            self.assertEqual(state.telemetry["forecast_age_seconds"], 7110)
            state.poll(args, 10100)
            fetch.assert_called_once()
        self.assertEqual(state.factor, 1)
        self.assertEqual(state.telemetry["forecast_age_seconds"], -1)
        self.assertEqual(
            [row["solar_forecast_valid"] for row in read_log(self.log)], [1, 1, 0]
        )

    def test_invalid_options(self):
        for extra in (
            ["--latitude", "91"],
            ["--panel-tilt", "5", "--tilted-load-ratio", "6"],
            ["--panel-tilt", "5", "--panel-azimuth", "0", "--tilted-load-ratio", "0"],
            ["--battery-usable", "1.1"],
            ["--solar-load-ratio", "0"],
            ["--forecast-provider", "none"],
            ["--panel-azimuth", "360"],
            ["--panel-tilt", "10", "--panel-azimuth", "0"],
        ):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(
                io.StringIO()
            ):
                self.site(*extra)

    def test_invalid_forecast_clears_old_gauges(self):
        gauge = mock.Mock()
        with mock.patch.dict(
            sleepypid.prometheus_gauges,
            {"solar_output_watts": gauge, "solar_forecast_valid": mock.Mock()},
            clear=True,
        ):
            log_prometheus(True, {"solar_forecast_valid": 0})
            self.assertEqual(str(gauge.set.call_args.args[0]), "nan")

    def test_voltage_clock_correction(self):
        history = [[300, 12], [50, 12], [40, 12], None, [90, 0], [100, 13]]
        self.assertEqual(prune_voltage_history(history, 100, 60), [[50, 12], [100, 13]])


class PredictiveTest(unittest.TestCase):
    def setUp(self):
        self.options = [
            "--predictive",
            "--solar-monitor",
            "--daylight-priority",
            "--latitude",
            "0",
            "--longitude",
            "0",
            "--forecast-days",
            "5",
            "--solar-load-ratio",
            "12",
            "--minsleepmins",
            "15",
            "--maxsleepmins",
            "345",
            "--plan-capacity-hours",
            "120",
            "--plan-reserve",
            "0.5",
            "--plan-standby-fraction",
            "0.85",
            "--plan-yield-factor",
            "0.7",
        ]
        self.args = sleepypid.parse_args(self.options)
        self.now = datetime.datetime(
            2026, 3, 20, tzinfo=datetime.timezone.utc
        ).timestamp()
        self.forecast = sleepypid.ForecastState()
        self.forecast.origin = self.now
        self.forecast.hourly = {str(int(self.now) + 3600 * i): 0 for i in range(1, 97)}

    def plan(self, hour=0, soc=90, voltage=27):
        return sleepypid.scheduled_plan(
            self.args, self.forecast, self.now + 3600 * hour, voltage, soc
        )

    def test_sun_and_reserve(self):
        dark = self.plan()
        self.assertEqual(dark["plan_reason"], 3)
        self.assertEqual(dark["planned_sleep_minutes"], 345)
        self.assertEqual(self.plan(12)["planned_sleep_minutes"], 60)
        self.assertLess(dark["plan_min_pct"], 50)
        for i in range(9, 97):
            if 9 <= i % 24 <= 16:
                self.forecast.hourly[str(int(self.now) + 3600 * i)] = 750
        sunny = self.plan()
        self.assertEqual(sunny["plan_reason"], 2)
        self.assertEqual(sunny["planned_sleep_minutes"], 0)
        self.assertEqual(sunny["plan_awake_hours"], 72)
        self.assertGreater(sunny["plan_extra_hours"], 0)
        self.assertEqual(sunny["plan_solar_24h"], 6)
        self.assertEqual(sunny["plan_soc_12h"], 100)
        self.assertAlmostEqual(sunny["plan_min_pct"], 90 - 8 / 1.2)
        self.assertEqual(self.plan(12, 40)["plan_reason"], 1)
        self.assertEqual(self.plan(0, 51)["plan_reason"], 3)
        self.assertEqual(self.plan(12, 90, self.args.shutdownvoltage)["plan_reason"], 5)

    def test_bounds(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for extra in [
                ["--forecast-days", "3"],
                ["--plan-reserve", "0"],
                ["--plan-yield-factor", "1.1"],
            ]:
                with self.assertRaises(SystemExit):
                    sleepypid.parse_args(self.options + extra)
        self.forecast.origin = self.now - self.args.forecast_max_age_hours * 3600
        self.assertEqual(self.plan()["plan_reason"], 0)
        self.forecast.origin = self.now
        self.forecast.hourly.pop(str(int(self.now) + 72 * 3600))
        self.assertEqual(self.plan()["plan_valid"], 0)
        self.assertEqual(self.plan(12)["planned_sleep_minutes"], 0)
        self.forecast.hourly = None
        self.assertEqual(self.plan()["planned_sleep_minutes"], 345)

    def test_partial_hours(self):
        self.forecast.hourly[str(int(self.now) + 3600)] = 600
        self.assertAlmostEqual(self.plan(0.875)["plan_solar_24h"], 0.075)
        self.forecast.hourly[str(int(self.now) + 3600)] = float("nan")
        self.assertEqual(self.plan()["plan_valid"], 0)


class LoopTestCase(LoggingTestCase):
    """loop and main"""

    def sensors(self, volts):
        return {
            "command": "sensors",
            "error": "",
            sleepypid.MEAN_V: volts,
            sleepypid.MEAN_C: 300,
        }

    def run_loop(self, args, sender, iterations, **patches):
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= iterations:
                raise StopLoop

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sleepypid, "send_command", sender))
            stack.enter_context(mock.patch.object(sleepypid.time, "sleep", sleep))
            mocks = {
                name: stack.enter_context(mock.patch.object(sleepypid, name, **kw))
                for name, kw in patches.items()
            }
            try:
                loop(args)
            except StopLoop:
                pass
        return sleeps, mocks

    def test_invalid_sample_cannot_schedule_sleep(self):
        args = self.daemon_args(
            "--no-rtc-sync", "--window_samples", "2", "--sleepscript", "/bin/true"
        )
        for invalid in (
            {"meanValid": False},
            {"powerState": False},
            {sleepypid.MEAN_V: 0},
            {"command": "getconfig"},
        ):
            sender = FakeSender({"sensors": {**self.sensors(12), **invalid}})
            self.run_loop(args, sender, 2)
            self.assertEqual([c["command"] for c in sender.commands], ["sensors"] * 2)

    def test_daylight_policy(self):
        args = self.daemon_args(
            "--daylight-priority",
            "--latitude",
            "0",
            "--longitude",
            "0",
            "--window_samples",
            "2",
            "--no-rtc-sync",
            "--sleepscript",
            "/bin/true",
        )
        sender = FakeSender({"sensors": self.sensors(14)})
        noon = datetime.datetime(
            2026, 3, 20, 12, tzinfo=datetime.timezone.utc
        ).timestamp()
        with mock.patch.object(sleepypid.time, "time", return_value=noon):
            _, mocks = self.run_loop(args, sender, 2, snooze={"return_value": False})
            mocks["snooze"].assert_not_called()
            self.assertEqual(read_log(self.log)[-1]["duty"], 100)
        with mock.patch.object(sleepypid.time, "time", return_value=noon + 9 * 3600):
            _, mocks = self.run_loop(args, sender, 2, snooze={"return_value": False})
            mocks["snooze"].assert_called_once_with(args, args.maxsleepmins)
        with mock.patch.object(sleepypid.time, "time", return_value=noon):
            low = FakeSender({"sensors": self.sensors(args.shutdownvoltage)})
            _, mocks = self.run_loop(args, low, 2, snooze={"return_value": False})
            mocks["snooze"].assert_called_once_with(args, args.minsleepmins)
        args.sleepscript = ""
        with mock.patch.object(sleepypid.time, "time", return_value=noon + 9 * 3600):
            _, mocks = self.run_loop(args, sender, 2, snooze={"return_value": False})
            mocks["snooze"].assert_not_called()
            self.assertEqual(
                read_log(self.log)[-1]["planned_sleep_minutes"], args.maxsleepmins
            )

    def test_sunrise_cap(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.daemon_args("--daylight-priority")
        args = self.daemon_args(
            "--daylight-priority", "--latitude", "0", "--longitude", "175"
        )
        day = 20000
        rise, setting = sleepypid.daylight_bounds(day, 0, 175)
        self.assertAlmostEqual((setting - rise) / 3600, 12, delta=0.2)
        self.assertLess(rise, day * 86400)
        self.assertEqual(sleepypid.night_sleep_minutes(args, rise - 3600), 45)
        self.assertEqual(sleepypid.night_sleep_minutes(args, rise - 1500), 0)
        self.assertEqual(sleepypid.night_sleep_minutes(args, setting + 60), 345)

    def test_monitor_only(self):
        args = self.daemon_args(
            "--no-rtc-sync",
            "--window_samples",
            "2",
            "--power-history",
            "--solar-monitor",
            "--latitude",
            "0",
            "--longitude",
            "0",
            "--solar-load-ratio",
            "4",
        )
        sender = FakeSender({"sensors": self.sensors(14)})
        _, mocks = self.run_loop(
            args,
            sender,
            3,
            history_metrics={"return_value": {"history_ok": 1}},
            update_forecast={"return_value": (0.0, {"forecast_age_seconds": 0})},
        )
        mocks["history_metrics"].assert_called_once()
        mocks["update_forecast"].assert_called_once()
        self.assertEqual(read_log(self.log)[-1]["duty"], 100)

    def test_low_battery_snoozes_and_exits(self):
        args = self.daemon_args(
            "--no-rtc-sync",
            "--window_samples",
            "2",
            "--sleepscript",
            "/bin/true",
            "--maxsleepmins",
            "120",
        )
        sender = FakeSender(
            {
                "sensors": self.sensors(12.0),
                "snooze": {
                    "command": "snooze",
                    "duration": 120,
                    "txid": 23,
                    "unixtime": 100,
                    "alarmunixtime": 7300,
                    "error": "",
                },
            }
        )
        with mock.patch.object(
            sleepypid, "call_script", return_value=0
        ) as script, mock.patch.object(
            sleepypid.secrets, "randbelow", return_value=22
        ), mock.patch.object(
            sleepypid, "kernel_rtc_bound", return_value=False
        ):
            with self.assertRaises(SystemExit) as exited:
                self.run_loop(args, sender, 10)
        self.assertEqual(0, exited.exception.code)
        self.assertEqual(
            {"command": "snooze", "duration": 120, "txid": 23}, sender.commands[-1]
        )
        script.assert_called_once_with("/bin/true")
        window = [line for line in read_log(self.log) if "soc" in line][-1]
        self.assertEqual(0, window["soc"])
        with open(args.voltage_history, encoding="utf-8") as history:
            self.assertEqual(2, len(json.loads(history.read())))

    def test_full_battery_stays_awake_with_forecast(self):
        args = self.daemon_args(
            "--no-rtc-sync",
            "--window_samples",
            "2",
            "--sleepscript",
            "/bin/true",
            "--forecast-duty-scale",
            "0.5",
        )
        sender = FakeSender({"sensors": self.sensors(14.0)})
        sleeps, mocks = self.run_loop(
            args,
            sender,
            4,
            update_forecast={"return_value": (1.0, {"forecast_fetch_ok": 1})},
        )
        self.assertEqual([args.polltime] * 4, sleeps)
        self.assertEqual(1, mocks["update_forecast"].call_count)
        self.assertEqual(["sensors"] * 4, [c["command"] for c in sender.commands])
        windows = [line for line in read_log(self.log) if "soc" in line]
        self.assertEqual(3, len(windows))
        self.assertEqual(1, windows[-1]["forecast_fetch_ok"])

    def test_serial_errors_keep_polling(self):
        args = self.daemon_args("--no-rtc-sync")
        sender = FakeSender({"sensors": SerialException()})
        sleeps, _ = self.run_loop(args, sender, 3)
        self.assertEqual(3, len(sleeps))

    def test_rtc_synced_at_start_and_each_interval(self):
        args = self.daemon_args("--rtc-sync-interval-mins", "0")
        sender = FakeSender({"sensors": ({"response": {}}, None)})
        _, mocks = self.run_loop(args, sender, 3, sync_rtc={"return_value": {}})
        self.assertEqual(4, mocks["sync_rtc"].call_count)
        args = self.daemon_args()
        _, mocks = self.run_loop(args, sender, 3, sync_rtc={"return_value": {}})
        self.assertEqual(1, mocks["sync_rtc"].call_count)

    def test_rtc_sync_failure_does_not_stop_loop(self):
        args = self.daemon_args("--rtc-sync-interval-mins", "0")
        sender = FakeSender({"sensors": ({"response": {}}, None)})
        with contextlib.redirect_stderr(io.StringIO()):
            sleeps, _ = self.run_loop(
                args, sender, 2, sync_rtc={"side_effect": KeyError("unixtime")}
            )
        self.assertEqual(2, len(sleeps))

    def test_main(self):
        argv = ["--log", self.log, "--startscript", "/bin/true"]
        original_prefix = sleepypid.prometheus_prefix
        self.addCleanup(setattr, sleepypid, "prometheus_prefix", original_prefix)
        with contextlib.ExitStack() as stack:
            mocks = {
                name: stack.enter_context(mock.patch.object(sleepypid, name))
                for name in (
                    "start_http_server",
                    "call_script",
                    "configure_sleepypi",
                    "loop",
                )
            }
            main(argv + ["--prometheus-prefix", "test_", "--prometheus-port", "9999"])
            mocks["start_http_server"].assert_called_once_with(9999)
            self.assertEqual("test_", sleepypid.prometheus_prefix)
            mocks["call_script"].assert_called_once_with("/bin/true")
            mocks["configure_sleepypi"].assert_called_once()
            self.assertEqual(self.log, mocks["loop"].call_args[0][0].log)
            main(["--log", self.log, "--no-prometheus"])
            mocks["start_http_server"].assert_called_once()
            mocks["call_script"].assert_called_once()
            self.assertEqual(2, mocks["loop"].call_count)

    def test_parse_args_rejects_inconsistent(self):
        for argv in (
            ["--deepsleepvoltage", "13", "--shutdownvoltage", "12"],
            ["--battery-chemistry", "lifepo4"],
            ["--winter-duty-scale", "0.5"],
            ["--forecast-duty-scale", "0.5", "--forecast-provider", "metservice"],
            ["--forecast-duty-scale", "2"],
        ):
            with self.assertRaises(AssertionError, msg=argv):
                parse_args(argv)


class HistoryTest(unittest.TestCase):
    """Read retained records without applying them to the live policy."""

    def setUp(self):
        self.events = [
            {"seq": 4, "kind": "on", "unixtime": 0, "seconds": 9000},
            {"seq": 3, "kind": "off", "unixtime": 300, "seconds": 3000},
            {"seq": 2, "kind": "on", "unixtime": 0, "seconds": 50},
            {"seq": 1, "kind": "boot", "unixtime": 0, "seconds": 0},
        ]
        self.voltages = [
            {
                "offsetSeconds": 7200,
                "samples": 2,
                "minMv": 12000,
                "meanMv": 13000,
                "maxMv": 14000,
            },
            {"offsetSeconds": 3600, "samples": 0, "minMv": 0, "meanMv": 0, "maxMv": 0},
            {
                "offsetSeconds": 0,
                "samples": 3,
                "minMv": 11000,
                "meanMv": 12000,
                "maxMv": 13000,
            },
        ]

    def read(self, reset=False):
        def sender(command, _args):
            index = command["index"]
            if command["command"] == "gethistory":
                events = (
                    self.events[2:] if reset and send.call_count > 4 else self.events
                )
                record = dict(events[index], count=len(events))
            else:
                record = dict(self.voltages[index], count=len(self.voltages))
                record.setdefault("seq", 3)
            return {"response": {**record, **command}}, ""

        with mock.patch.object(sleepypid, "send_command", side_effect=sender) as send:
            return sleepypid.history_metrics(None)

    def test_power_cycle(self):
        result = self.read()
        self.assertEqual(result["last_cycle_duty"], 0.25)
        self.assertEqual(result["last_off_seconds"], 9000)
        self.assertEqual(result["last_power_on_unixtime"], 0)
        self.assertEqual(result["off_voltage_samples"], 5)
        self.assertEqual(result["off_voltage_min_volts"], 11)
        self.assertEqual(result["off_voltage_max_volts"], 14)
        self.assertEqual(result["off_voltage_mean_volts"], 12.4)

    def test_first_boot(self):
        self.events = self.events[2:]
        result = self.read()
        self.assertEqual(result["history_seq"], 2)
        self.assertNotIn("last_off_seconds", result)

    def test_inconsistent_snapshots(self):
        self.assertFalse(self.read(reset=True)["history_ok"])
        self.voltages[1]["seq"] = 1
        self.assertFalse(self.read()["off_voltage_ok"])
        self.events[1]["seq"] = 2
        self.assertFalse(self.read()["history_ok"])
        self.events[1]["seq"] = None
        self.assertFalse(self.read()["history_ok"])

    def test_empty_voltage(self):
        for record in self.voltages:
            record["samples"] = 0
        self.assertFalse(self.read()["off_voltage_ok"])

    def test_unsupported_or_bad_history(self):
        for reply in (
            SerialException(),
            {"error": "unknown"},
            {"command": "gethistory", "index": 0, "count": 17, "error": ""},
        ):
            sender = FakeSender({"gethistory": reply})
            with mock.patch.object(sleepypid, "send_command", sender):
                self.assertFalse(sleepypid.history_metrics(None)["history_ok"])
            self.assertEqual(len(sender.commands), 1)


if __name__ == "__main__":
    unittest.main()
