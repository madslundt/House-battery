"""Small, explainable policy adjustments around the core optimizer."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

from .models import Action, Plan, PlannerSettings, PriceSlot

_GRID_AVAILABLE = {"1", "on", "available", "grid", "on_grid", "connected", "true"}
_GRID_UNAVAILABLE = {"0", "off", "no_grid", "disconnected", "false"}


def known_price_opportunity(
    slots: Iterable[PriceSlot], settings: PlannerSettings,
) -> dict[str, float | int | None]:
    """Describe the confirmed tariff range and best buy-before-use margin."""
    prices = [slot.price for slot in slots if slot.source == "known"]
    best_margin = buy = sell = None
    if prices:
        lowest = prices[0]
        for price in prices[1:]:
            margin = price - lowest / settings.round_trip_efficiency - settings.degradation_cost_dkk_per_kwh
            if best_margin is None or margin > best_margin:
                best_margin, buy, sell = margin, lowest, price
            lowest = min(lowest, price)
    return {
        "price_spread_dkk_per_kwh": max(prices) - min(prices) if prices else None,
        "effective_margin_dkk_per_kwh": best_margin,
        "extra_storage_known_slot_count": len(prices),
        "extra_storage_charge_price_dkk_per_kwh": buy,
        "extra_storage_discharge_price_dkk_per_kwh": sell,
    }


def historical_storage_value(
    slots: list[PriceSlot], *, low: float | None, high: float | None, settings: PlannerSettings,
) -> float:
    """Value stored energy using confirmed import history when prices are available.

    Use the midpoint of the historical thresholds to avoid assuming the next
    avoided purchase will be at a peak. Limit the credit to what could be
    recovered from a purchase at the low threshold after losses and wear.
    A cheaper forecast can still lower the reference after adding its buffer.
    """
    if low is None or high is None or not low < high or settings.round_trip_efficiency <= 0:
        return 0.0
    if not slots or slots[0].source != "known":
        return 0.0
    forecast_refill = min(
        (slot.charge_price_dkk_per_kwh for slot in slots if slot.source == "forecast"),
        default=float("inf"),
    )
    # The planner subtracts wear and applies discharge efficiency to this quote.
    # Including wear here makes the cap equivalent to a low-price grid purchase
    # after both conversion losses, before any other planner costs or preferences.
    low_price_break_even = low / settings.round_trip_efficiency + settings.degradation_cost_dkk_per_kwh
    return max(0.0, min((low + high) / 2, low_price_break_even, forecast_refill))


def relative_storage_value(
    slots: Iterable[PriceSlot], *, historical_slots: Iterable[PriceSlot] = (),
) -> float:
    """Conservative carryover price from the next and previous seven days.

    Callers supply the contiguous future planning horizon, starting at now.
    At least 24 hours are required. Its duration-weighted lower price quartile
    uses forecast prices minus uncertainty and takes a 25% haircut. When a
    forecast follows at least 12 confirmed hours, also value buying early at
    the confirmed median, capped by the cheapest buffered forecast purchase.
    This preserves cheap confirmed charging when the forecast makes waiting
    risky. Qualified recent history caps both references at its weighted median
    (with the same haircut for the lower quartile).
    """
    future = sorted((slot for slot in slots if (
        slot.start.tzinfo is not None and slot.end.tzinfo is not None
        and slot.end > slot.start and isfinite(slot.discharge_price_dkk_per_kwh)
    )), key=lambda slot: slot.start)
    if not future:
        return 0.0
    start = future[0].start.astimezone(UTC)
    end = start + timedelta(days=7)
    samples: list[tuple[float, float]] = []
    confirmed: list[tuple[float, float]] = []
    cheapest_forecast_purchase = float("inf")
    cursor = start
    for slot in future:
        left, right = max(start, slot.start), min(end, slot.end)
        if left > cursor:
            break
        left = max(left, cursor)
        if right <= left:
            continue
        seconds = (right.astimezone(UTC) - left.astimezone(UTC)).total_seconds()
        samples.append((slot.discharge_price_dkk_per_kwh, seconds))
        if slot.source == "known":
            confirmed.append((slot.price, seconds))
        elif slot.source == "forecast":
            cheapest_forecast_purchase = min(cheapest_forecast_purchase, slot.charge_price_dkk_per_kwh)
        cursor = right
    if sum(weight for _, weight in samples) < 24 * 3600:
        return 0.0
    reference = _weighted_price_quantile(samples, .25)
    confirmed_reference = 0.0
    if isfinite(cheapest_forecast_purchase) and sum(weight for _, weight in confirmed) >= 12 * 3600:
        confirmed_reference = min(_weighted_price_quantile(confirmed, .5), cheapest_forecast_purchase)

    history_start = start - timedelta(days=7)
    historical: list[tuple[float, float]] = []
    historical_days = set()
    cursor = history_start
    history = sorted((slot for slot in historical_slots if (
        slot.source == "known" and slot.start.tzinfo is not None
        and slot.end.tzinfo is not None and isfinite(slot.price) and slot.end <= start
    )), key=lambda slot: slot.start)
    for slot in history:
        left, right = max(history_start, slot.start, cursor), slot.end
        if right <= left:
            continue
        historical.append((slot.price,
                           (right.astimezone(UTC) - left.astimezone(UTC)).total_seconds()))
        historical_days.add(left.astimezone(UTC).date())
        cursor = right
    if len(historical_days) >= 3 and sum(weight for _, weight in historical) >= 24 * 3600:
        historical_median = _weighted_price_quantile(historical, .5)
        reference = min(reference, historical_median)
        confirmed_reference = min(confirmed_reference, historical_median)
    return max(0.0, reference * .75, confirmed_reference)


def _weighted_price_quantile(samples: list[tuple[float, float]], quantile: float) -> float:
    remaining = sum(weight for _, weight in samples) * quantile
    for price, weight in sorted(samples):
        remaining -= weight
        if remaining <= 0:
            return price
    return samples[-1][0]


def parse_grid_available(value: str | None) -> bool | None:
    """Parse an explicitly bound physical on-grid state, never power flow."""
    normalised = (value or "").lower()
    if normalised in _GRID_AVAILABLE:
        return True
    if normalised in _GRID_UNAVAILABLE:
        return False
    return None


def action_from_operating_mode(value: str | None) -> Action:
    """Translate the reference integration's local mode read-back."""
    return {
        "Charge": Action.CHARGE,
        "Idle": Action.GRID,
        "Discharge": Action.BATTERY,
        "Self-Gen/Zero Export": Action.BATTERY,
    }.get(value, Action.SAFE)


