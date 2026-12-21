"""Persisted, reconciled daily optimization timeline.

The optimizer (:mod:`planner`) only ever plans the *future*: from ``now`` to the
end of the known/forecast price horizon.  The dashboard, however, must always
show a complete, uninterrupted overview, so this module bridges the two by
keeping a small, timezone-aware, persisted timeline that

* starts at the beginning of the current local day and extends through the
  whole known-price horizon (today plus any following days whose prices are
  already available),
* never rewrites the already-published past (intervals before the replan
  ``cutoff`` are immutable),
* replaces only the future portion on every replan, and
* stores exactly one slot per price interval.  The current in-progress price
  interval keeps its published action through the tariff boundary; a
  same-action replan may refresh its projected tail, but a different economic
  action waits for the next price interval.  Repeated replans therefore never
  create sub-price-interval operating blocks or per-minute history fragments.
* stays invariant-clean (sorted, non-overlapping, non-duplicate, non-zero
  duration, ``start < end``, bounded to ``[day_start, horizon_end]``). The
  timeline is also normalised to a single local timezone offset so its
  timestamps are never ambiguous.

The stored timeline keeps one slot per price interval so the economic detail
(per-slot cost/energy/SOC) stays correct.  Adjacent identical-action slots are
merged lazily for display via :func:`merge_adjacent_blocks`.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from functools import reduce
from itertools import pairwise
from math import ceil
from typing import Any, TypedDict

from .models import Action, PlannedSlot


def local_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Return ``(start, end)`` of the local calendar day containing ``now``.

    ``now`` must be timezone-aware; ``.date()`` yields the *local* calendar
    date, so a plan created at 00:19 local (UTC+2) belongs to that local day.
    Midnight and the next midnight are expressed in ``now``'s own offset so DST
    transitions keep the day at a single contiguous span.
    """
    local_date = now.date()
    start = datetime(local_date.year, local_date.month, local_date.day, tzinfo=now.tzinfo)
    end = start + timedelta(days=1)
    return start, end


def _clip_to_window(
    slot: PlannedSlot, start: datetime, end: datetime, tz: timezone
) -> PlannedSlot | None:
    """Clip a slot to ``[start, end)`` and normalise to a single local offset.

    ``start``/``end`` may arrive in a different timezone than the slot itself
    (the price feed is commonly UTC while the day anchor is local).  The
    comparison uses the instants, but the *returned* endpoints are expressed in
    ``tz`` so every stored interval shares one offset and never mixes ``+00:00``
    on its start with ``+02:00`` on its end.
    """

    new_start = _to_zone(max(slot.start, start), tz)
    new_end = _to_zone(min(slot.end, end), tz)
    if new_start >= new_end:
        return None
    return replace(slot, start=new_start, end=new_end)


def _to_zone(value: datetime, tz: timezone) -> datetime:
    """Keep the local offset while comparing intervals by their instants."""

    # Distinct folds sharing one ZoneInfo compare by wall time in Python.
    # Fixed offsets retain the display time and make both 02:00 hours distinct,
    # matching the timestamps reconstructed from the persisted ISO strings.
    return datetime.fromisoformat(value.astimezone(tz).isoformat())


