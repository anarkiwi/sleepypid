"""Check feasibility, energy conservation and causal evening control."""

from functools import partial
import json

import numpy as np
import pytest

from planner.replay import schedule, settings, evaluate
from planner.reserve import Evening, Reserve, solve, assumptions


def site(tmp_path, minimum):
    """Equatorial site with hourly decisions and a ten-hour usable pack."""
    path = tmp_path / "site.json"
    path.write_text(
        json.dumps(
            dict(
                latitude=0,
                longitude=0,
                polltime=60,
                window_samples=60,
                reserve=dict(
                    usable_wh=100,
                    awake_watts=10,
                    standby_watts=1,
                    minimum_fraction=minimum,
                ),
            )
        ),
        encoding="utf-8",
    )
    return settings(path)


def test_optimal(tmp_path):
    """A tighter reserve limits evening service without using future sunshine."""
    times = np.arange(0, 4 * 86400, 900)
    power = np.where((times % 86400 >= 6 * 3600) & (times % 86400 < 18 * 3600), 2, 0)
    hours = []
    for minimum in (0, 0.5, 1):
        args = site(tmp_path, minimum)
        off, result = solve(
            times,
            power,
            900,
            Reserve(**args.reserve),
            3600,
            partial(schedule, times, args, 900),
        )
        balance = np.cumsum((power - 1 + off * 0.9) * 2.5)
        loss = max(max(0, *balance[: i + 1]) - v for i, v in enumerate(balance))
        assert result["peak_drawdown_wh"] == pytest.approx(loss)
        assert result["feasible"] == (minimum != 1)
        if minimum == 1:
            assert result["evening_cap_minutes"] is None
        else:
            assert loss <= 100 * (1 - minimum)
        hours.append(result["awake_hours"])
    assert hours[0] > hours[1] > hours[2]


def test_missing_and_standby(tmp_path):
    """Masked samples are unscored and standby counts against the limit."""
    args = site(tmp_path, 0.5)
    times = np.arange(0, 86400, 900)
    args.reserve["standby_watts"] = 10
    power = np.zeros(len(times))
    power[::2] = np.nan
    off, report = solve(
        times,
        power,
        900,
        Reserve(**args.reserve),
        3600,
        partial(schedule, times, args, 900),
    )
    assert np.isnan(off[::2]).all()
    assert report["masked_hours"] == 12
    with pytest.raises(ValueError, match="no solar"):
        solve(times, power * np.nan, 900, Reserve(**args.reserve), 3600, None)
    assert not report["feasible"]
    assert report["peak_drawdown_wh"] == 120
    with pytest.raises(ValueError):
        solve(
            times,
            np.ones(len(times)),
            7200,
            Reserve(**args.reserve),
            3600,
            partial(schedule, times, args, 900),
        )


def test_taper():
    """Five hours already drawn from a ten-hour budget halve a four-window cap."""
    policy = Evening(np.arange(12) * 3600, np.full(11, -1.0), 1, 10, 4)
    policy.record([3600, 7200])
    assert policy.defer(21600, 0)
    assert policy.defer(25200, 0)
    assert not policy.defer(28800, 0)
    assert not policy.defer(39600, 1)


def test_report(tmp_path):
    """An abundant resource permits continuous service and no rail cuts."""
    args = site(tmp_path, 0.5)
    times = np.arange(0, 8 * 86400, 900) + 43200
    full = np.ones(len(times))
    result = evaluate((times, full, full, full), args, 1, 900)
    assert result["reserve"]["feasible"]
    assert result["reserve"]["awake_hours"] == 8 * 24
    assert result["scheduled_off_hours"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        (0, 1, 0),
        (1, 0, 0),
        (1, 2, 3),
        (1, 2, -1),
        (1, 2, 0, 1.1),
        (1, np.nan, 0),
        (True, 2, 0),
    ],
)
def test_invalid(bad):
    """Reject nonphysical or unbounded assumptions."""
    with pytest.raises(ValueError):
        Reserve(*bad)


def test_recovery_load(tmp_path):
    """Apply panel losses once and allow an independent load measurement."""
    args = site(tmp_path, 0.5)
    del args.reserve["awake_watts"]
    with pytest.raises(ValueError, match="provide"):
        assumptions(args, 0)
    args.panel_watts = 420
    args.panel_yield = 0.8
    spec, estimate = assumptions(args, 14)
    assert spec.awake_watts == estimate == 24
    args.reserve["awake_watts"] = 25
    assert assumptions(args, 14)[0].awake_watts == 25
    args.panel_yield = 2
    with pytest.raises(ValueError, match="yield"):
        assumptions(args, 14)
