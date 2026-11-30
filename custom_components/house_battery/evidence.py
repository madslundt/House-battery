"""Continuous interval accounting and conservative battery learning.

Financial accounting and battery learning require a balanced measured
:class:`~house_battery.models.PowerFlowSnapshot`. Connected-load learning is
independent and continues when a grid meter is unavailable. An absent grid
meter never invents zero-energy or battery-flow evidence.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from math import isfinite, sqrt

from .accounting import IntervalAccumulator
from .models import GRID_POWER_IMPORT_POSITIVE, Action, PowerFlowSnapshot
from .runtime import RuntimeState


@dataclass(slots=True)
class _PowerSample:
    at: datetime
    price: float | None
    tariff_end: datetime | None
    action: Action
    soc: float
    charge_w: float
    discharge_w: float
    flow: PowerFlowSnapshot | None

    def accumulate(
        self, interval: IntervalAccumulator, seconds: float, price: float | None, flow_available: bool,
    ) -> None:
        interval.add(
            seconds=seconds, load_w=self.flow.load_w if self.flow else 0.0,
            grid_power_w=self.flow.grid_power_w if self.flow else 0.0,
            grid_sign=GRID_POWER_IMPORT_POSITIVE, charge_w=self.charge_w, discharge_w=self.discharge_w,
            price=price, soc=self.soc, action=self.action,
            flow_available=flow_available and self.flow is not None and self.flow.flow_available,
        )


class EvidenceCollector:
    """Turn live power samples into durable learning and financial evidence."""

    def __init__(
        self,
        runtime: Callable[[], RuntimeState],
        flow: Callable[[], PowerFlowSnapshot | None],
        save: Callable[[], Awaitable[None]],
        load_power: Callable[[], float | None],
    ) -> None:
        self._runtime = runtime
        self._flow = flow
        self._save = save
        self._load_power = load_power
        # The persisted cursor explains the last stored observation, but the
        # first observation in a new collector never integrates offline time.
        self._last_power: _PowerSample | None = None
        self._battery_sample_at: datetime | None = None
        self._load_bucket_start: datetime | None = None
        self._load_bucket_wh = 0.0
        self._load_bucket_seconds = 0.0
        self._last_load_sample_at: datetime | None = None
        self._session_action: Action | None = None
        self._session_start_soc: float | None = None
        self._session_energy_wh = 0.0

    async def async_observe(
        self,
        now: datetime,
        price: float | None,
        action: Action,
        soc: float | None,
        battery_charge_power_w: float | None = None,
        battery_discharge_power_w: float | None = None,
        battery_learning_enabled: bool = True,
        tariff_start: datetime | None = None,
        tariff_end: datetime | None = None,
    ) -> None:
        flow = self._flow()
        await self._learn_load(now, self._load_power())
        if battery_learning_enabled:
            await self._learn_battery(now, action, soc, flow)
        await self._account(
            now,
            price,
            action,
            soc,
            flow,
            battery_charge_power_w,
            battery_discharge_power_w,
            tariff_start, tariff_end,
        )

    async def _learn_load(self, now: datetime, watts: float | None) -> None:
        """Learn connected load independently of grid/battery-flow evidence."""
        bucket = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
        runtime = self._runtime()
        learner = runtime.load_learner
        learner.baseline_fallback(now, watts, runtime.scheduled_loads)
        if self._load_bucket_start and self._load_bucket_start != bucket:
            if self._load_bucket_seconds > 0 and learner.baseline_observation_allowed(
                self._load_bucket_start, self._load_bucket_start + timedelta(minutes=15),
                runtime.scheduled_loads,
            ):
                learner.observe(
                    self._load_bucket_start,
                    self._load_bucket_wh * 3600 / self._load_bucket_seconds,
                )
                await self._save()
            self._load_bucket_start = None
            self._load_bucket_wh = 0.0
            self._load_bucket_seconds = 0.0
        if self._load_bucket_start is None:
            self._load_bucket_start = bucket
        elapsed = (
            min(60.0, max(0.0, (now - self._last_load_sample_at).total_seconds()))
            if self._last_load_sample_at
            else 0.0
        )
        valid = watts is not None and isfinite(watts)
        self._last_load_sample_at = now if valid else None
        if valid and elapsed > 0:
            self._load_bucket_wh += max(0.0, watts) * elapsed / 3600
            self._load_bucket_seconds += elapsed

    async def _account(
        self,
        now: datetime,
        price: float | None,
        action: Action,
        soc: float | None,
        flow: PowerFlowSnapshot | None,
        battery_charge_power_w: float | None,
        battery_discharge_power_w: float | None,
        tariff_start: datetime | None, tariff_end: datetime | None,
    ) -> None:
        runtime = self._runtime()
        bucket = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
        flow_available = flow is not None and flow.flow_available
        charge_w = (
            flow.battery_charge_power_w
            if flow_available and battery_charge_power_w is None
            else battery_charge_power_w
        )
        discharge_w = (
            flow.battery_output_power_w
            if flow_available and battery_discharge_power_w is None
            else battery_discharge_power_w
        )
        price = price if price is not None and isfinite(price) else None
        previous = self._last_power
        if previous is not None and now < previous.at:
            return
        valid = (
            soc is not None and isfinite(soc) and 0 <= soc <= 100
            and charge_w is not None and isfinite(charge_w)
            and discharge_w is not None and isfinite(discharge_w)
        )
        self._last_power = (
            _PowerSample(now, price, tariff_end, action, soc, charge_w, discharge_w, flow)
            if valid else None
        )
        runtime.accounting_sample_at = now if valid else None
        interval = runtime.accounting_interval
        closing_interval = interval is not None and interval.start < bucket
        if previous and interval and valid and 0 < (now - previous.at).total_seconds() <= 120:
            # Hold the last measured power up to the new sample. Split at both
            # accounting and actual tariff boundaries, including mixed cadences.
            edges = {previous.at, now}
            for edge in (bucket, previous.tariff_end, tariff_start):
                if edge is not None and previous.at < edge < now:
                    edges.add(edge)
            for left, right in pairwise(sorted(edges)):
                if left >= interval.start + timedelta(minutes=15):
                    runtime.ledger.close(interval, runtime.settings["degradation_cost_dkk_per_kwh"])
                    interval = runtime.accounting_interval = IntervalAccumulator(bucket)
                applied_price = previous.price
                if previous.tariff_end is not None and left >= previous.tariff_end:
                    applied_price = None
                if tariff_start is not None and left >= tariff_start:
                    applied_price = price
                previous.accumulate(interval, (right - left).total_seconds(), applied_price, flow_available)
                if right == now:
                    interval.soc_last = soc
        if interval and interval.start < bucket:
            runtime.ledger.close(interval, runtime.settings["degradation_cost_dkk_per_kwh"])
            runtime.accounting_interval = None
        if runtime.accounting_interval is None and valid:
            runtime.accounting_interval = IntervalAccumulator(bucket)
        if closing_interval:
            await self._save()

    async def _learn_battery(
        self,
        now: datetime,
        action: Action,
        soc: float | None,
        flow: PowerFlowSnapshot | None,
    ) -> None:
        if (
            soc is None or not isfinite(soc)
            or flow is None or not flow.flow_available
            or (
                self._battery_sample_at is not None
                and (now - self._battery_sample_at).total_seconds() > 120
            )
        ):
            # SOC movement across missing measurements cannot be paired with
            # measured energy, so it must never become a capacity sample.
            self._battery_sample_at = None
            self._session_action = None
            self._session_start_soc = None
            self._session_energy_wh = 0.0
            return
        elapsed = (
            min(
                120.0,
                max(0.0, (now - self._battery_sample_at).total_seconds()),
            )
            if self._battery_sample_at
            else 0.0
        )
        self._battery_sample_at = now
        if action != self._session_action:
            await self._finish_battery_session(soc)
            self._session_action = action
            self._session_start_soc = soc
            self._session_energy_wh = 0.0
            elapsed = 0.0
        power = 0.0
        if flow is not None and flow.flow_available:
            if action is Action.CHARGE:
                power = flow.battery_charge_power_w
            elif action is Action.BATTERY:
                power = flow.battery_output_power_w
        self._session_energy_wh += max(0.0, power) * elapsed / 3600

    async def _finish_battery_session(self, end_soc: float) -> None:
        if self._session_action is None or self._session_start_soc is None:
            return
        movement = abs(end_soc - self._session_start_soc)
        if movement < 20 or self._session_energy_wh <= 0:
            return
        runtime = self._runtime()
        fallback_efficiency = runtime.settings["round_trip_efficiency"] / 100
        if self._session_action is Action.BATTERY and end_soc < self._session_start_soc:
            capacity = (
                self._session_energy_wh / (movement / 100) / sqrt(fallback_efficiency)
            )
            runtime.battery_learner.add_capacity_sample(capacity, movement)
        elif (
            self._session_action is Action.CHARGE and end_soc > self._session_start_soc
        ):
            capacity = runtime.battery_learner.learned_capacity_wh
            if capacity is None:
                return
            charge_efficiency = capacity * (movement / 100) / self._session_energy_wh
            runtime.battery_learner.add_efficiency_sample(
                charge_efficiency * sqrt(fallback_efficiency), movement
            )
        await self._save()