def _prorate_head(
    slot: PlannedSlot,
    cutoff: datetime,
    day_start: datetime,
    horizon_end: datetime,
    tz: timezone,
) -> PlannedSlot | None:
    """Truncate a straddling interval to ``[slot.start, cutoff)`` with proration.

    A replan cuts an already-published interval in two.  The retained head must
    stay economically and physically consistent with its *shortened* duration,
    so every extensive quantity is scaled by the fraction of the interval that
    survives (``fraction = retained / total``) and the end SOC is interpolated
    linearly between the original SOC endpoints instead of kept at its
    end-of-interval value.  The result is bounded to ``[day_start, horizon_end]``
    and normalised to the local offset.

    ``fraction`` is exactly ``1.0`` for an interval kept whole, so this helper
    is also safe to reuse for window clipping without altering whole intervals.
    """
    end = _to_zone(min(cutoff, horizon_end), tz)
    start = _to_zone(max(slot.start, day_start), tz)
    if start >= end:
        return None
    total = (slot.end - slot.start).total_seconds()
    retained = (end - start).total_seconds()
    fraction = retained / total if total > 0 else 0.0
    if fraction <= 0:
        return None
    # SOC changes roughly linearly with energy under a constant-power interval,
    # so a shortened interval ends partway between the original SOC endpoints.
    soc_end = slot.soc_start + (slot.soc_end - slot.soc_start) * fraction
    return replace(
        slot,
        start=start,
        end=end,
        expected_load_wh=slot.expected_load_wh * fraction,
        grid_import_wh=slot.grid_import_wh * fraction,
        battery_charge_wh=slot.battery_charge_wh * fraction,
        battery_discharge_wh=slot.battery_discharge_wh * fraction,
        planning_rounding_loss_wh=slot.planning_rounding_loss_wh * fraction,
        interval_cost_dkk=slot.interval_cost_dkk * fraction,
        baseline_cost_dkk=slot.baseline_cost_dkk * fraction,
        soc_start=slot.soc_start,
        soc_end=soc_end,
    )


def _merge_slots(a: PlannedSlot, b: PlannedSlot) -> PlannedSlot:
    """Join two touching, same-action slots into one (used to keep the current
    price interval as a single slot instead of a frozen head plus a mutable tail).

    The merged slot's extensive quantities (energy, grid import, battery
    throughput, cost) are summed and the SOC curve endpoints are carried across
    the join, so the combined interval stays economically consistent.  The
    caller only merges when ``a.action == b.action`` and ``a.end == b.start``.
    """
    return PlannedSlot(
        start=a.start,
        end=b.end,
        action=a.action,
        price=a.price,
        expected_load_wh=a.expected_load_wh + b.expected_load_wh,
        grid_import_wh=a.grid_import_wh + b.grid_import_wh,
        battery_charge_wh=a.battery_charge_wh + b.battery_charge_wh,
        battery_discharge_wh=a.battery_discharge_wh + b.battery_discharge_wh,
        planning_rounding_loss_wh=a.planning_rounding_loss_wh + b.planning_rounding_loss_wh,
        soc_start=a.soc_start,
        soc_end=b.soc_end,
        interval_cost_dkk=a.interval_cost_dkk + b.interval_cost_dkk,
        baseline_cost_dkk=a.baseline_cost_dkk + b.baseline_cost_dkk,
        reason=a.reason,
        price_source=a.price_source,
        price_uncertainty_dkk_per_kwh=a.price_uncertainty_dkk_per_kwh,
        charge_target_soc=max(
            a.charge_target_soc or a.soc_end,
            b.charge_target_soc or b.soc_end,
        ) if a.action is Action.CHARGE else None,
    )


