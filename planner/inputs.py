"""Load offset-aware solar observations on a regular UTC grid."""

import csv
from datetime import datetime
from math import isfinite
from numbers import Integral

import numpy as np


def _reading(text):
    """Return NaN only for a missing field."""
    if not text.strip():
        return np.nan
    number = float(text)
    if not isfinite(number) or number < 0:
        raise ValueError(f"expected a finite nonnegative measurement, got {text!r}")
    return number


def timestamp(text):
    """Require seconds that can be represented exactly on the Unix grid."""
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None or stamp.microsecond or stamp.utcoffset().microseconds:
        raise ValueError("timestamps require a UTC offset and whole seconds")
    return int(stamp.timestamp())


def load_csv(path, step_seconds):
    """Return Unix seconds, pack V, AC W and optional plane W/m² with NaN gaps."""
    if (
        isinstance(step_seconds, bool)
        or not isinstance(step_seconds, Integral)
        or not 0 < step_seconds <= np.iinfo(np.int64).max
    ):
        raise ValueError("step_seconds must be a positive integer")
    step = int(step_seconds)
    times, readings = [], []
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        names = rows.fieldnames or []
        if len(set(names)) != len(names) or not {
            "timestamp",
            "pack_v",
            "fronius_w",
        }.issubset(names):
            raise ValueError("expected unique timestamp, pack_v and fronius_w columns")
        for row in rows:
            if None in row or None in row.values():
                raise ValueError(f"wrong number of fields at line {rows.line_num}")
            stamp = timestamp(row["timestamp"])
            if times and (stamp <= times[-1] or (stamp - times[-1]) % step):
                raise ValueError(
                    f"timestamps must increase on the grid at line {rows.line_num}"
                )
            times.append(stamp)
            readings.append(
                (
                    _reading(row["pack_v"]),
                    _reading(row["fronius_w"]),
                    _reading(row.get("plane_w_m2", "")),
                )
            )
    if not times:
        raise ValueError("no observations")
    indices = (np.asarray(times, dtype=np.int64) - times[0]) // step
    grid = np.arange(indices[-1] + 1, dtype=np.int64) * step + times[0]
    values = np.full((3, grid.size), np.nan)
    values[:, indices] = np.asarray(readings).T
    return grid, *values