@dataclass(frozen=True, slots=True)
class OpportunisticPlanDecision:
    """Selected plan plus evidence for an optional higher charge ceiling."""

    plan: Plan
    settings: PlannerSettings
    active: bool
    reason: str
    incremental_savings_dkk: float
    learned_control_status: str = "not_available"
    learned_control_reason: str | None = None


def has_forecast_backed_movement(plan: Plan, tail_start: datetime, minimum_wh: float) -> bool:
    """Require a learned tail to support energy use, beyond an inventory quote.

    A better price predictor alone does not establish a better battery policy.
    Reject extensions whose only control effect is changing terminal credits;
    the optimizer must also find executable movement in the learned intervals
    after its normal loss, uncertainty, wear and profit checks.
    """
    return sum(
        slot.battery_charge_wh + slot.battery_discharge_wh
        for slot in plan.slots
        if slot.price_source == "forecast" and slot.start >= tail_start
    ) >= minimum_wh


def apply_storage_policy(
    settings: PlannerSettings,
) -> PlannerSettings:
    """Keep the configured target as the normal hard charge ceiling."""
    return settings


def select_opportunistic_plan(
    normal_plan: Plan,
    opportunistic_plan: Plan,
    normal_settings: PlannerSettings,
    opportunistic_settings: PlannerSettings,
    *,
    enabled: bool,
) -> OpportunisticPlanDecision:
    """Use the higher-SOC plan for a profitable cycle or valuable carryover.

    Compare the optimizer's full risk-adjusted objective, including forecast
    uncertainty, degradation, switching, and terminal carryover value. This
    keeps the optional higher ceiling from being accepted on nominal savings
    when it makes the actual optimization objective worse.
    """
    incremental_realized_savings = (
        opportunistic_plan.realized_savings_dkk - normal_plan.realized_savings_dkk
    )
    incremental_expected_savings = (
        opportunistic_plan.expected_savings_dkk - normal_plan.expected_savings_dkk
    )

    def normal(
        reason: str, savings: float = incremental_expected_savings
    ) -> OpportunisticPlanDecision:
        return OpportunisticPlanDecision(
            plan=normal_plan,
            settings=normal_settings,
            active=False,
            reason=reason,
            incremental_savings_dkk=max(0.0, savings),
        )

    if not enabled:
        return normal("Disabled; using the normal charge target")
    if opportunistic_settings.target_soc <= normal_settings.target_soc:
        return normal("Opportunistic target is not above the normal target")
    if not opportunistic_plan.slots:
        return normal("No executable opportunistic plan")

    energy_tolerance_wh = opportunistic_settings.energy_step_wh / 2
    soc_tolerance = (
        100 * opportunistic_settings.energy_step_wh / opportunistic_settings.capacity_wh
    )
    extra_charge_above_target_wh = sum(
        slot.battery_charge_wh
        for slot in opportunistic_plan.slots
        if slot.soc_end > normal_settings.target_soc + soc_tolerance
    )
    peak_slot = max(opportunistic_plan.slots, key=lambda slot: slot.soc_end)
    if extra_charge_above_target_wh <= energy_tolerance_wh:
        return normal("Higher target does not add meaningful charging")
    if peak_slot.soc_end <= normal_settings.target_soc + soc_tolerance:
        return normal("Plan does not need storage above the normal target")

    normal_objective = (
        normal_plan.optimization_objective_dkk
        if normal_plan.optimization_objective_dkk is not None
        else normal_plan.expected_cost_dkk - normal_plan.terminal_value_dkk
    )
    opportunistic_objective = (
        opportunistic_plan.optimization_objective_dkk
        if opportunistic_plan.optimization_objective_dkk is not None
        else opportunistic_plan.expected_cost_dkk
        - opportunistic_plan.terminal_value_dkk
    )
    objective_improvement = normal_objective - opportunistic_objective
    if objective_improvement <= 0.01:
        return normal(
            "Higher target does not improve the risk-adjusted plan objective",
            incremental_realized_savings,
        )

    return OpportunisticPlanDecision(
        plan=opportunistic_plan,
        settings=opportunistic_settings,
        active=True,
        reason=(
            f"Risk-adjusted plan objective improves by {objective_improvement:.2f} DKK "
            f"at {opportunistic_settings.target_soc:g}% SOC"
        ),
        incremental_savings_dkk=max(0.0, incremental_expected_savings),
    )