def _history_locked_at_price_boundaries(
    existing_slots: tuple[PlannedSlot, ...],
    future_slots: tuple[PlannedSlot, ...],
    cutoff: datetime,
    day_start: datetime,
    horizon_end: datetime,
    tz: timezone,
    discharge_enabled: bool,
    charge_enabled: bool,
    recover_reserve: bool,
) -> tuple[list[PlannedSlot], datetime]:
    """Keep the immutable past and freeze the current price interval as one slot.

    The *current in-progress price interval* is the existing slot that straddles
    ``cutoff``. Everything before it is immutable history, kept whole. The
    current interval is also immutable as an operating block: an economic
    replan may update it only when the proposed action matches the published
    action. If the proposed action differs, the existing interval is retained
    through its tariff boundary and the new action starts with the next price
    slot. This guarantees that economic blocks are never shorter than one
    electricity-price interval.

    Returns ``(kept_history, interval_end)`` where ``interval_end`` is the end of
    the current price interval (so the future reconciler can start from there
    instead of from ``cutoff``, keeping the current interval out of the future
    output).  ``interval_end`` equals ``cutoff`` when there is no straddling
    interval.
    """
    straddling = next(
        (s for s in existing_slots if s.start < cutoff < s.end), None
    )
    kept: list[PlannedSlot] = []
    for slot in existing_slots:
        if slot.end <= cutoff:
            clipped = _clip_to_window(slot, day_start, horizon_end, tz)
            if clipped is not None:
                kept.append(clipped)
    if straddling is None:
        kept.sort(key=lambda s: s.start)
        return kept, cutoff

    if straddling.action is Action.CHARGE and straddling.charge_target_soc is None:
        # Older stored plans carry only the projected SOC. Capture the full
        # interval's ceiling before proration replaces its end with the cutoff.
        straddling = replace(
            straddling, charge_target_soc=ceil(straddling.soc_end)
        )
    frozen = _prorate_head(straddling, cutoff, day_start, horizon_end, tz)
    if (straddling.action is Action.BATTERY and not discharge_enabled) or (
        straddling.action is Action.GRID and recover_reserve
    ):
        # End a held discharge or grid wait at the physical intervention.
        # Retain the executed head and accept the new plan from the cutoff.
        if frozen is not None:
            kept.append(frozen)
        kept.sort(key=lambda s: s.start)
        return kept, cutoff
    if straddling.action is Action.CHARGE and not charge_enabled:
        if frozen is not None:
            kept.append(frozen)
        kept.sort(key=lambda s: s.start)
        return kept, cutoff
    reopt_pieces = _reopt_current_interval(future_slots, cutoff, straddling.end)
    if not reopt_pieces:
        reopt_pieces = [straddling]
    if frozen and frozen.action != reopt_pieces[0].action:
        # The published action owns the complete tariff interval. Retaining the
        # original slot also preserves its internally consistent cost, energy
        # and SOC curve; the disagreeing replan begins at ``straddling.end``.
        current = _clip_to_window(straddling, day_start, horizon_end, tz)
        if current is not None:
            kept.append(current)
    elif frozen and frozen.action == reopt_pieces[0].action:
        # The executed head and the re-optimised tail share the action, so the
        # current price interval is stored as one slot.
        kept.append(_merge_slots(frozen, reopt_pieces[0]))
        kept.extend(reopt_pieces[1:])
    elif frozen:
        kept.append(frozen)
        kept.extend(reopt_pieces)
    else:
        kept.extend(reopt_pieces)
    kept.sort(key=lambda s: s.start)
    return kept, straddling.end


def _reopt_current_interval(
    future_slots: tuple[PlannedSlot, ...],
    cutoff: datetime,
    interval_end: datetime,
) -> list[PlannedSlot]:
    """Return the optimizer's re-optimised tail ``[cutoff, interval_end)``.

    The optimizer starts its future at ``now == cutoff``, so its slots cover the
    current interval's tail.  Every slot overlapping ``[cutoff, interval_end)``
    is taken (the first clipped forward to ``cutoff``, the last clipped back to
    ``interval_end``) and touching same-action pieces are joined, so a single
    re-optimised price interval collapses to one slot while a tail that spans
    several optimizer actions keeps them distinct.  Returns ``[]`` when the
    optimiser produced nothing overlapping the tail.
    """
    tail: list[PlannedSlot] = []
    for slot in future_slots:
        if slot.end <= cutoff:
            continue
        if slot.start >= interval_end:
            # The following tariff's ceiling must not enter this tail via a
            # zero-duration piece and get merged into the held current slot.
            break
        if slot.start < cutoff:
            slot = replace(slot, start=cutoff)
        if slot.end <= interval_end:
            tail.append(slot)
        else:
            # The optimizer's current interval is wider than the persisted one
            # (e.g. after a price horizon change); shrink the tail to the
            # persisted ``interval_end`` and prate its extensive quantities to the
            # shortened duration so the re-anchored interval stays consistent.
            total = (slot.end - slot.start).total_seconds()
            retained = (interval_end - slot.start).total_seconds()
            fraction = retained / total if total > 0 else 0.0
            tail.append(
                replace(
                    slot,
                    end=interval_end,
                    expected_load_wh=slot.expected_load_wh * fraction,
                    grid_import_wh=slot.grid_import_wh * fraction,
                    battery_charge_wh=slot.battery_charge_wh * fraction,
                    battery_discharge_wh=slot.battery_discharge_wh * fraction,
                    planning_rounding_loss_wh=slot.planning_rounding_loss_wh * fraction,
                    interval_cost_dkk=slot.interval_cost_dkk * fraction,
                    baseline_cost_dkk=slot.baseline_cost_dkk * fraction,
                )
            )
            break
    # Join touching same-action pieces so the current interval's tail does not
    # fragment into one slot per optimizer slice on each replan.
    joined: list[PlannedSlot] = []
    for piece in tail:
        if joined and joined[-1].action == piece.action:
            joined[-1] = _merge_slots(joined[-1], piece)
        else:
            joined.append(piece)
    return joined


