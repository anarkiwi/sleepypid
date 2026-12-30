"""Offline solar calibration and daylight priority replay."""

import argparse
from dataclasses import asdict
from functools import lru_cache, partial
import json
from pathlib import Path

import numpy as np
from tqdm import tqdm
import sleepypid
from planner.reserve import fractions, solve, assumptions
from planner.inputs import load_csv, timestamp
from planner.model import drawdown, fit, integrals, intervals


def settings(path):
    """Use daemon defaults and validate the proposed monitor-only configuration."""
    args = sleepypid.parse_args(["--daylight-priority", "--argjson", str(path)])
    if (
        not args.daylight_priority
        or args.sleepscript
        or args.window_samples < 2
        or args.polltime <= 0
    ):
        raise ValueError(
            "need monitor-only daylight settings and a valid polling window"
        )
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    args.reserve = config.get("reserve")
    return args


def decisions(args):
    """Share solar decisions across replays of the same site."""

    @lru_cache(maxsize=262144)
    def lookup(now):
        duration = sleepypid.night_sleep_minutes(args, now) * 60
        if not duration:
            return 0, None, False
        day = int((now + args.longitude * 240) // 86400)
        sunrise, _ = sleepypid.daylight_bounds(day, args.latitude, args.longitude)
        return duration, day - int(now < sunrise), now >= sunrise

    return lookup


def schedule(times, args, step, delay=None, lookup=None):
    """Integrate planned rail-off seconds in each observation bin."""
    lookup = lookup or decisions(args)
    window = args.window_samples * args.polltime
    start, end = int(times[0]), int(times[-1]) + step
    now = start + window
    edges = []
    while now < end:
        duration, night, evening = lookup(now)
        if (
            duration
            and delay
            and (evening or delay.night == night)
            and delay.defer(now, night)
        ):
            duration = 0
        if duration > 2 * sleepypid.SHUTDOWN_TIMEOUT:
            edges.extend([now + 2 * sleepypid.SHUTDOWN_TIMEOUT, now + duration])
            if delay:
                delay.record(edges[-2:])
        now += duration + window
    return fractions(edges, np.r_[times, end])


def validation(ac, plane, left, right):
    """Train on the first half and report withheld energy errors as fractions."""
    split = len(left) // 2
    if split < 2:
        raise ValueError("need at least four recovery intervals for validation")
    stop = right[split - 1] + 1
    model = fit(ac[:stop], plane[:stop], left[:split], right[:split])
    lo, hi = left[split:], right[split:]
    checks = {"combined": model.predict(ac, plane), "fronius": ac * model.ac_scale}
    if model.plane_ratio:
        checks["plane"] = plane * model.plane_ratio / 1000
    errors = {
        name: abs(integrals(power, lo, hi) / (hi - lo) - 1)
        for name, power in checks.items()
    }
    if not np.isfinite(errors["combined"]).any():
        raise ValueError("no complete validation intervals")
    common = np.logical_and.reduce([np.isfinite(error) for error in errors.values()])
    result = {}
    for name, error in errors.items():
        valid = error[np.isfinite(error)]
        if valid.size:
            result[name] = {
                "cycles": len(valid),
                "mean_absolute_fraction": float(valid.mean()),
            }
            if common.any():
                result[name].update(
                    matched_cycles=int(common.sum()),
                    matched_mean_absolute_fraction=float(error[common].mean()),
                )
    return result


def evaluate(samples, args, marker, step, curve=None):
    """Fit the available inputs and compare storage for the same observed weather."""
    times, volts, ac, plane = samples
    days = (times + args.longitude * 240) // 86400
    left, right = intervals(volts, days, marker)
    checks = validation(ac, plane, left, right)
    model = fit(ac, plane, left, right)
    output = model.predict(ac, plane)
    extra = {}
    if getattr(args, "reserve", None) is not None:
        spec, extra["inferred_awake_watts"] = assumptions(args, model.plane_ratio)
        off, extra["reserve"] = solve(
            times,
            output,
            step,
            spec,
            args.polltime * args.window_samples,
            partial(schedule, times, args, step, lookup=decisions(args)),
        )
    else:
        off = schedule(times, args, step)
        off[~np.isfinite(output)] = np.nan
    if curve:
        np.savetxt(
            curve,
            np.column_stack((times, output, off)),
            fmt=["%d", "%.7f", "%.7f"],
            delimiter=",",
            header="unix_seconds,solar_to_awake_load,scheduled_off_fraction",
            comments="",
        )
    return {
        **extra,
        "calibration": asdict(model),
        "holdout": checks,
        **energy(output, off, step),
    }


def energy(output, off, step):
    """Report storage extrema under unknown residual standby demand."""
    hours = step / 3600
    active = np.isfinite(output)
    if not active.any():
        raise ValueError("no solar coverage")
    off = off[active]
    output = output[active]
    result = {
        "covered_hours": float(active.sum() * hours),
        "uncovered_hours": float((~active).sum() * hours),
        "scheduled_off_hours": float(off.sum() * hours),
        "scheduled_off_fraction": float(off.mean()),
        "always_on_storage_load_hours": drawdown((output - 1) * hours),
        "zero_off_load_storage_load_hours": drawdown((output - 1 + off) * hours),
    }
    return result


def main():
    """Write an analysis report and a separate daemon argument overlay."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("--marker", required=True, type=float)
    parser.add_argument("--step", required=True, type=int)
    parser.add_argument(
        "--curve", type=Path, help="output reconstructed solar and sleep series"
    )
    parser.add_argument(
        "--calibrate-from",
        type=timestamp,
        help="earliest battery timestamp with current hardware and load",
    )
    options = parser.parse_args()
    if not np.isfinite(options.marker) or options.marker <= 0:
        parser.error("marker must be positive and finite")
    with tqdm(total=3, unit="stage") as progress:
        args = settings(options.config)
        progress.update()
        samples = load_csv(options.observations, options.step)
        progress.update()
        if options.calibrate_from is not None:
            samples[1][samples[0] < options.calibrate_from] = np.nan
        result = evaluate(samples, args, options.marker, options.step, options.curve)
        progress.update()
    overlay = {
        k: getattr(args, k)
        for k in (
            "daylight_priority",
            "sleepscript",
            "wake_lead_mins",
            "minsleepmins",
            "maxsleepmins",
            "polltime",
            "window_samples",
        )
    }
    ratio = result["calibration"]["plane_ratio"]
    if ratio:
        overlay["tilted_load_ratio" if args.panel_tilt else "solar_load_ratio"] = ratio
    print(json.dumps({**result, "settings": overlay}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
