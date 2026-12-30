"""Optimize extra evening windows against historical usable-energy limits."""

from dataclasses import dataclass
import math

import numpy as np
from tqdm import tqdm

from planner.model import drawdown


@dataclass(frozen=True)
class Reserve:
    """Battery-side energy assumptions for one replay."""

    usable_wh: float
    awake_watts: float
    standby_watts: float
    minimum_fraction: float = 0.5

    def __post_init__(self):
        values = vars(self).values()
        if not all(type(v) in (float, int) and math.isfinite(v) for v in values):
            raise ValueError("reserve settings must be finite numbers")
        if not (
            self.usable_wh > 0
            and 0 <= self.standby_watts <= self.awake_watts
            and self.awake_watts > 0
            and 0 <= self.minimum_fraction <= 1
        ):
            raise ValueError("invalid capacity, loads or reserve fraction")

    @property
    def budget(self):
        """Energy available above the reserve, in hours of awake demand."""
        return self.usable_wh * (1 - self.minimum_fraction) / self.awake_watts


def fractions(edges, grid):
    """Integrate disjoint rail-off intervals on a regular timestamp grid."""
    if not edges:
        return np.zeros(len(grid) - 1)
    cumulative = np.repeat(np.cumsum(np.diff(edges)[::2]), 2)
    cumulative = np.r_[0, cumulative[:-1]]
    return np.diff(np.interp(grid, edges, cumulative)) / (grid[1] - grid[0])


def assumptions(args, plane_ratio):
    """Scale complete awake recovery intervals by the assumed net panel yield."""
    inferred = None
    if plane_ratio and args.panel_watts and args.panel_yield:
        if not 0 < args.panel_yield <= 1 or not 0 < args.panel_watts < math.inf:
            raise ValueError("invalid panel rating or yield")
        inferred = args.panel_watts * args.panel_yield / plane_ratio
    if not isinstance(args.reserve, dict):
        raise ValueError("reserve must be an object")
    values = args.reserve.copy()
    if "awake_watts" not in values:
        if inferred is None:
            raise ValueError(
                "provide awake_watts or panel rating, yield and plane data"
            )
        values["awake_watts"] = inferred
    return Reserve(**values), inferred


def solve(times, output, step, spec, window, replay):
    """Maximize scheduled awake time among causal sunset delay policies."""
    if window > 86400 or step > window:
        raise ValueError(
            "reserve replay needs observations at least once per decision window"
        )
    grid = np.r_[times, times[-1] + step]
    hours = step / 3600
    covered = np.isfinite(output)
    if not covered.any():
        raise ValueError("no solar coverage")
    net = (output - 1) * hours
    saving = hours * (1 - spec.standby_watts / spec.awake_watts)
    best = None
    for cap in tqdm(range(86400 // window + 1), unit="policy"):
        delay = Evening(grid, net, saving, spec.budget, cap)
        off = replay(delay=delay)[covered]
        loss = drawdown(net[covered] + off * saving)
        score = (loss > spec.budget, max(0, loss - spec.budget), off.sum(), loss)
        if best is None or score < best[0]:
            best = score, cap, off, loss
        if not off.any():
            break
    score, cap, off, loss = best
    feasible = not score[0]
    curve = np.full(output.shape, np.nan)
    curve[covered] = off
    return curve, {
        **vars(spec),
        "feasible": feasible,
        "evening_cap_minutes": cap * window / 60 if feasible else None,
        "peak_drawdown_wh": loss * spec.awake_watts,
        "minimum_remaining_wh": max(0, spec.usable_wh - loss * spec.awake_watts),
        "masked_hours": float((~covered).sum() * hours),
        "awake_hours": float((1 - off).sum() * hours),
    }


class Evening:
    """Account for completed observations before each night's first decision."""

    def __init__(self, grid, net, saving, budget, cap):
        self.grid, self.net, self.saving = grid, net, saving
        self.budget, self.cap = budget, cap
        self.start = 0
        self.deficit = 0
        self.edges = []
        self.night = None
        self.remaining = 0

    def record(self, interval):
        """Track actual rail-off times since the previous sunset."""
        self.edges.extend(interval)

    def defer(self, now, night):
        """Taper the allowed extra windows as the reserve floor approaches."""
        if self.night != night:
            end = int(self.grid.searchsorted(now, side="right")) - 1
            if end > self.start:
                grid = self.grid[self.start : end + 1]
                balance = self.net[self.start : end] + self.saving * fractions(
                    self.edges, grid
                )
                total = np.nancumsum(balance) - self.deficit
                self.deficit = max(0, total.max()) - total[-1]
                self.start = end
                self.edges.clear()
            self.night = night
            fraction = max(0, 1 - self.deficit / self.budget) if self.budget else 0
            self.remaining = math.floor(self.cap * fraction)
        if self.remaining:
            self.remaining -= 1
            return True
        return False