def _future_from_price_boundary(
    future_slots: tuple[PlannedSlot, ...],
    interval_end: datetime,
    day_start: datetime,
    horizon_end: datetime,
    tz: timezone,
) -> list[PlannedSlot]:
    """Keep the optimizer's intervals that start at or after the current interval.

    The current in-progress price interval is already represented as a single
    re-anchored slot in the history, so its tail (which the optimizer shares with
    the following interval) is dropped here and only the intervals *after* the
    current interval are kept.  Each is clipped to the horizon.
    """
    clipped: list[PlannedSlot] = []
    for slot in future_slots:
        if slot.end <= interval_end:
            continue
        if slot.start < interval_end:
            slot = replace(slot, start=interval_end)
        kept = _clip_to_window(slot, day_start, horizon_end, tz)
        if kept is not None:
            clipped.append(kept)
    return clipped


def _normalize(intervals: list[PlannedSlot]) -> list[PlannedSlot]:
    """Enforce the hard timeline invariants.

    Sorted chronologically, zero-duration/negative intervals removed, and any
    accidental overlap clipped so each point in time belongs to at most one
    interval.  The reconciler above constructs non-overlapping input, so this
    is defensive and keeps repeated replans from ever accumulating gaps,
    duplicates or overlaps.
    """
    ordered = sorted(intervals, key=lambda item: (item.start, item.end))
    result: list[PlannedSlot] = []
    for slot in ordered:
        if slot.start >= slot.end:
            continue
        if result and slot.start < result[-1].end:
            # Overlap after reconciliation: clip away the already-covered head so
            # the two intervals remain disjoint.  Fully covered intervals drop.
            if slot.start <= result[-1].end:
                head = replace(slot, start=result[-1].end)
                if head.start >= head.end:
                    continue
                result.append(head)
            continue
        result.append(slot)
    return result


def _has_future_overlap(
    slots: tuple[PlannedSlot, ...], cutoff: datetime
) -> bool:
    """Return whether the persisted timeline has overlapping future slots.

    Old persisted plans may predate the current reconciliation invariants.  A
    future overlap means the saved schedule is no longer a trustworthy source
    for deciding what history to retain, so the caller should rebuild it from a
    fresh optimizer result.
    """
    ordered = sorted(
        (slot for slot in slots if slot.start < slot.end), key=lambda slot: slot.start
    )
    return any(
        previous.end > current.start and previous.end > cutoff
        for previous, current in pairwise(ordered)
    )


def reconcile_daily_plan(
    existing: DailyPlan | None,
    future_slots: tuple[PlannedSlot, ...],
    *,
    cutoff: datetime,
    day_start: datetime,
    horizon_end: datetime,
    discharge_enabled: bool = True,
    charge_enabled: bool = True,
    recover_reserve: bool = False,
) -> DailyPlan:
    """Rebuild the timeline from ``day_start`` to ``horizon_end`` at ``cutoff``.

    ``existing`` is the previously persisted timeline.  Its past (before
    ``cutoff``) is preserved exactly; its future is discarded and replaced by
    ``future_slots`` (the optimizer's result).  The timeline starts at the
    ``day_start`` (the beginning of the current local day) and extends through
    the whole ``horizon_end`` (the end of the known-price horizon, so following
    days whose prices are already known are shown too).  A boundary replan
    (``cutoff`` landing on an interval edge) yields no duplicate or
    zero-duration interval.  If the local day has rolled over, the previous
    day's timeline is never merged into the new one.

    Every resulting slot is normalised to the local timezone offset of
    ``day_start`` so the whole timeline shares one, unambiguous offset.
    """

    tz = day_start.tzinfo or UTC
    today = day_start.date().isoformat()
    if (
        existing is None
        or existing.date != today
        or _has_future_overlap(existing.slots, cutoff)
    ):
        # A corrupted future schedule must not be clipped and carried forward:
        # discard it and publish the fresh optimizer result as a new timeline.
        history: list[PlannedSlot] = []
        interval_end = cutoff
    else:
        history, interval_end = _history_locked_at_price_boundaries(
            existing.slots, future_slots, cutoff, day_start, horizon_end, tz,
            discharge_enabled, charge_enabled, recover_reserve,
        )
    future = _future_from_price_boundary(
        future_slots, interval_end, day_start, horizon_end, tz
    )
    normalized = _normalize(history + future)
    return DailyPlan(date=today, slots=tuple(normalized), created_at=cutoff)


