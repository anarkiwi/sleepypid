"""Exercise CSV parsing and grid alignment across UTC offsets."""

import numpy as np
import pytest

from planner.inputs import load_csv


def _file(tmp_path, rows, header="timestamp,pack_v,fronius_w"):
    path = tmp_path / "observations.csv"
    path.write_text(f"{header}\n{rows}\n", encoding="utf-8")
    return path


def test_gaps_and_offsets(tmp_path):
    """Repeated local times with distinct offsets are distinct instants."""
    path = _file(
        tmp_path,
        "1970-01-01T01:00:05+01:00,12,0,\n"
        "1970-01-01T01:00:05+00:00,,200,400\n"
        "1970-01-01T01:30:05Z,13,,0",
        "timestamp,pack_v,fronius_w,plane_w_m2",
    )
    times, volts, power, plane = load_csv(path, 1800)
    assert times.dtype == np.int64
    np.testing.assert_array_equal(times, [5, 1805, 3605, 5405])
    np.testing.assert_equal(volts, [12, np.nan, np.nan, 13])
    np.testing.assert_equal(power, [0, np.nan, 200, np.nan])
    np.testing.assert_equal(plane, [np.nan, np.nan, 400, 0])


def test_optional_plane(tmp_path):
    """A single observation still has four one-dimensional arrays."""
    path = _file(tmp_path, "0,1970-01-01T00:00Z,12.5", "fronius_w,timestamp,pack_v")
    times, volts, power, plane = load_csv(path, np.int64(60))
    np.testing.assert_equal(times, [0])
    for actual, expected in zip((volts, power, plane), (12.5, 0, np.nan)):
        assert actual.dtype == np.float64
        np.testing.assert_equal(actual, [expected])


@pytest.mark.parametrize("step", [0, -1, 0.5, True, "60", None])
def test_invalid_step(tmp_path, step):
    """Reject steps that cannot define a positive integer grid."""
    with pytest.raises(ValueError, match="step_seconds"):
        load_csv(_file(tmp_path, "1970-01-01T00:00Z,12,0"), step)


@pytest.mark.parametrize(
    "stamp",
    ["00:00:00Z", "00:01:00Z", "00:01:30Z", "00:02:00", "00:02:00.5Z"],
)
def test_bad_time(tmp_path, stamp):
    """Reject backwards, duplicate, off-grid, naive and fractional timestamps."""
    rows = f"1970-01-01T00:01:00Z,12,0\n1970-01-01T{stamp},12,0"
    with pytest.raises(ValueError):
        load_csv(_file(tmp_path, rows), 60)


@pytest.mark.parametrize(
    "fields", ["-1,0", "12,nan", "12,inf", "12,bad", "12", "12,0,3"]
)
def test_bad_fields(tmp_path, fields):
    """Explicit invalid values and ragged rows must not become gaps."""
    with pytest.raises(ValueError):
        load_csv(_file(tmp_path, f"1970-01-01T00:00:00Z,{fields}"), 60)


@pytest.mark.parametrize(
    "header", ["timestamp,pack_v", "timestamp,pack_v,fronius_w,pack_v"]
)
def test_bad_header(tmp_path, header):
    """Require every named input exactly once."""
    with pytest.raises(ValueError, match="columns"):
        load_csv(_file(tmp_path, "", header), 60)


def test_empty(tmp_path):
    """At least one timestamp is required to anchor the grid."""
    with pytest.raises(ValueError, match="no observations"):
        load_csv(_file(tmp_path, ""), 60)
