"""Automatic policy selection on independent historical windows."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from statistics import median
from typing import Any

from .models import POLICY_ADJUSTMENTS, Action, PlannerSettings, PriceSlot
from .planner import optimize
from .replay import (
    ReplayHistory,
    restore_commitment,
    restore_settings,
    restore_slots,
    timestamp,
    validity_end,
)
from .replay_model import _Case, _execute, _settle

_WINDOW = timedelta(hours=6)
_CANDIDATES = ("current", *POLICY_ADJUSTMENTS)


def tuning_scope(source: str, settings: PlannerSettings) -> str:
    """Compare only like installations and effective baseline settings."""
    base = replace(settings, policy_adjustment=None)
    return sha256(repr((source, base)).encode()).hexdigest()


def eligible_adjustment(
    report: dict, source: str, settings: PlannerSettings, now: datetime, *,
    enabled: bool, qualified: bool,
) -> str | None:
    if (not enabled or not qualified or report.get("status") != "validated"
            or report.get("candidate") not in POLICY_ADJUSTMENTS
            or report.get("scope") != tuning_scope(source, settings)):
        return None
    try:
        age = (now.date() - date.fromisoformat(report["last_day"])).days
    except (ValueError, KeyError, TypeError):
        return None
    return report["candidate"] if 0 <= age <= 2 else None


def _boundary(when: datetime) -> datetime:
    return when.replace(hour=when.hour // 6 * 6, minute=0, second=0, microsecond=0)


def _windows(history: ReplayHistory):
    """Match complete measured blocks with an independently issued opening plan."""
    actuals = defaultdict(list)
    for row in history.iter_actuals():
        actuals[_boundary(timestamp(row["start"]))].append(row)
    opening = {}
    covered = {}
    invalid = set()
    latest_scope = None
    latest_settings = None
    for row in history.iter_records():
        latest_scope = row["scope"]
        latest_settings = row["settings"]
        issued = timestamp(row["issued_at"])
        key = _boundary(issued)
        if key not in actuals:
            continue
        first = opening.setdefault(key, row)
        if (row["scope"] != first["scope"] or row.get("interrupted")
                or row["settings"] != first["settings"]
                or issued - covered.get(key, key) > timedelta(seconds=1)):
            invalid.add(key)
        covered[key] = validity_end(row, issued)

    by_day = defaultdict(list)
    if not latest_settings:
        return []
    baseline = tuning_scope(latest_scope, restore_settings(latest_settings))
    for key, first in opening.items():
        end = key + _WINDOW
        if key in invalid or covered[key] < end or first["scope"] != latest_scope:
            continue
        if tuning_scope(first["scope"], restore_settings(first["settings"])) != baseline:
            continue
        cursor = key
        for row in actuals[key]:
            if timestamp(row["start"]) != cursor or row.get("scope") != latest_scope:
                break
            cursor = timestamp(row["end"])
        if cursor != end:
            continue
        issued = timestamp(first["issued_at"])
        slots = [slot for slot in restore_slots(first["slots"]) if issued < slot.end <= end]
        if (not slots or slots[0].start != issued or slots[-1].end != end
                or any(a.end != b.start for a, b in pairwise(slots))):
            continue
        by_day[key.date()].append((first, slots, actuals[key]))
    return [(day, blocks) for day, blocks in sorted(by_day.items()) if len(blocks) >= 3][-14:]


def _costs(first: dict, slots: list[PriceSlot], actuals: list[dict]) -> dict[str, float] | None:
    """Freeze each candidate at issue time. Only execution sees actual demand."""
    plant = restore_settings(first["settings"])
    initial = first["soc"] * plant.capacity_wh / 100
    action = Action(first["current_action"])
    floor = first.get("terminal_price_floor_dkk_per_kwh", 0.0)
    settlement = max(0, median(s.price for s in slots))
    results = {}
    measurements = [(timestamp(row["start"]), timestamp(row["end"]), row) for row in actuals]
    for name in _CANDIDATES:
        if ((name.startswith("terminal_") and not floor)
                or (name == "profit_minus_0.05" and not plant.minimum_profit_dkk_per_kwh)):
            results[name] = results["current"]
            continue
        settings = replace(plant, policy_adjustment=None if name == "current" else name)
        plan = optimize(
            slots, now=slots[0].start, soc=first["soc"], settings=settings,
            current_action=action, committed_slot=restore_commitment(first.get("committed_slot")),
            terminal_price_floor_dkk_per_kwh=floor,
            current_discharge_enabled=first.get("current_discharge_enabled", True),
        )
        if len(plan.slots) != len(slots):
            return None
        case = _Case(initial, initial, plant, action)
        for step in plan.slots:
            for start, end, row in measurements:
                overlap = min(step.end, end) - max(step.start, start)
                if overlap.total_seconds() <= 0:
                    continue
                _execute(case, step.action, load_wh=row["load_wh"] * (overlap / (end - start)),
                         hours=overlap.total_seconds() / 3600, price=row["price"],
                         target_soc=step.charge_target_soc or plant.target_soc, plant=plant)
        _settle(case, settlement)
        results[name] = sum(case.metrics[k] for k in (
            "cash_cost_dkk", "wear_cost_dkk", "switching_cost_dkk", "inventory_settlement_dkk",
        ))
    return results


def _score(days: list[dict], candidate: str) -> tuple[bool, float]:
    gains = [d["current"] - d[candidate] for d in days]
    changed = [g for g in gains if abs(g) > 1e-6]
    scale = sum(abs(d["current"]) for d in days)
    return (len(changed) >= 2 and sum(g > 0 for g in changed) >= .6 * len(changed)
            and sum(gains) >= max(.01, .005 * scale)), sum(gains)


def tune_history(history: ReplayHistory) -> dict[str, Any]:
    """Select on earlier dates and independently confirm on the last two."""
    windows = _windows(history)
    report = {"method": "six_hour_shadow", "applied": False, "status": "learning",
              "eligible_days": len(windows), "required_days": 7}
    if len(windows) < 7:
        return report
    days = []
    for day, blocks in windows:
        outcomes = [_costs(*block) for block in blocks]
        if any(result is None for result in outcomes):
            continue
        first = blocks[0][0]
        report.update(last_day=day.isoformat(), scope=tuning_scope(first["scope"], restore_settings(first["settings"])))
        days.append({name: sum(result[name] for result in outcomes) for name in _CANDIDATES})
    report["eligible_days"] = len(days)
    if len(days) < 7:
        return report
    train, check = days[:-2], days[-2:]
    report.update(status="no_improvement", training_days=len(train), validation_days=2)
    scores = {name: _score(train, name) for name in _CANDIDATES[1:]}
    eligible = [name for name, (ok, _) in scores.items() if ok]
    if eligible:
        best = max(eligible, key=lambda n: scores[n][1])
        passed, gain = _score(check, best)
        report.update(training_gain_dkk=scores[best][1], validation_gain_dkk=gain)
        if passed:
            report.update(status="validated", candidate=best)
    return report