def merge_adjacent_blocks(slots: tuple[PlannedSlot, ...]) -> list[PlannedSlot]:
    """Merge contiguous slots that share the same operating action.

    Two intervals are merged when they touch (``a.end == b.start``) and carry the
    same action, so a run of price quarters collapses into a single operating
    block (``00:00-00:15 grid`` + ``00:15-00:30 grid`` -> ``00:00-00:30 grid``).

    Merging is intentionally action-only: the block view is the user-facing
    overview, so it reads as a sequence of operating periods rather than one row
    per price quarter.  Because a merged block exposes a single ``price`` and
    ``reason`` field, those come from the first sub-interval; that is a
    deliberate simplification and only affects the *overview* display.  The full
    per-quarter economic detail is preserved verbatim in the persisted
    ``slots`` (:meth:`DailyPlan.as_dict`), and the merged energy, grid import,
    load and cost are summed as a faithful aggregate over the whole span, so no
    economics are lost.  The merged SOC ``start``/``end`` are the endpoints of
    the contiguous SOC curve and stay correct.
    """
    return [
        replace(
            reduce(_merge_slots, group),
            price_source=group[-1].price_source,
            price_uncertainty_dkk_per_kwh=group[-1].price_uncertainty_dkk_per_kwh,
        )
        for group in _adjacent_slot_groups(slots)
    ]


def _adjacent_slot_groups(slots: tuple[PlannedSlot, ...]) -> Iterator[list[PlannedSlot]]:
    ordered = sorted((slot for slot in slots if slot.start < slot.end), key=lambda s: s.start)
    group: list[PlannedSlot] = []
    for slot in ordered:
        if group and (group[-1].end != slot.start or group[-1].action is not slot.action):
            yield group
            group = []
        group.append(slot)
    if group:
        yield group


class _BatteryForecast(TypedDict):
    charge_kwh: float
    charge_cost_dkk: float
    discharge_kwh: float
    discharge_value_dkk: float


def _tariff_totals(
    portions: Iterable[tuple[PlannedSlot, float]],
) -> tuple[float, _BatteryForecast]:
    """Value AC-side energy at each slot's tariff before merging any slots."""
    grid_cost = charge_kwh = charge_cost = discharge_kwh = discharge_value = 0.0
    for slot, fraction in portions:
        grid_kwh = slot.grid_import_wh * fraction / 1000
        grid_cost += grid_kwh * slot.price
        load_offset_kwh = slot.expected_load_wh * fraction / 1000 - grid_kwh
        if slot.action is Action.CHARGE:
            charged = max(0.0, -load_offset_kwh)
            charge_kwh += charged
            charge_cost += charged * slot.price
        elif slot.action is Action.BATTERY:
            discharged = max(0.0, load_offset_kwh)
            discharge_kwh += discharged
            discharge_value += discharged * slot.price
    return round(grid_cost, 4), {
        "charge_kwh": round(charge_kwh, 4),
        "charge_cost_dkk": round(charge_cost, 4),
        "discharge_kwh": round(discharge_kwh, 4),
        "discharge_value_dkk": round(discharge_value, 4),
    }


