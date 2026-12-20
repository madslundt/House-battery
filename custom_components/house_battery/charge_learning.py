"""Bounded observations of uninterrupted charging at a verified setpoint."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from math import isfinite, sqrt
from statistics import mean, median
from typing import Any

BANDS = (0, 80, 90, 95)
MAX_ROWS = 1024


def temperature_band(celsius: float | None) -> str:
    if celsius is None or not isfinite(celsius) or not -40 <= celsius <= 80:
        return "unknown"
    return "cold" if celsius < 5 else "cool" if celsius < 15 else "warm"


@dataclass(frozen=True)
class Sample:
    end: datetime
    band: int
    temperature: str
    power: float
    load: float
    ac: float | None
    observed: float
    predicted: float
    full_rate: float


def _consistent(rows: list[Sample]) -> bool:
    """Check independent meter energy against SOC, allowing for integer readings."""
    expected = mean((r.ac - r.load) / r.power * r.full_rate for r in rows)
    return abs(mean(r.observed for r in rows) - expected) <= .2 * expected


def _qualify(rows: list[Sample]) -> str:
    """Require agreement both before and on the most recent independent date."""
    days = {row.end.date() for row in rows}
    if (len(rows) < 8 or len(days) < 3 or
            max(r.load for r in rows) - min(r.load for r in rows) < 100):
        return "unverified"
    last = max(days)
    for name in ("charge_only", "combined"):
        for holdout in (False, True):
            group = [r for r in rows if (r.end.date() == last) == holdout]
            if len(group) < 2 or not _consistent(group):
                break
            matches = 0
            for row in group:
                expected = row.power + (row.load if name == "charge_only" else 0)
                if abs(row.ac - expected) <= min(row.load * .3, row.power * .08):
                    matches += 1
            if matches / len(group) < .85:
                break
        else:
            return name
    return "unverified"


@dataclass
class ChargeLearning:
    scope: str = ""
    rows: list[Sample] = field(default_factory=list)
    _window: list = field(default_factory=list)

    def reset_window(self) -> None:
        self._window.clear()

    def configure(self, scope: str) -> None:
        if scope != self.scope:
            self.scope = scope
            self.rows.clear()
            self.reset_window()

    def observe(
        self, now: datetime, *, scope: str, soc: float, target: float,
        setpoint_w: float, load_w: float, capacity_wh: float, efficiency: float,
        input_w: float | None, ac_limit_w: float | None, temperature: float | None,
    ) -> bool:
        self.configure(scope)
        if not (0 <= soc < target <= 100 and 0 < setpoint_w <= 1200
                and 0 <= load_w <= 20000 and 0 < capacity_wh and 0 < efficiency <= 1):
            self.reset_window()
            return False
        band = max(b for b in BANDS if b <= soc)
        temp = temperature_band(temperature)
        key = (band, temp, target, setpoint_w, capacity_wh, efficiency, ac_limit_w)
        if (input_w is None or ac_limit_w is None or not load_w < input_w <= ac_limit_w
                or input_w - load_w > setpoint_w * 1.1):
            input_w = None
        if self._window:
            when, previous, prior_soc, _, _ = self._window[-1]
            if previous != key or not 0 < (now - when).total_seconds() <= 100 or soc < prior_soc:
                self.reset_window()
        if len(self._window) >= 64:
            self.reset_window()
        self._window.append((now, key, soc, load_w, input_w))
        elapsed = (now - self._window[0][0]).total_seconds()
        if elapsed < 300:
            return False
        samples = self._window
        self._window = samples[-1:]
        gain = soc - samples[0][2]
        if gain <= 0 or gain * capacity_wh / 100 > setpoint_w * elapsed / 3600 + capacity_wh * .01:
            return False
        loads = [s[3] for s in samples]
        if max(loads) - min(loads) > max(50, .1 * setpoint_w):
            return False
        load = mean(loads)
        meter = [s[4] for s in samples if s[4] is not None]
        ac = mean(meter) if len(meter) == len(samples) and max(meter) - min(meter) <= .15 * setpoint_w else None
        self.rows.append(Sample(
            now, band, temp, setpoint_w, load, ac, gain * 3600 / elapsed,
            max(0, setpoint_w - load) * sqrt(efficiency) * 100 / capacity_wh,
            setpoint_w * sqrt(efficiency) * 100 / capacity_wh,
        ))
        self.rows = self.rows[-MAX_ROWS:]
        return True

    def prune(self, now: datetime) -> None:
        cutoff = now - timedelta(days=30)
        self.rows = [r for r in self.rows if cutoff < r.end <= now]

    def summary(self, now: datetime, temperature: float | None) -> dict[str, Any]:
        self.prune(now)
        temp = temperature_band(temperature)
        base = [r for r in self.rows if r.band == 0 and r.temperature in ("warm", "unknown")]
        measured = [r for r in base if r.ac is not None and r.load >= 100]
        kind = _qualify(measured)
        curve = {}
        for band in BANDS:
            group = [r for r in self.rows if r.temperature == temp and r.band == band and r.ac is not None]
            if kind == "combined":
                group = [r for r in group if r.power > r.load + 50]
            if (kind == "unverified" or len(group) < 6 or not _consistent(group)
                    or len({r.end.date() for r in group}) < 3):
                continue
            ratios = [(r.ac - r.load) / r.power for r in group] if kind == "charge_only" else [
                (r.ac - r.load) / (r.power - r.load) for r in group
            ]
            if max(ratios) - min(ratios) <= .2 and median(ratios) >= .2:
                curve[band] = round(min(min(curve.values(), default=1), median(ratios)), 2)
        return {
            "semantics": kind, "temperature_band": temp, "samples": len(base),
            "meter_samples": len(measured), "charge_fractions": curve,
            "observed_gain_pct_per_hour": mean(r.observed for r in base) if base else None,
            "predicted_gain_pct_per_hour": mean(r.predicted for r in base) if base else None,
        }

    def as_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "rows": [{**asdict(r), "end": r.end.isoformat()} for r in self.rows]}

    @classmethod
    def from_dict(cls, data: Any) -> ChargeLearning:
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            return cls()
        model = cls(scope=data.get("scope", ""))
        for raw in data["rows"][-MAX_ROWS:]:
            try:
                row = Sample(**{**raw, "end": datetime.fromisoformat(raw["end"])})
                if (row.end.tzinfo and row.band in BANDS and 0 < row.power <= 1200
                        and 0 < row.full_rate <= 1200
                        and row.temperature in ("warm", "cool", "cold", "unknown")
                        and all(isfinite(x) and x >= 0 for x in (row.load, row.predicted, row.observed))
                        and (row.ac is None or row.load < row.ac <= row.load + row.power * 1.1)):
                    model.rows.append(row)
            except (TypeError, KeyError, ValueError, OverflowError):
                continue
        return model
