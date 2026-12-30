"""Regression cases for the offline recovery and scheduling model."""

import json
import sys

import numpy as np
import pytest

from planner.model import drawdown, fit, integrals, intervals
from planner.replay import energy, main, schedule, settings, validation


def test_missing():
    """A missing reading splits both recovery and storage accounting."""
    power = np.array([1.0, 2.0, np.nan, 4.0, 3.0])
    left, right = np.array([0, 1, 2, 3]), np.array([1, 3, 4, 4])
    np.testing.assert_equal(integrals(power, left, right), [1.5, np.nan, np.nan, 3.5])
    assert drawdown(np.array([-1, 1, -3, np.nan, -2])) == 3
    with pytest.raises(ValueError):
        drawdown(np.array([np.nan]))
    lo, hi = intervals(power, np.arange(5), 1)
    np.testing.assert_equal(lo, [0, 3])
    np.testing.assert_equal(hi, [1, 4])


def test_blackout_stress():
    """Report the effect of treating missing production as darkness separately."""
    report = energy(np.array([0.0, np.nan, 0.0]), np.array([0.0, 1.0, 0.0]), 3600)
    assert report["uncovered_hours"] == 1
    assert report["always_on_storage_load_hours"] == 1
    assert report["dark_gap_always_on_load_hours"] == 3
    assert report["dark_gap_zero_off_load_hours"] == 2


def test_blend():
    """Complementary errors cancel on two independent recovery periods."""
    ac = np.array([1.0, 1.0, 3.0, 3.0])
    plane = np.array([300.0, 300.0, 100.0, 100.0])
    lo, hi = np.array([0, 2]), np.array([1, 3])
    model = fit(ac, plane, lo, hi)
    assert model.ac_weight == pytest.approx(0.5)
    assert model.plane_ratio == pytest.approx(5)
    np.testing.assert_allclose(model.predict(ac, plane), np.ones(4))
    np.testing.assert_allclose(
        model.predict(
            np.array([2.0, np.nan, np.nan]), np.array([np.nan, 100.0, np.nan])
        ),
        [1, 0.5, np.nan],
    )
    with pytest.raises(ValueError):
        fit(ac, plane, lo[:1], hi[:1])


def test_one_source():
    """No implicit zero production when the only trained sensor goes missing."""
    ac = np.ones(8)
    plane = np.full(8, np.nan)
    lo = np.arange(0, 8, 2)
    model = fit(ac, plane, lo, lo + 1)
    assert model.ac_weight == 1
    assert np.isnan(model.predict(np.array([np.nan]), np.ones(1))[0])
    assert validation(ac, plane, lo, lo + 1)["combined"]["cycles"] == 2
    with pytest.raises(ValueError):
        validation(ac, plane, lo[:3], lo[:3] + 1)
    ac[4:] = np.nan
    with pytest.raises(ValueError):
        validation(ac, plane, lo, lo + 1)


def test_schedule(tmp_path):
    """A pre-deployment weather year still has overnight savings."""
    path = tmp_path / "settings.json"
    path.write_text('{"latitude":0,"longitude":0}', encoding="utf-8")
    args = settings(path)
    times = np.arange(0, 86400, 60)
    off = schedule(times, args, 60)
    assert not off[6 * 60 : 18 * 60].any()
    assert 9 * 60 < off.sum() < 12 * 60
    assert not schedule(times[600:660], args, 60).any()
    path.write_text(
        '{"latitude":0,"longitude":0,"sleepscript":"blocked"}', encoding="utf-8"
    )
    with pytest.raises(ValueError):
        settings(path)


def test_command(tmp_path, monkeypatch, capsys):
    """Only post-change battery readings enter calibration."""
    config = tmp_path / "args.json"
    config.write_text('{"latitude":0,"longitude":0}', encoding="utf-8")
    path = tmp_path / "data.csv"
    path.write_text(
        "timestamp,fronius_w,pack_v,plane_w_m2\n"
        + "".join(f"2025-01-{n:02}T12:00:00Z,200,14,500\n" for n in range(1, 9)),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "planner",
            str(path),
            str(config),
            "--marker",
            "14",
            "--step",
            "86400",
            "--calibrate-from",
            "2025-01-03T00:00:00Z",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["calibration"]["cycles"] == 5
    assert result["settings"]["solar_load_ratio"] == 2
    assert result["settings"]["daylight_priority"]