def _forecast_window(
    slots: tuple[PlannedSlot, ...], start: datetime, end: datetime,
) -> _BatteryForecast | None:
    """Value the covered part of each tariff slot using elapsed UTC time."""
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    cursor = start
    tolerance = timedelta(seconds=1)
    portions: list[tuple[PlannedSlot, float]] = []
    for slot in sorted(slots, key=lambda slot: slot.start.astimezone(UTC)):
        slot_start, slot_end = slot.start.astimezone(UTC), slot.end.astimezone(UTC)
        overlap_start, overlap_end = max(start, slot_start), min(end, slot_end)
        if overlap_start >= overlap_end:
            continue
        if overlap_start < cursor or overlap_start - cursor >= tolerance:
            return None
        portions.append((slot, (overlap_end - overlap_start) / (slot_end - slot_start)))
        cursor = overlap_end
    if not portions or end - cursor >= tolerance:
        return None
    return _tariff_totals(portions)[1]


def _slot_totals(slots: tuple[PlannedSlot, ...]) -> dict[str, float]:
    expected_cost = sum(slot.interval_cost_dkk for slot in slots)
    baseline_cost = sum(slot.baseline_cost_dkk for slot in slots)
    throughput = sum(
        slot.battery_charge_wh + slot.battery_discharge_wh for slot in slots
    ) / 1000
    return {
        "expected_cost_dkk": round(expected_cost, 4),
        "baseline_cost_dkk": round(baseline_cost, 4),
        "expected_savings_dkk": round(baseline_cost - expected_cost, 4),
        "battery_throughput_kwh": round(throughput, 4),
    }


