"""Fit production in hours of awake demand using matched battery recoveries."""

from dataclasses import dataclass

import numpy as np


def intervals(volts, days, marker):
    """Last marker each solar day to first subsequent day's marker."""
    high = np.flatnonzero(volts >= marker)
    edges = np.flatnonzero(np.diff(days[high]))
    left, right = high[edges], high[edges + 1]
    missing = np.cumsum(~np.isfinite(volts) | (volts <= 0))
    keep = missing[left] == missing[right]
    return left[keep], right[keep]


def integrals(power, left, right):
    """Trapezoidal interval totals in sample units, excluding incomplete spans."""
    missing = np.cumsum(~np.isfinite(power))
    clean = np.nan_to_num(power)
    total = np.r_[0.0, np.cumsum((clean[1:] + clean[:-1]) / 2)]
    ok = (missing[left] == missing[right]) & np.isfinite(power[left])
    return np.where(ok, total[right] - total[left], np.nan)


@dataclass(frozen=True)
class Calibration:
    """Independent scales with a convex blend where both inputs exist."""

    ac_scale: float
    plane_ratio: float
    ac_weight: float
    cycles: int

    def predict(self, ac, plane):
        """Use one source alone during gaps in the other."""
        first = ac * self.ac_scale
        if not self.plane_ratio:
            return first
        second = plane * self.plane_ratio / 1000
        return np.where(
            np.isnan(first),
            second,
            np.where(
                np.isnan(second),
                first,
                self.ac_weight * first + (1 - self.ac_weight) * second,
            ),
        )


def fit(ac, plane, left, right):
    """Fit scales on complete intervals and blend by least squares with fallback."""
    target = right - left
    first = integrals(ac, left, right)
    second = integrals(plane / 1000, left, right)
    use_ac, use_plane = first > 0, second > 0
    if use_ac.sum() < 2:
        raise ValueError("need at least two complete Fronius recovery intervals")
    ac_scale = target[use_ac].sum() / first[use_ac].sum()
    if use_plane.sum() < 2:
        return Calibration(ac_scale, 0.0, 1.0, int(use_ac.sum()))
    plane_ratio = target[use_plane].sum() / second[use_plane].sum()
    weight, count = _blend(ac * ac_scale, plane * plane_ratio / 1000, left, right)
    return Calibration(ac_scale, plane_ratio, weight, count)


def _blend(x, y, left, right):
    """Constrain the least squares solution to physical source weights."""
    target = right - left
    base = integrals(np.where(np.isnan(y), x, y), left, right)
    alternate = integrals(np.where(np.isnan(x), y, x), left, right)
    usable = (base > 0) & (alternate > 0)
    delta = (alternate - base)[usable]
    error = (target - base)[usable]
    norm = delta @ delta
    weight = np.clip((delta @ error) / norm, 0, 1) if norm else 0.5
    return float(weight), int(usable.sum())


def drawdown(balance):
    """Largest peak-to-trough decline within any uninterrupted energy record."""
    valid = np.isfinite(balance)
    if not valid.any():
        raise ValueError("no solar coverage")
    edges = np.flatnonzero(np.diff(np.r_[False, valid, False]))
    worst = 0.0
    for start, stop in edges.reshape(-1, 2):
        total = np.r_[0.0, np.cumsum(balance[start:stop])]
        worst = max(worst, float(np.max(np.maximum.accumulate(total) - total)))
    return worst
