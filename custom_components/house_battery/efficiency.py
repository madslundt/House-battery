"""Conservative real-grid, matched-SOC round-trip efficiency evidence.

The selected grid meter may share a phase with other appliances. Each charge
therefore needs stable idle baselines on both sides. Raw battery power only
corroborates a charge; connected-load power measures delivered energy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite, sqrt
from statistics import median
from typing import Any

_MAX_GAP_SECONDS = 120
_MAX_INTERRUPTION_SECONDS = 180
_MAX_EFFICIENCY_ERROR = 0.05
_MAX_REJECTIONS = 10
_BASELINE_SECONDS = 600
_RETENTION_DAYS = 30
_MAX_WINDOWS = 20
_SOC_TOLERANCE = 0.5


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if isfinite(result) else None


def _timestamp(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return result if result.tzinfo is not None else None


def _plausible_soc(movement: float, continuing_activity: str | None, elapsed: float) -> bool:
    return (
        abs(movement) <= max(3, 5 * elapsed / 60)
        and not (continuing_activity == "charging" and movement < -1)
        and not (continuing_activity == "discharging" and movement > 1)
    )


def _efficiency_bounds(window: dict[str, Any]) -> tuple[float, float]:
    audit = window.get("interruption")
    if audit:
        return audit["efficiency_min_pct"] / 100, audit["efficiency_max_pct"] / 100
    return window["efficiency"], window["efficiency"]


@dataclass(slots=True)
class MatchedSocEfficiency:
    """Bounded online evidence; three independent stable cycles permit planning."""

    source: str = ""
    accepted_windows: list[dict[str, Any]] = field(default_factory=list)
    recent_rejections: list[dict[str, Any]] = field(default_factory=list)
    _pending_at: float | None = field(default=None, repr=False)
    _pending_soc: tuple[float, float] | None = field(default=None, repr=False)
    _capacity_kwh: float | None = field(default=None, repr=False)
    _last: dict[str, Any] | None = field(default=None, repr=False)
    _idle: list[dict[str, float]] = field(default_factory=list, repr=False)
    _cycle: dict[str, Any] | None = field(default=None, repr=False)
    _charge: dict[str, Any] | None = field(default=None, repr=False)
    _reason: str = "Awaiting stable idle baseline and a matching SOC cycle"

    def configure(self, source: str) -> None:
        """Discard incompatible evidence when meter, load, or battery changes."""
        source = source if isinstance(source, str) else ""
        if source != self.source:
            self.source = source
            self.accepted_windows.clear()
            self._capacity_kwh = None
            self._invalidate("Measurement sources changed; collecting new evidence")

    @property
    def _has_measured_activity(self) -> bool:
        return bool(self._cycle and (self._charge or self._cycle["charge_wh"] or self._cycle["discharge_wh"]))

    def _invalidate(self, reason: str, now: datetime | None = None) -> None:
        if self._has_measured_activity:
            self._record_rejection(self._cycle["start"], self._cycle["soc_start"], now or datetime.now(UTC), reason)
        self._pending_at = self._pending_soc = None
        self._last = self._cycle = self._charge = None
        self._idle.clear()
        self._reason = reason

    def _record_rejection(self, start: str, soc: float, now: datetime, reason: str) -> None:
        entry = {"start": start, "start_soc": soc, "at": now.isoformat(), "reason": reason}
        self.recent_rejections = [*self.recent_rejections, entry][-_MAX_REJECTIONS:]

    def prune(self, now: datetime) -> None:
        """Expire evidence independently of receiving a new valid sample."""
        if now.tzinfo is None:
            raise ValueError("Efficiency timestamps must be timezone-aware")
        cutoff = now - timedelta(days=_RETENTION_DAYS)
        self.accepted_windows = [
            w for w in self.accepted_windows
            if (end := _timestamp(w.get("end"))) is not None and cutoff <= end <= now
        ][-_MAX_WINDOWS:]
        if self._cycle and now.timestamp() - self._cycle["start_ts"] > 7 * 86400:
            self._invalidate("Matching SOC was not reached within seven days", now)

    def observe(
        self, now: datetime, *, soc: float | None, grid_power_w: float | None,
        load_power_w: float | None, activity: str, healthy: bool = True,
        health_problem: str | None = None,
        capacity_kwh: float = 1.958, reported_charge_power_w: float | None = None,
        delivery_topology: str = "unspecified", ac_limit_w: float | None = None,
        relay_state: str | None = None, relay_changed_at: datetime | None = None,
    ) -> bool:
        """Observe a fresh simultaneous sample; return whether a window closed.

        Power is integrated using actual elapsed time. At observed activity
        transitions, half the inter-sample interval belongs to each activity.
        A qualified interruption excludes the full interval between good samples.
        """
        self.prune(now)
        if delivery_topology not in ("unspecified", "grid_parallel", "mains_isolated"):
            self._invalidate("Unknown delivery topology", now)
            return False
        if self._cycle and self._cycle["delivery_topology"] != delivery_topology:
            self._invalidate("Delivery topology changed during measurement", now)
        values = [_number(v) for v in (soc, grid_power_w, load_power_w, capacity_kwh)]
        s, grid, load, capacity = values
        limit = _number(ac_limit_w)
        previous = self._last
        timestamp = now.timestamp()
        elapsed = timestamp - previous["t"] if previous else 0
        if capacity is not None and capacity > 0 and capacity != self._capacity_kwh:
            if self._capacity_kwh is not None:
                self.accepted_windows.clear()
                self._invalidate("Nominal battery capacity changed", now)
                previous = None
            self._capacity_kwh = capacity
        problem = None
        if not self.source:
            problem = "No efficiency meter configured"
        elif health_problem or not healthy:
            problem = health_problem or "Battery telemetry, grid availability or export checks prevent measurement"
        elif grid is not None and grid < -5:
            problem = "Efficiency meter reports grid export"
        elif capacity is None or capacity <= 0:
            problem = "Nominal capacity is missing or invalid"
        elif previous and (elapsed <= 0 or (self._pending_at is not None and timestamp <= self._pending_at)):
            problem = "Non-monotonic telemetry timestamp"
        elif previous and elapsed > _MAX_INTERRUPTION_SECONDS:
            problem = f"Telemetry gap of {elapsed:.0f} seconds exceeds the 180-second limit"
        if problem:
            self._invalidate(problem, now)
            return False

        reported = _number(reported_charge_power_w)
        if limit is not None and (
            (reported is not None and reported > limit)
            or (activity == "discharging" and load is not None and load > limit)
        ):
            limit = None
            if self._cycle:
                self._cycle["ac_rating_exceeded"] = True
                if self._cycle["excluded_seconds"]:
                    self._invalidate("Measured battery power exceeded the AC bound used for the interruption", now)
                    return False
        # A known relay position and hardware AC rating bound the energy that
        # could have crossed the measurement boundary while telemetry was missing.
        bounded = (
            previous and self._has_measured_activity and not self._cycle["ac_rating_exceeded"]
            and previous["limit"] and relay_changed_at is not None
            and relay_state in ("on", "off") and relay_state == previous["relay"]
            and relay_changed_at == previous["relay_changed_at"]
        )
        dropout = activity == "telemetry_dropout" and grid is not None
        if not dropout:
            if s is None or not 0 <= s <= 100:
                problem = "Battery SOC is missing or invalid"
            elif load is None or load < 0 or (activity == "discharging" and load == 0):
                problem = "Connected load is missing or invalid for this activity"
            elif activity not in {"idle", "charging", "discharging", "grid_connected_output"}:
                problem = "Battery activity or the source supplying the connected load is unconfirmed"
            elif activity == "grid_connected_output" and (relay_state != "on" or grid is None):
                problem = "Grid-connected output has no confirming relay or grid reading"
        if problem:
            self._invalidate(problem, now)
            return False

        interruption = None
        if dropout:
            interruption = "Battery telemetry dropout"
        elif activity == "grid_connected_output":
            interruption = "Unconfirmed grid-connected inverter output"
        elif grid is None:
            interruption = "Efficiency meter has no fresh active-power reading in watts"
            if previous and activity != previous["activity"]:
                bounded = False
        if interruption:
            if bounded and (dropout or limit == previous["limit"]):
                if s is not None:
                    movement = s - previous["soc"]
                    if (
                        not _plausible_soc(movement, previous["activity"], elapsed)
                        or (previous["activity"] == "idle" and abs(movement) > 1)
                        or not self._pending_soc_agrees(s, timestamp, previous["activity"])
                    ):
                        self._invalidate("SOC movement contradicts measured battery activity", now)
                        return False
                    self._pending_soc = (timestamp, s)
                self._pending_at = timestamp
                self._idle.clear()
                self._reason = interruption
            else:
                self._invalidate(interruption, now)
            return False

        point = {"t": timestamp, "soc": s, "grid": max(0, grid),
                 "load": load, "activity": activity, "relay": relay_state,
                 "relay_changed_at": relay_changed_at,
                 "limit": limit if limit and limit > 0 else None,
                 "reported": reported}
        return self._observe_verified(now, point, delivery_topology, bool(bounded))

    def _pending_soc_agrees(self, soc: float, timestamp: float, activity: str) -> bool:
        if self._pending_soc is None:
            return True
        previous_at, previous_soc = self._pending_soc
        return _plausible_soc(soc - previous_soc, activity, timestamp - previous_at)

    def _observe_verified(
        self, now: datetime, point: dict[str, Any], delivery_topology: str, gap_is_bounded: bool,
    ) -> bool:
        """Integrate trustworthy intervals and close cycles at a settled, matching SOC."""
        previous = self._last
        s, activity = point["soc"], point["activity"]
        if previous is None:
            self._last = point
            self._add_idle(point)
            return False
        elapsed = point["t"] - previous["t"]
        interrupted = self._pending_at is not None or elapsed > _MAX_GAP_SECONDS
        if interrupted:
            event = self._reason if self._pending_at is not None else "Telemetry gap"
            reason = None
            if point["relay_changed_at"] != previous["relay_changed_at"] or point["relay"] != previous["relay"]:
                reason = "the isolation relay changed during the interval"
            elif not gap_is_bounded or point["limit"] != previous["limit"]:
                reason = "a continuous relay position and AC power bound could not be verified"
            elif activity != previous["activity"]:
                reason = f"battery activity changed from {previous['activity']} to {activity}"
            elif activity == "idle" and abs(s - previous["soc"]) > 1:
                reason = "idle SOC changed by more than one percentage point"
            if reason:
                self._invalidate(f"{event}: {reason}", now)
                self._last = point
                self._add_idle(point)
                return False
            # One point of SOC rounding, with the existing minimum plausible
            # efficiency as a conservative allowance for storage-side losses.
            max_movement = 1 + 100 * point["limit"] * elapsed / (3_600_000 * self._capacity_kwh * 0.5)
            if abs(s - previous["soc"]) > max_movement or not self._pending_soc_agrees(s, point["t"], activity):
                self._invalidate("SOC movement contradicts measured battery activity", now)
                return False
            self._pending_at = self._pending_soc = None
            self._idle.clear()
        continuing_activity = activity if activity == previous["activity"] else None
        if not _plausible_soc(s - previous["soc"], continuing_activity, elapsed):
            self._invalidate("SOC movement contradicts measured battery activity", now)
            self._last = point
            return False
        if self._charge and self._charge.get("ended") and activity != "idle":
            self._invalidate("Charging has no settled post-charge idle baseline", now)
            self._last = point
            return False
        if activity == "charging" and previous["activity"] != "charging":
            baseline = self._baseline()
            if baseline is None or self._cycle is None:
                reason = "Charging has no stable pre-charge idle baseline"
                if not self._has_measured_activity:
                    self._record_rejection(now.isoformat(), s, now, reason)
                self._invalidate(reason, now)
                self._last = point
                return False
            self._charge = {"baseline": baseline, "wh": 0.0, "seconds": 0.0,
                            "reported_wh": 0.0, "reported_seconds": 0.0}
        if self._cycle:
            self._cycle["soc_min"] = min(self._cycle["soc_min"], s)
            self._cycle["soc_max"] = max(self._cycle["soc_max"], s)
            if interrupted:
                self._cycle["excluded_seconds"] += elapsed
                self._cycle["unmeasured_wh"] += point["limit"] * elapsed / 3600
                self._reason = f"Excluded {elapsed:.0f} seconds between verified readings"
            else:
                self._integrate(previous, point, elapsed)
        if self._charge and previous["activity"] == "charging" and activity != "charging":
            self._charge["ended"] = point["t"]
        self._add_idle(point)
        self._last = point
        baseline = self._baseline() if activity == "idle" else None
        if baseline is None:
            return False
        if self._charge and self._charge.get("ended"):
            if point["t"] - self._charge["ended"] < _BASELINE_SECONDS:
                return False
            if not self._finish_charge(baseline, now):
                return False
        closed = self._finish_cycle(now, s) if self._cycle else False
        if self._cycle is None:
            self._cycle = {
                "start": now.isoformat(), "start_ts": point["t"], "soc_start": s,
                "soc_min": s, "soc_max": s, "charge_wh": 0.0,
                "discharge_wh": 0.0, "charge_events": [],
                "excluded_seconds": 0.0, "unmeasured_wh": 0.0,
                "baseline_uncertainty_wh": 0.0, "ac_rating_exceeded": False,
                "delivery_topology": delivery_topology,
                "activity_seconds": {a: 0.0 for a in ("charging", "discharging", "idle")},
                "activity_load_wh": {a: 0.0 for a in ("charging", "discharging", "idle")},
                "discharge_load_min_w": None, "discharge_load_max_w": None,
            }
        return closed

    def _add_idle(self, point: dict[str, Any]) -> None:
        if point["activity"] != "idle":
            self._idle.clear()
            return
        self._idle.append({"t": point["t"], "w": point["grid"] - point["load"],
                           "soc": point["soc"]})
        # Keep the samples bracketing the most recent ten minutes. An appliance
        # that stopped earlier must not contaminate the immediate charge baseline.
        cutoff = point["t"] - _BASELINE_SECONDS
        while len(self._idle) > 1 and self._idle[1]["t"] <= cutoff:
            del self._idle[0]
        self._idle = self._idle[-2048:]

    def _baseline(self) -> dict[str, float] | None:
        if len(self._idle) < 6 or self._idle[-1]["t"] - self._idle[0]["t"] < _BASELINE_SECONDS:
            return None
        if max(s["soc"] for s in self._idle) - min(s["soc"] for s in self._idle) > 1:
            return None
        seconds = sum(b["t"] - a["t"] for a, b in pairwise(self._idle))
        mean = sum(
            (a["w"] + b["w"]) / 2 * (b["t"] - a["t"])
            for a, b in pairwise(self._idle)
        ) / seconds
        spread = sqrt(sum((s["w"] - mean) ** 2 for s in self._idle) / len(self._idle))
        if mean < -5 or spread > 25:
            return None
        return {"mean_w": mean, "spread_w": spread}

    def _integrate(self, previous: dict[str, Any], point: dict[str, Any], elapsed: float) -> None:
        assert self._cycle is not None
        for sample in (previous, point):
            half_hours = elapsed / 7200
            activity = sample["activity"]
            self._cycle["activity_seconds"][activity] += elapsed / 2
            self._cycle["activity_load_wh"][activity] += sample["load"] * half_hours
            if activity == "discharging":
                for key, choose in (("discharge_load_min_w", min), ("discharge_load_max_w", max)):
                    old = self._cycle[key]
                    self._cycle[key] = sample["load"] if old is None else choose(old, sample["load"])
            if sample["activity"] == "charging" and self._charge is not None:
                self._charge["wh"] += (sample["grid"] - sample["load"]) * half_hours
                self._charge["seconds"] += elapsed / 2
                if sample["reported"] is not None and sample["reported"] >= 0:
                    self._charge["reported_wh"] += sample["reported"] * half_hours
                    self._charge["reported_seconds"] += elapsed / 2
            elif sample["activity"] == "discharging":
                self._cycle["discharge_wh"] += sample["load"] * half_hours

    def _finish_charge(self, post: dict[str, float], now: datetime) -> bool:
        assert self._charge is not None and self._cycle is not None
        charge = self._charge
        pre = charge["baseline"]
        hours = charge["seconds"] / 3600
        measured_wh = charge["wh"] - (pre["mean_w"] + post["mean_w"]) / 2 * hours
        uncertainty_wh = max(
            pre["spread_w"], post["spread_w"],
            abs(pre["mean_w"] - post["mean_w"]) / 2,
        ) * hours
        if (
            measured_wh < 50 or abs(pre["mean_w"] - post["mean_w"]) > 40
            or uncertainty_wh > measured_wh * 0.05
        ):
            self._invalidate("Other grid loads make the charge baseline uncertain", now)
            return False
        if 0 < charge["reported_seconds"] < charge["seconds"] * 0.95:
            self._invalidate("Battery charge corroboration has incomplete coverage", now)
            return False
        if charge["reported_seconds"] >= charge["seconds"] * 0.95:
            reference = charge["reported_wh"]
            if reference < 50 or abs(reference - measured_wh) > measured_wh * 0.15:
                self._invalidate("Grid charge energy disagrees with battery charge telemetry", now)
                return False
        self._cycle["baseline_uncertainty_wh"] += uncertainty_wh
        self._cycle["charge_wh"] += measured_wh
        self._cycle["charge_events"].append({
            "charge_kwh": measured_wh / 1000,
            "baseline_pre_w": pre["mean_w"], "baseline_post_w": post["mean_w"],
            "uncertainty_kwh": uncertainty_wh / 1000,
        })
        self._cycle["charge_events"] = self._cycle["charge_events"][-32:]
        self._charge = None
        return True

    def _finish_cycle(self, now: datetime, soc: float) -> bool:
        assert self._cycle is not None
        cycle = self._cycle
        if (
            self._charge or abs(soc - cycle["soc_start"]) > _SOC_TOLERANCE
            or cycle["soc_max"] - cycle["soc_min"] < 20
            or cycle["charge_wh"] < 500 or cycle["discharge_wh"] < 300
        ):
            return False
        efficiency = cycle["discharge_wh"] / cycle["charge_wh"]
        interruption = {}
        if unmeasured_wh := cycle["unmeasured_wh"]:
            charge, delivered = cycle["charge_wh"], cycle["discharge_wh"]
            baseline_error = cycle["baseline_uncertainty_wh"]
            low = delivered / (charge + baseline_error + unmeasured_wh)
            high = (delivered + unmeasured_wh) / (charge - baseline_error)
            if (efficiency - low > _MAX_EFFICIENCY_ERROR or high - efficiency > _MAX_EFFICIENCY_ERROR
                    or low < 0.5 or high > 0.98):
                self._invalidate(
                    f"Excluded {cycle['excluded_seconds']:.0f} seconds leave a possible "
                    f"efficiency of {100 * low:.1f}–{100 * high:.1f}% around the {100 * efficiency:.1f}% "
                    "estimate (limits: 50–98%, at most 5 percentage points of uncertainty)", now,
                )
                return False
            interruption = {"interruption": {
                "excluded_seconds": cycle["excluded_seconds"], "max_unmeasured_kwh": unmeasured_wh / 1000,
                "efficiency_min_pct": 100 * low, "efficiency_max_pct": 100 * high,
            }}
        if not 0.5 <= efficiency <= 0.98:
            self._invalidate("Matched cycle efficiency lies outside the plausible range", now)
            return False
        recent = self.accepted_windows[-3:]
        low, high = _efficiency_bounds({"efficiency": efficiency, **interruption})
        if len(recent) >= 3 and (
            high - median(_efficiency_bounds(w)[0] for w in recent) > 0.10
            or median(_efficiency_bounds(w)[1] for w in recent) - low > 0.10
        ):
            self._invalidate("Matched cycle disagrees with established efficiency evidence", now)
            return False
        self.accepted_windows.append({
            "start": cycle["start"], "end": now.isoformat(),
            "soc_start": cycle["soc_start"], "soc_end": soc,
            "soc_min": cycle["soc_min"], "soc_max": cycle["soc_max"],
            "charge_kwh": cycle["charge_wh"] / 1000,
            "discharge_kwh": cycle["discharge_wh"] / 1000,
            "efficiency": efficiency, "charge_events": cycle["charge_events"],
            "measurement_context": _measurement_context(cycle),
            "quality": "matched_soc_grid_baseline", **interruption,
        })
        self.accepted_windows = self.accepted_windows[-_MAX_WINDOWS:]
        self._cycle = None
        self._reason = "Matching SOC cycle measured from real grid input and delivered load"
        return True

    def summary(self, now: datetime) -> dict[str, Any]:
        """Expose candidate evidence and a separately gated planning estimate."""
        self.prune(now)
        recent = self.accepted_windows[-3:]
        charge = sum(w["charge_kwh"] for w in recent)
        discharge = sum(w["discharge_kwh"] for w in recent)
        candidate = discharge / charge * 100 if charge else None
        bounds = [_efficiency_bounds(w) for w in recent]
        stable = bool(self.source) and len(recent) >= 3 and all(
            upper - lower <= 0.08 + 1e-12
            for i, (_, upper) in enumerate(bounds) for j, (lower, _) in enumerate(bounds) if i != j
        )
        if self._pending_at is not None:
            phase = "awaiting_recovery"
        elif self._charge and self._charge.get("ended"):
            phase = "post_charge_baseline"
        elif self._charge:
            phase = "measuring_charge"
        elif self._cycle:
            phase = "matching_soc"
        elif self._idle:
            phase = "idle_baseline"
        else:
            phase = "awaiting_valid_samples"
        progress = {
            "idle_baseline": "Collecting ten minutes of stable idle grid and connected-load readings",
            "measuring_charge": "Measuring grid energy during charging",
            "post_charge_baseline": "Waiting for a stable idle baseline after charging",
            "matching_soc": "Tracking energy until SOC returns to the starting level at idle",
        }
        return {
            "efficiency_pct": candidate,
            "planning_efficiency_pct": candidate if stable else None,
            "status": "ready" if stable else "learning" if self.source else "not_configured",
            "method": "matched_soc_grid_meter",
            "reason": progress.get(phase, self._reason), "source": self.source,
            "last_window_event": self._reason,
            "recent_rejections": list(self.recent_rejections),
            "collection_phase": phase,
            "cycle_start_soc": self._cycle["soc_start"] if self._cycle else None,
            "sample_count": len(self.accepted_windows), "required_samples": 3,
            "charge_kwh": charge, "discharge_kwh": discharge,
            "accepted_windows": [dict(w) for w in self.accepted_windows],
            "soc_tolerance_pct_points": _SOC_TOLERANCE,
            "baseline_minutes": _BASELINE_SECONDS / 60,
            "window_start": recent[0]["start"] if recent else None,
            "window_end": recent[-1]["end"] if recent else None,
        }

    def as_dict(self) -> dict[str, Any]:
        """Persist completed evidence only; active windows cannot cross restarts."""
        data = {"source": self.source, "capacity_kwh": self._capacity_kwh,
                "accepted_windows": [dict(w) for w in self.accepted_windows],
                "recent_rejections": list(self.recent_rejections)}
        if self._has_measured_activity:
            data["unfinished_cycle"] = {"start": self._cycle["start"], "start_soc": self._cycle["soc_start"]}
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MatchedSocEfficiency:
        model = cls()
        if not isinstance(data, dict):
            return model
        model.source = data.get("source") if isinstance(data.get("source"), str) else ""
        model._capacity_kwh = _number(data.get("capacity_kwh"))
        rejections = data.get("recent_rejections")
        if isinstance(rejections, list):
            for entry in rejections[-_MAX_REJECTIONS:]:
                if not isinstance(entry, dict):
                    continue
                start, at = _timestamp(entry.get("start")), _timestamp(entry.get("at"))
                soc, reason = _number(entry.get("start_soc")), entry.get("reason")
                if start and at and soc is not None and 0 <= soc <= 100 and isinstance(reason, str) and reason:
                    model._record_rejection(start.isoformat(), soc, at, reason[:300])
        unfinished = data.get("unfinished_cycle")
        if isinstance(unfinished, dict):
            start = _timestamp(unfinished.get("start"))
            soc = _number(unfinished.get("start_soc"))
            if start and soc is not None and 0 <= soc <= 100:
                model._record_rejection(start.isoformat(), soc, datetime.now(UTC),
                                        "Integration restarted before the cycle completed")
        windows = data.get("accepted_windows", [])
        if not isinstance(windows, list):
            return model
        previous_end: datetime | None = None
        for window in windows[-_MAX_WINDOWS:]:
            if not isinstance(window, dict):
                continue
            start, end = _timestamp(window.get("start")), _timestamp(window.get("end"))
            values = [_number(window.get(k)) for k in (
                "soc_start", "soc_end", "soc_min", "soc_max", "charge_kwh", "discharge_kwh",
            )]
            if start is None or end is None or start >= end or any(v is None for v in values):
                continue
            s, e, low, high, charge, discharge = values
            if (
                previous_end is not None and start < previous_end
                or not 0 <= low <= min(s, e) <= max(s, e) <= high <= 100
                or abs(s - e) > _SOC_TOLERANCE or high - low < 20
                or charge < 0.5 or discharge < 0.3 or not 0.5 <= discharge / charge <= 0.98
            ):
                continue
            interruption = _restore_interruption(window.get("interruption"), charge, discharge)
            if "interruption" in window and not interruption:
                continue
            model.accepted_windows.append({
                "start": start.isoformat(), "end": end.isoformat(),
                "soc_start": s, "soc_end": e, "soc_min": low, "soc_max": high,
                "charge_kwh": charge, "discharge_kwh": discharge,
                "efficiency": discharge / charge,
                "charge_events": _restore_events(window.get("charge_events")),
                "quality": "matched_soc_grid_baseline",
                **interruption,
                **_restore_measurement_context(window.get("measurement_context")),
            })
            previous_end = end
        return model


def _measurement_context(cycle: dict[str, Any]) -> dict[str, Any]:
    """Describe the measured regime without fitting new loss parameters."""
    seconds = cycle["activity_seconds"]
    return {
        "delivery_topology": cycle["delivery_topology"],
        "charge_seconds": seconds["charging"],
        "discharge_seconds": seconds["discharging"],
        "idle_seconds": seconds["idle"],
        "charge_mean_load_w": round(cycle["activity_load_wh"]["charging"] * 3600 / seconds["charging"], 6),
        "discharge_mean_load_w": round(cycle["discharge_wh"] * 3600 / seconds["discharging"], 6),
        "charge_mean_input_w": round(cycle["charge_wh"] * 3600 / seconds["charging"], 6),
        "discharge_load_min_w": cycle["discharge_load_min_w"],
        "discharge_load_max_w": cycle["discharge_load_max_w"],
    }


def _restore_interruption(value: Any, charge: float, discharge: float) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    fields = {k: _number(value.get(k)) for k in (
        "excluded_seconds", "max_unmeasured_kwh", "efficiency_min_pct", "efficiency_max_pct",
    )}
    if any(v is None or v <= 0 for v in fields.values()):
        return {}
    low, high = fields["efficiency_min_pct"] / 100, fields["efficiency_max_pct"] / 100
    efficiency, missing = discharge / charge, fields["max_unmeasured_kwh"]
    if not (
        0.5 <= low <= efficiency <= high <= 0.98
        and max(efficiency - low, high - efficiency) <= _MAX_EFFICIENCY_ERROR + 1e-12
        and low <= discharge / (charge + missing) + 1e-12
        and high >= (discharge + missing) / charge - 1e-12
    ):
        return {}
    return {"interruption": fields}


def _restore_measurement_context(value: Any) -> dict[str, Any]:
    """Old windows remain valid; malformed optional metadata is discarded."""
    if not isinstance(value, dict) or value.get("delivery_topology") not in (
        "unspecified", "grid_parallel", "mains_isolated",
    ):
        return {}
    keys = (
        "charge_seconds", "discharge_seconds", "idle_seconds", "charge_mean_load_w",
        "discharge_mean_load_w", "charge_mean_input_w", "discharge_load_min_w",
        "discharge_load_max_w",
    )
    fields = {key: _number(value.get(key)) for key in keys}
    if any(v is None or v < 0 for v in fields.values()):
        return {}
    if fields["charge_seconds"] <= 0 or fields["discharge_seconds"] <= 0:
        return {}
    if not fields["discharge_load_min_w"] - 1e-6 <= fields["discharge_mean_load_w"] <= fields["discharge_load_max_w"] + 1e-6:
        return {}
    return {"measurement_context": {"delivery_topology": value["delivery_topology"], **fields}}


def _restore_events(value: Any) -> list[dict[str, float]]:
    """Retain the baseline audit trail without trusting arbitrary persisted data."""
    if not isinstance(value, list):
        return []
    events = []
    keys = ("charge_kwh", "baseline_pre_w", "baseline_post_w", "uncertainty_kwh")
    for event in value[-32:]:
        if not isinstance(event, dict):
            continue
        fields = {key: _number(event.get(key)) for key in keys}
        if any(v is None for v in fields.values()):
            continue
        if fields["charge_kwh"] <= 0 or fields["uncertainty_kwh"] < 0:
            continue
        events.append(fields)
    return events