@dataclass(frozen=True, slots=True)
class DailyPlan:
    """Immutable, normalized timeline for a single local calendar day."""

    date: str
    slots: tuple[PlannedSlot, ...] = ()
    created_at: datetime | None = None

    def slot_at(self, instant: datetime) -> PlannedSlot | None:
        """Return the published action covering ``instant``, if any.

        This is the executable action for the in-progress price interval. It can
        intentionally differ from a freshly optimized recommendation until the
        interval boundary, so control and current-plan diagnostics must use this
        slot rather than the un-reconciled optimizer output.
        """
        return next(
            (slot for slot in self.slots if slot.start <= instant < slot.end), None
        )

    def view_dict(
        self,
        *,
        actual_soc: float | None = None,
        actual_soc_at: str | None = None,
        forecast_from: datetime | None = None,
        terminal_price_dkk_per_kwh: float | None = None,
    ) -> dict[str, Any]:
        """Return the dashboard-ready representation of the daily timeline.

        The blocks merge adjacent compatible actions so the timeline reads as a
        sequence of operating periods rather than raw price intervals.  The
        observed SOC and the moment it was taken are surfaced as first-class,
        top-level fields rather than attached to the first block: the first
        published block starts at local 00:00 (or at ``history_available_from``
        for a mid-day cold start), so binding a *current* observation to that
        midnight block would misreport when the reading was taken.  The future
        SOC curve already begins at the re-anchored observed SOC, so the
        ``actual_soc``/``actual_soc_at`` pair lets the dashboard overlay the real
        reading against the planned curve without ever altering the published
        block data.
        """
        totals = _slot_totals(self.slots)
        battery_forecast: dict[str, _BatteryForecast | None] = {
            "remaining_today": None,
            "tomorrow": None,
        }
        if forecast_from is not None and self.date == forecast_from.date().isoformat():
            _, next_midnight = local_day_bounds(forecast_from)
            battery_forecast = {
                "remaining_today": _forecast_window(self.slots, forecast_from, next_midnight),
                "tomorrow": _forecast_window(
                    self.slots, next_midnight, next_midnight + timedelta(days=1),
                ),
            }
        blocks: list[dict[str, Any]] = []
        for group in _adjacent_slot_groups(self.slots):
            slot = reduce(_merge_slots, group)
            grid_cost, battery_figures = _tariff_totals((item, 1.0) for item in group)
            # A grid (or otherwise idle) block never moves the battery, so its
            # start/end SOC are identical.  Reporting one value instead of a
            # redundant pair keeps the timeline tidy and makes the "no work"
            # blocks stand out from the ones that actually charge/discharge.
            if round(float(slot.soc_start), 3) == round(float(slot.soc_end), 3):
                soc: dict[str, Any] = {"soc": round(float(slot.soc_start), 3)}
            else:
                soc = {
                    "soc_start": round(float(slot.soc_start), 3),
                    "soc_end": round(float(slot.soc_end), 3),
                }
            blocks.append(
                {
                    "start": slot.start.isoformat(),
                    "end": slot.end.isoformat(),
                    "action": slot.action.value,
                    **soc,
                    "expected_cost_dkk": round(float(slot.interval_cost_dkk), 3),
                    "expected_savings_dkk": round(
                        float(slot.baseline_cost_dkk - slot.interval_cost_dkk), 3
                    ),
                    "energy_kwh": round(
                        float(
                            slot.battery_charge_wh + slot.battery_discharge_wh
                        )
                        / 1000,
                        3,
                    ),
                    "expected_load_kwh": round(float(slot.expected_load_wh) / 1000, 3),
                    "expected_grid_import_kwh": round(
                        float(slot.grid_import_wh) / 1000, 3
                    ),
                    "expected_grid_cost_dkk": grid_cost,
                    "expected_charge_kwh": battery_figures["charge_kwh"],
                    "expected_charge_cost_dkk": battery_figures["charge_cost_dkk"],
                    "expected_discharge_kwh": battery_figures["discharge_kwh"],
                    "expected_discharge_value_dkk": battery_figures["discharge_value_dkk"],
                    "reason": slot.reason,
                }
            )

        # The earliest published slot marks where history actually begins: the
        # local midnight today once history is persisted, or the replan cutoff on
        # a mid-day cold start (everything before it is "unavailable history").
        history_available_from = (
            self.slots[0].start.isoformat() if self.slots else None
        )
        return {
            "date": self.date,
            "created_at": (
                self.created_at.isoformat() if self.created_at is not None else None
            ),
            "actual_soc": float(actual_soc) if actual_soc is not None else None,
            "actual_soc_at": actual_soc_at,
            "history_available_from": history_available_from,
            "blocks": blocks,
            "battery_forecast": battery_forecast,
            "horizon_slots": len(self.slots),
            "terminal_price_dkk_per_kwh": (
                round(float(terminal_price_dkk_per_kwh), 4)
                if terminal_price_dkk_per_kwh is not None
                else None
            ),
            **totals,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "created_at": (
                self.created_at.isoformat() if self.created_at is not None else None
            ),
            "slots": [slot.as_dict() for slot in self.slots],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DailyPlan:
        slots: list[PlannedSlot] = []
        for raw in data.get("slots", []):
            try:
                slots.append(
                    PlannedSlot(
                        start=datetime.fromisoformat(raw["start"]),
                        end=datetime.fromisoformat(raw["end"]),
                        action=Action(raw["action"]),
                        price=float(raw.get("price", 0.0)),
                        expected_load_wh=float(raw.get("expected_load_wh", 0.0)),
                        grid_import_wh=float(raw.get("grid_import_wh", 0.0)),
                        battery_charge_wh=float(raw.get("battery_charge_wh", 0.0)),
                        battery_discharge_wh=float(
                            raw.get("battery_discharge_wh", 0.0)
                        ),
                        planning_rounding_loss_wh=float(raw.get("planning_rounding_loss_wh", 0.0)),
                        soc_start=float(raw.get("soc_start", 0.0)),
                        soc_end=float(raw.get("soc_end", 0.0)),
                        interval_cost_dkk=float(raw.get("interval_cost_dkk", 0.0)),
                        baseline_cost_dkk=float(raw.get("baseline_cost_dkk", 0.0)),
                        reason=raw.get("reason", ""),
                        price_source=raw.get("price_source", "known"),
                        price_uncertainty_dkk_per_kwh=float(
                            raw.get("price_uncertainty_dkk_per_kwh", 0.0)
                        ),
                        charge_target_soc=(
                            float(raw["charge_target_soc"])
                            if raw.get("charge_target_soc") is not None else None
                        ),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        created_at: datetime | None = None
        if isinstance(data.get("created_at"), str):
            try:
                created_at = datetime.fromisoformat(data["created_at"])
            except ValueError:
                created_at = None
        return cls(
            date=str(data.get("date", "")),
            slots=tuple(slots),
            created_at=created_at,
        )
