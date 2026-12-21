"""Observable optimizer, economy, learning, and battery sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Literal

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN
from .coordinator import Fbp1200Coordinator
from .entity import DEFAULT_ENTITY_KEYS, Fbp1200Entity
from .models import POWER_SOURCE_STATES


@dataclass(frozen=True, kw_only=True)
class FbpSensorDescription:
    key: str
    name: str
    icon: str
    unit: str | None = None
    precision: int | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None

    @property
    def enabled_by_default(self) -> bool:
        """Share the compact catalogue policy with upgrade migration."""
        return self.key in DEFAULT_ENTITY_KEYS


SENSORS = (
    FbpSensorDescription(
        key="soc",
        name="Battery state of charge",
        icon="mdi:battery",
        unit=PERCENTAGE,
        precision=1,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    FbpSensorDescription(
        key="battery_runtime_hours",
        name="Battery runtime hours",
        icon="mdi:battery-clock",
        unit=UnitOfTime.HOURS,
        precision=2,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    FbpSensorDescription(
        key="load_power_w",
        name="Connected load power",
        icon="mdi:home-lightning-bolt",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
    FbpSensorDescription(
        key="grid_import_power_w",
        name="Grid import power",
        icon="mdi:transmission-tower-import",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
    FbpSensorDescription(
        key="grid_export_power_w",
        name="Grid export power",
        icon="mdi:transmission-tower-export",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
    FbpSensorDescription(
        key="battery_charge_power_w",
        name="Battery charge power",
        icon="mdi:battery-plus",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
    FbpSensorDescription(
        key="battery_output_power_w",
        name="Battery discharge power",
        icon="mdi:battery-minus",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
    FbpSensorDescription(
        key="battery_power_w",
        name="Battery power",
        icon="mdi:battery-sync",
        unit=UnitOfPower.WATT,
        precision=0,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    FbpSensorDescription(
        key="current_price_dkk_per_kwh",
        name="Current electricity price",
        icon="mdi:cash-clock",
        unit="DKK/kWh",
        precision=3,
    ),
    FbpSensorDescription(
        key="effective_target_soc",
        name="Effective charge target SOC",
        icon="mdi:battery-charging-100",
        unit=PERCENTAGE,
        precision=1,
    ),
    FbpSensorDescription(
        key="price_spread_dkk_per_kwh",
        name="Known price spread",
        icon="mdi:chart-timeline-variant-shimmer",
        unit="DKK/kWh",
        precision=3,
    ),
    FbpSensorDescription(
        key="effective_margin_dkk_per_kwh",
        name="Best effective price margin",
        icon="mdi:cash-plus",
        unit="DKK/kWh",
        precision=3,
    ),
    FbpSensorDescription(
        key="expected_savings_dkk",
        name="Expected plan savings",
        icon="mdi:cash-plus",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="tomorrow_expected_savings_dkk",
        name="Expected savings tomorrow",
        icon="mdi:calendar-arrow-right",
        unit="DKK",
        precision=2,
        device_class=SensorDeviceClass.MONETARY,
    ),
    *(
        FbpSensorDescription(
            key=key, name=name, icon=icon, unit="DKK", precision=2,
            device_class=SensorDeviceClass.MONETARY,
        )
        for key, name, icon in (
            ("planned_bill_savings_dkk", "Planned bill savings", "mdi:cash-plus"),
            ("planned_wear_cost_dkk", "Planned wear cost", "mdi:battery-heart-outline"),
            ("planned_switching_cost_dkk", "Planned switching cost", "mdi:swap-horizontal"),
        )
    ),
    FbpSensorDescription(
        key="today_net_savings_dkk",
        name="Estimated realized savings today",
        icon="mdi:cash-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="yesterday_net_savings_dkk",
        name="Estimated realized savings yesterday",
        icon="mdi:cash-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="week_net_savings_dkk",
        name="Estimated realized savings this week",
        icon="mdi:cash-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="last_week_net_savings_dkk",
        name="Estimated realized savings last week",
        icon="mdi:cash-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="month_net_savings_dkk",
        name="Estimated realized savings this month",
        icon="mdi:calendar-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="last_month_net_savings_dkk",
        name="Estimated realized savings last month",
        icon="mdi:calendar-check",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="lifetime_net_savings_dkk",
        name="Estimated realized savings total",
        icon="mdi:chart-line",
        unit="DKK",
        precision=2,
    ),
    FbpSensorDescription(
        key="today_charge_kwh",
        name="Battery charge today",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="yesterday_charge_kwh",
        name="Battery charge yesterday",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="week_charge_kwh",
        name="Battery charge this week",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="last_week_charge_kwh",
        name="Battery charge last week",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="today_discharge_kwh",
        name="Battery discharge today",
        icon="mdi:battery-arrow-down",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="week_discharge_kwh",
        name="Battery discharge this week",
        icon="mdi:battery-arrow-down",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="last_week_discharge_kwh",
        name="Battery discharge last week",
        icon="mdi:battery-arrow-down",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="today_charge_price_dkk_per_kwh",
        name="Average battery charge price today",
        icon="mdi:cash-minus",
        unit="DKK/kWh",
        precision=3,
    ),
    FbpSensorDescription(
        key="today_discharge_price_dkk_per_kwh",
        name="Average battery discharge value today",
        icon="mdi:cash-plus",
        unit="DKK/kWh",
        precision=3,
    ),
    *(
        FbpSensorDescription(
            key=f"{period}_{metric}",
            name=(
                f"Recorded {name.lower()} {period_name}"
                if period == "lifetime" and metric != "battery_net_savings_dkk"
                else f"{name} {period_name}"
            ),
            icon=icon,
            unit="DKK",
            precision=2,
            device_class=SensorDeviceClass.MONETARY,
            # Negative electricity prices can make any monetary total decrease.
            state_class=SensorStateClass.TOTAL,
        )
        for period, period_name in (
            ("today", "today"),
            ("yesterday", "yesterday"),
            ("week", "this week"),
            ("last_week", "last week"),
            ("month", "this month"),
            ("last_month", "last month"),
            ("lifetime", "total"),
        )
        for metric, name, icon in (
            ("charge_cost_dkk", "Battery charge cost", "mdi:cash-minus"),
            ("discharge_value_dkk", "Battery discharge value", "mdi:cash-plus"),
            ("battery_net_savings_dkk", "Battery net savings", "mdi:cash-check"),
        )
    ),
    FbpSensorDescription(
        key="month_charge_kwh",
        name="Battery charge this month",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="last_month_charge_kwh",
        name="Battery charge last month",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="month_discharge_kwh",
        name="Battery discharge this month",
        icon="mdi:battery-arrow-down",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="lifetime_charge_kwh",
        name="Battery charge total",
        icon="mdi:battery-arrow-up",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    FbpSensorDescription(
        key="lifetime_discharge_kwh",
        name="Battery discharge total",
        icon="mdi:battery-sync",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    FbpSensorDescription(
        key="equivalent_full_cycles",
        name="Equivalent full cycles",
        icon="mdi:sync",
        unit="cycles",
        precision=2,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    FbpSensorDescription(
        key="estimated_degradation_pct",
        name="Estimated battery degradation",
        icon="mdi:battery-heart-variant",
        unit=PERCENTAGE,
        precision=3,
    ),
    FbpSensorDescription(
        key="estimated_remaining_capacity_pct",
        name="Estimated remaining capacity",
        icon="mdi:battery-heart",
        unit=PERCENTAGE,
        precision=2,
    ),
    FbpSensorDescription(
        key="learned_capacity_kwh",
        name="Learned usable capacity",
        icon="mdi:battery-high",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        precision=3,
    ),
    FbpSensorDescription(
        key="planning_efficiency_pct",
        name="Planning round-trip efficiency",
        icon="mdi:battery-sync",
        unit=PERCENTAGE,
        precision=1,
    ),
    FbpSensorDescription(
        key="learned_efficiency_pct",
        name="Learned round-trip efficiency",
        icon="mdi:percent-circle",
        unit=PERCENTAGE,
        precision=1,
    ),
    FbpSensorDescription(
        key="load_learning_confidence_pct",
        name="Load learning coverage",
        icon="mdi:brain",
        unit=PERCENTAGE,
        precision=1,
    ),
    FbpSensorDescription(
        key="load_forecast_error_w",
        name="Load forecast mean absolute error",
        icon="mdi:chart-bell-curve",
        unit=UnitOfPower.WATT,
        precision=0,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: Fbp1200Coordinator = entry.runtime_data
    registry = er.async_get(hass)
    retired_sensors = ["current_action", "battery_discharge_power_w", "pv_power_w"]
    if coordinator.is_direct_local:
        retired_sensors.append("learned_capacity_kwh")
    for key in retired_sensors:
        old_entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}")
        if old_entity_id:
            registry.async_remove(old_entity_id)
    if coordinator.is_direct_local:
        for suffix in ("native_minimum_soc", "native_maximum_soc"):
            old_number = registry.async_get_entity_id(
                "number", DOMAIN, f"{entry.entry_id}_{suffix}"
            )
            if old_number:
                registry.async_remove(old_number)
    async_add_entities(
        [
            FbpSystemStateSensor(coordinator),
            FbpBatteryRuntimeSensor(coordinator),
            FbpModeSensor(coordinator),
            FbpPowerSourceSensor(coordinator),
            FbpPlanSensor(coordinator),
            FbpCurrentPlanSlotSensor(coordinator),
            FbpActualHistorySensor(coordinator),
            FbpPlanExecutionSensor(coordinator),
            FbpPlannedLoadPowerSensor(coordinator),
            FbpStoragePolicySensor(coordinator),
            FbpBatteryLearningSensor(coordinator),
            FbpAdaptationSensor(coordinator),
            FbpBatterySizingSensor(coordinator),
            FbpMeasuredRoundTripEfficiencySensor(coordinator),
            FbpPriceForecastAccuracySensor(coordinator),
            FbpHistoricalPriceSensor(coordinator, "low"),
            FbpHistoricalPriceSensor(coordinator, "high"),
            FbpDecisionHistorySensor(coordinator),
            *(
                [
                    FbpNativeSocSensor(coordinator, "minimum"),
                    FbpNativeSocSensor(coordinator, "maximum"),
                ]
                if coordinator.is_direct_local
                else []
            ),
            *(
                [FbpLocalLoadDiagnosticsSensor(coordinator)]
                if coordinator.is_direct_local
                else []
            ),
            *(FbpValueSensor(coordinator, description) for description in SENSORS
              if not (coordinator.is_direct_local and description.key == "learned_capacity_kwh")),
        ]
    )


def daily_plan_blocks(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the complete-day operating blocks from the persisted daily plan.

    The daily plan is the authoritative 00:00 -> 24:00 timeline: the published
    past before the last replan is immutable and the future is the latest
    optimization, so the dashboard always shows the whole current day instead of
    restarting at the current interval.
    """
    plan = data.get("daily_plan")
    if not isinstance(plan, dict):
        return []
    # The observed SOC is surfaced at the top level of ``view_dict`` as
    # ``actual_soc``/``actual_soc_at`` (never bound to the first block, which
    # starts at 00:00); the daily plan itself only ever appends the observed
    # curve, never rewrites the published pre-replan history.
    return list(plan.get("blocks", []))


class FbpSystemStateSensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Optimizer state"
    _attr_icon = "mdi:shield-battery"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "system_state")

    @property
    def native_value(self) -> str:
        return self.coordinator.data.get("system_state", "BOOTSTRAP")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        keys = (
            "reason",
            "healthy",
            "execution_enabled",
            "backup_cutoff_verified",
            "discharge_floor_soc",
            "battery_discharge_blocked",
            "battery_discharge_blocked_reason",
            "commissioned",
            "command_result",
            "health_problems",
            "last_refresh",
            "control_capabilities",
            "load_forecast_status",
            "issued_load_forecast_accuracy",
            "policy_replay_evidence",
            "policy_tuning",
            "competing_control",
            "charge_calibration",
            "planning_evidence_error",
            "price_input_diagnostics",
            "price_patterns",
            "economic_plan_reused",
            "economic_plan_last_trigger",
            "economic_plan_created_at",
            "next_economic_plan_boundary",
            "terminal_price_dkk_per_kwh",
            "terminal_inventory_price_dkk_per_kwh",
            "load_model_smoothing_error_w",
        )
        return {key: self.coordinator.data.get(key) for key in keys}


class FbpBatteryRuntimeSensor(Fbp1200Entity, SensorEntity):
    """Show remaining runtime at the current connected load in human time."""

    _attr_name = "Battery runtime"
    _attr_icon = "mdi:battery-clock"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "battery_runtime")

    @property
    def native_value(self) -> str | None:
        hours = self.coordinator.data.get("battery_runtime_hours")
        if hours is None:
            return None
        if 0 < hours < 1 / 60:
            return "<1 min"
        minutes = int(hours * 60 + 0.5)
        days, minutes = divmod(minutes, 24 * 60)
        whole_hours, minutes = divmod(minutes, 60)
        parts = [
            f"{value} {unit}"
            for value, unit in ((days, "d"), (whole_hours, "h"), (minutes, "min"))
            if value
        ]
        return " ".join(parts) or "0 min"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {
            "hours": data.get("battery_runtime_hours"),
            "soc": data.get("soc"),
            "load_power_w": data.get("load_power_w"),
            "reserve_soc": data.get("battery_runtime_reserve_soc"),
            **({"discharge_floor_soc": data["discharge_floor_soc"]} if "discharge_floor_soc" in data else {}),
            **({"forecast": data["forecast_runtime"]} if "forecast_runtime" in data else {}),
        }


class FbpNativeSocSensor(Fbp1200Entity, SensorEntity):
    """Read-only diagnostic for the hardware SOC limits House Battery owns."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: Fbp1200Coordinator, key: str) -> None:
        super().__init__(coordinator, f"native_{key}_soc")
        self.key = key
        self._attr_name = (
            "Native minimum SOC" if key == "minimum" else "Native maximum SOC"
        )
        self._attr_icon = (
            "mdi:battery-lock" if key == "minimum" else "mdi:battery-charging-100"
        )

    @property
    def native_value(self) -> float | None:
        data_key = "native_min_soc" if self.key == "minimum" else "native_max_soc"
        return self.coordinator.data.get(data_key)

    @property
    def available(self) -> bool:
        return self.coordinator.data.get(
            "native_min_soc" if self.key == "minimum" else "native_max_soc"
        ) is not None


def _battery_activity(data: dict[str, Any]) -> str | None:
    """Classify measured battery movement for the available telemetry path."""
    if data.get("direct_local") and not data.get("local_connected"):
        return None
    charge_value = data.get("battery_charge_power_w")
    output_value = data.get("battery_output_power_w")
    if charge_value is None or output_value is None:
        return None
    charge = float(charge_value)
    output = float(output_value)
    threshold_w = 10
    if charge >= threshold_w and output >= threshold_w:
        return "conflict"
    if charge >= threshold_w:
        return "charging"
    if output >= threshold_w:
        return "discharging"
    return "idle"


class FbpModeSensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Battery activity"
    _attr_icon = "mdi:battery-sync"
    _unknown_grace = timedelta(minutes=2)

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "battery_mode")
        self._activity = _battery_activity(coordinator.data or {})
        self._cancel_unknown_timer: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._activity = _battery_activity(self.coordinator.data or {})
        self.async_on_remove(self._cancel_unknown_grace)

    @callback
    def _handle_coordinator_update(self) -> None:
        activity = _battery_activity(self.coordinator.data)
        if activity is not None:
            self._cancel_unknown_grace()
            self._activity = activity
        elif self._activity is not None and self._cancel_unknown_timer is None:
            self._cancel_unknown_timer = async_call_later(
                self.hass, self._unknown_grace, self._expire_unknown_grace
            )
        super()._handle_coordinator_update()

    @callback
    def _cancel_unknown_grace(self) -> None:
        if self._cancel_unknown_timer is not None:
            self._cancel_unknown_timer()
            self._cancel_unknown_timer = None

    @callback
    def _expire_unknown_grace(self, _: datetime) -> None:
        self._cancel_unknown_timer = None
        self._activity = None
        self.async_write_ha_state()

    @property
    def native_value(self) -> str | None:
        return self._activity

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source": self.coordinator.data.get("battery_power_source"),
            "configured_mode": self.coordinator.data.get("local_observed_mode"),
            "configured_action": self.coordinator.data.get("observed_action"),
            "charge_power_w": self.coordinator.data.get("battery_charge_power_w"),
            "output_power_w": self.coordinator.data.get("battery_output_power_w"),
            "active_power_threshold_w": 10,
            "note": "EcoFlow activity uses net EF BLE input/output power, so unrelated whole-house grid import cannot look like battery charging. Direct-local activity uses inverter telemetry; legacy HA-entity activity is inferred from measured load and grid power. Configured mode is shown separately.",
        }


class FbpPowerSourceSensor(Fbp1200Entity, SensorEntity):
    """Read-only classification of where the load's power is actually coming from.

    Legacy entries use the canonical measured load/grid balance. Direct-local
    entries use battery direction telemetry because the inverter has no CT
    meter. The source is independent of what the optimizer requested.
    """

    _attr_name = "Power source"
    _attr_icon = "mdi:transfer"
    _attr_options: ClassVar[list[str]] = list(POWER_SOURCE_STATES)

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "power_source")

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.get("power_source")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        return {
            "load_power_w": data.get("load_power_w"),
            "grid_import_power_w": data.get("grid_import_power_w"),
            "grid_export_power_w": data.get("grid_export_power_w"),
            "battery_power_w": data.get("battery_power_w"),
            "grid_power_w": data.get("grid_flow_power_w"),
            "export_detected": data.get("export_detected"),
            "export_safety_fault": data.get("export_safety_fault"),
            "note": "Legacy entries use measured load/grid balance; direct-local entries use reported battery direction because no CT meter is available.",
        }


class FbpPlanSensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Operation plan"
    _attr_icon = "mdi:timeline-clock-outline"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "operation_plan")

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.get("plan_created_at")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # The complete-day timeline is the persisted daily plan (00:00 -> 24:00);
        # the full-horizon plan dict remains available on the other plan sensors
        # for the current actionable slot and horizon economics.
        plan = self.coordinator.data.get("daily_plan")
        return {
            "blocks": daily_plan_blocks(self.coordinator.data),
            "battery_forecast": plan.get("battery_forecast") if plan else None,
            "date": plan.get("date") if plan else None,
            "created_at": plan.get("created_at") if plan else None,
            "actual_soc": plan.get("actual_soc") if plan else None,
            "horizon_slots": plan.get("horizon_slots", 0) if plan else 0,
            "expected_cost_dkk": plan.get("expected_cost_dkk") if plan else None,
            "baseline_cost_dkk": plan.get("baseline_cost_dkk") if plan else None,
            "expected_savings_dkk": plan.get("expected_savings_dkk") if plan else None,
            "terminal_price_dkk_per_kwh": plan.get(
                "terminal_price_dkk_per_kwh"
            )
            if plan
            else None,
        }


class FbpActualHistorySensor(Fbp1200Entity, SensorEntity):
    """Expose what battery telemetry reports actually happened today."""

    _attr_name = "Actual battery history"
    _attr_icon = "mdi:timeline-check-outline"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "actual_battery_history")

    @property
    def native_value(self) -> str | None:
        return self.coordinator.data.get("actual_history_date")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "date": self.coordinator.data.get("actual_history_date"),
            "blocks": self.coordinator.data.get("actual_history_blocks", []),
            "days_available": self.coordinator.data.get(
                "actual_history_days_available", []
            ),
            "last_sample_at": self.coordinator.runtime.actual_history.last_sample_at,
            "sample_count": self.coordinator.runtime.actual_history.sample_count,
            "meaning": (
                "Activity and SOC come from battery telemetry. Energy is estimated "
                "by integrating reported charge/output power. This records physical "
                "behavior rather than the commanded mode or optimization plan."
            ),
        }


def _current_plan_slot(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the reconciled slot that control follows, when available."""
    executable_slot = data.get("executable_slot")
    if isinstance(executable_slot, dict):
        return executable_slot
    plan = data.get("plan")
    if not isinstance(plan, dict):
        return None
    slots = plan.get("slots")
    if not isinstance(slots, list) or not slots:
        return None
    slot = slots[0]
    return slot if isinstance(slot, dict) else None


class FbpCurrentPlanSlotSensor(Fbp1200Entity, SensorEntity):
    """Expose a compact, recorder-friendly copy of the active planned slot."""

    _attr_name = "Current plan slot"
    _attr_icon = "mdi:timeline-clock"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "current_plan_slot")

    @property
    def native_value(self) -> str | None:
        slot = _current_plan_slot(self.coordinator.data)
        return slot.get("action") if slot else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slot = _current_plan_slot(self.coordinator.data)
        if not slot:
            return {"status": "no_executable_plan"}
        hours = max(
            0.0,
            (
                datetime.fromisoformat(slot["end"])
                - datetime.fromisoformat(slot["start"])
            ).total_seconds()
            / 3600,
        )
        expected_load_wh = float(slot.get("expected_load_wh") or 0)
        return {
            "status": "planned",
            "start": slot.get("start"),
            "end": slot.get("end"),
            "action": slot.get("action"),
            "price_dkk_per_kwh": slot.get("price"),
            "price_source": slot.get("price_source", "known"),
            "price_uncertainty_dkk_per_kwh": slot.get(
                "price_uncertainty_dkk_per_kwh", 0
            ),
            "expected_load_kwh": round(expected_load_wh / 1000, 4),
            "expected_average_load_w": round(expected_load_wh / hours, 1)
            if hours
            else None,
            "planned_grid_import_kwh": round(
                float(slot.get("grid_import_wh") or 0) / 1000, 4
            ),
            "planned_battery_charge_kwh": round(
                float(slot.get("battery_charge_wh") or 0) / 1000, 4
            ),
            "planned_battery_discharge_kwh": round(
                float(slot.get("battery_discharge_wh") or 0) / 1000, 4
            ),
            "soc_start": slot.get("soc_start"),
            "soc_end": slot.get("soc_end"),
            "expected_cost_dkk": slot.get("interval_cost_dkk"),
            "baseline_cost_dkk": slot.get("baseline_cost_dkk"),
            "reason": slot.get("reason"),
        }


class FbpPlannedLoadPowerSensor(Fbp1200Entity, SensorEntity):
    """Expose the active-slot load forecast as a time-series friendly value."""

    _attr_name = "Planned load power"
    _attr_icon = "mdi:home-clock-outline"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "planned_load_power")

    @property
    def native_value(self) -> float | None:
        slot = _current_plan_slot(self.coordinator.data)
        if not slot:
            return None
        try:
            hours = (
                datetime.fromisoformat(slot["end"])
                - datetime.fromisoformat(slot["start"])
            ).total_seconds() / 3600
            return round(float(slot["expected_load_wh"]) / hours)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slot = _current_plan_slot(self.coordinator.data)
        return {
            "slot_start": slot.get("start") if slot else None,
            "slot_end": slot.get("end") if slot else None,
            "includes_scheduled_loads": True,
            "note": "Average connected-load forecast for the active plan slot.",
        }


class FbpPlanExecutionSensor(Fbp1200Entity, SensorEntity):
    """Compare expected physical battery movement with live telemetry."""

    _attr_name = "Plan execution"
    _attr_icon = "mdi:clipboard-check-outline"

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "plan_execution")

    @property
    def native_value(self) -> str:
        slot = _current_plan_slot(self.coordinator.data)
        if not slot:
            return "not_assessable"
        charge_wh = float(slot.get("battery_charge_wh") or 0)
        discharge_wh = float(slot.get("battery_discharge_wh") or 0)
        expected = (
            "charging"
            if charge_wh > 0
            else "discharging" if discharge_wh > 0 else "idle"
        )
        actual = _battery_activity(self.coordinator.data)
        if actual is None:
            return "not_assessable"
        if expected == actual:
            return "matching"
        if expected == "idle":
            return "unexpected_battery_activity"
        return "battery_not_moving_as_planned"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slot = _current_plan_slot(self.coordinator.data)
        if not slot:
            return {"status": "no_executable_plan"}
        charge_wh = float(slot.get("battery_charge_wh") or 0)
        discharge_wh = float(slot.get("battery_discharge_wh") or 0)
        expected = (
            "charging"
            if charge_wh > 0
            else "discharging" if discharge_wh > 0 else "idle"
        )
        return {
            "expected_battery_activity": expected,
            "actual_battery_activity": _battery_activity(self.coordinator.data),
            "planned_action": slot.get("action"),
            "planned_battery_charge_kwh": round(charge_wh / 1000, 4),
            "planned_battery_discharge_kwh": round(discharge_wh / 1000, 4),
            "actual_charge_power_w": self.coordinator.data.get("battery_charge_power_w"),
            "actual_output_power_w": self.coordinator.data.get(
                "battery_output_power_w"
            ),
            "command_result": self.coordinator.data.get("command_result"),
            "note": "A live mismatch is a diagnostic signal, not proof of a failed plan; assess it over the complete slot.",
        }


class FbpStoragePolicySensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Extra storage policy"
    _attr_icon = "mdi:battery-plus-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "extra_storage_policy")

    @property
    def native_value(self) -> str:
        return (
            "active" if self.coordinator.data.get("extra_storage_active") else "normal"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        keys = (
            "opportunistic_charging_enabled",
            "effective_target_soc",
            "opportunistic_incremental_savings_dkk",
            "price_spread_dkk_per_kwh",
            "effective_margin_dkk_per_kwh",
            "extra_storage_known_slot_count",
            "extra_storage_charge_price_dkk_per_kwh",
            "extra_storage_discharge_price_dkk_per_kwh",
            "extra_storage_reason",
        )
        return {key: self.coordinator.data.get(key) for key in keys}


class FbpBatteryLearningSensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Battery learning"
    _attr_icon = "mdi:battery-heart-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "battery_learning")

    @property
    def native_value(self) -> str:
        data = self.coordinator.data
        models = [model for model in ("capacity", "efficiency")
                  if data.get(f"{model}_learning_supported", True)]
        if not models:
            return "not_configured"
        return "ready" if all(data.get(f"{model}_learning_ready") for model in models) else "learning"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        keys = (
            "capacity_learning_supported",
            "efficiency_learning_supported",
            "planning_efficiency_pct",
            "planning_efficiency_source",
            "capacity_learning_samples",
            "capacity_learning_ready",
            "efficiency_learning_samples",
            "efficiency_learning_ready",
            "learned_capacity_kwh",
            "learned_efficiency_pct",
        )
        return {key: self.coordinator.data.get(key) for key in keys}


class FbpAdaptationSensor(Fbp1200Entity, SensorEntity):
    """Expose adaptive decisions and recommendations with their evidence."""

    _attr_name = "Adaptation status"
    _attr_icon = "mdi:brain"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["disabled", "learning", "active"]

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "adaptation_status")

    @property
    def native_value(self) -> str | None:
        adaptation = self.coordinator.data.get("adaptation", {})
        if not isinstance(adaptation, dict):
            return None
        value = adaptation.get("state", "disabled")
        return value if value in self._attr_options else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        adaptation = self.coordinator.data.get("adaptation", {})
        return {
            key: value for key, value in adaptation.items() if key != "state"
        } if isinstance(adaptation, dict) else {}


class FbpBatterySizingSensor(Fbp1200Entity, SensorEntity):
    """Expose a read-only sizing assessment and its financial evidence."""

    _attr_name = "Battery sizing"
    _attr_icon = "mdi:battery-plus-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = [
        "learning", "bigger_battery_better", "size_is_fine", "battery_too_big",
    ]

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "battery_sizing")

    @property
    def native_value(self) -> str | None:
        sizing = self.coordinator.data.get("battery_sizing", {})
        if not isinstance(sizing, dict):
            return None
        value = sizing.get("state", "learning")
        return value if value in self._attr_options else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sizing = self.coordinator.data.get("battery_sizing", {})
        return {
            key: value for key, value in sizing.items() if key != "state"
        } if isinstance(sizing, dict) else {}


class FbpMeasuredRoundTripEfficiencySensor(Fbp1200Entity, SensorEntity):
    """Explain measured efficiency and whether it qualifies for planning."""

    _attr_name = "Measured round-trip efficiency"
    _attr_icon = "mdi:battery-sync-outline"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "measured_round_trip_efficiency")

    @property
    def native_value(self) -> float | None:
        summary = self.coordinator.data.get("measured_round_trip_efficiency", {})
        value = summary.get("efficiency_pct") if isinstance(summary, dict) else None
        return round(value, 1) if isinstance(value, (int, float)) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        summary = self.coordinator.data.get("measured_round_trip_efficiency", {})
        if not isinstance(summary, dict):
            summary = {}
        rejections = summary.get("recent_rejections", [])
        latest = rejections[-1] if rejections else {}
        return {
            "status": summary.get("status", "unavailable"),
            "configured_fallback_efficiency_pct": summary.get(
                "configured_efficiency_pct"
            ),
            "charge_energy_kwh": summary.get("charge_kwh"),
            "discharge_energy_kwh": summary.get("discharge_kwh"),
            "soc_start": summary.get("soc_start"),
            "soc_end": summary.get("soc_end"),
            "soc_change_pct_points": summary.get("soc_change_pct_points"),
            "window_start": summary.get("window_start"),
            "window_end": summary.get("window_end"),
            "measurement_source": summary.get("source"),
            "measurement_method": summary.get("method"),
            "quality_reason": summary.get("reason"),
            "collection_phase": summary.get("collection_phase"),
            "cycle_start_soc": summary.get("cycle_start_soc"),
            "last_window_event": summary.get("last_window_event"),
            "last_rejection_reason": latest.get("reason"),
            "last_rejection_at": latest.get("at"),
            "recent_rejections": rejections,
            "matched_soc_periods": summary.get("sample_count", 0),
            "planning_efficiency_pct": summary.get("effective_planning_efficiency_pct"),
            "planning_efficiency_source": summary.get("planning_efficiency_source"),
            "qualified_measured_efficiency_pct": summary.get("planning_efficiency_pct"),
            "accepted_windows": summary.get("accepted_windows", []),
            "note": (
                "Real grid charging energy after bracketed idle-load subtraction, "
                "compared with connected load delivered over matching SOC periods. "
                "Three consistent independent periods qualify for planning; the "
                "configured fallback applies until then."
                if summary.get("method") != "battery_telemetry_diagnostic"
                and summary.get("source") else
                "Diagnostic only: discharge energy divided by charge energy over "
                "the recent seven-day window, reported only when boundary SOC "
                "differs by at most 5 percentage points. The planner does not use "
                "this estimate."
            ),
        }


class FbpPriceForecastAccuracySensor(Fbp1200Entity, SensorEntity):
    """Show whether the external price forecast has been accurate in practice."""

    _attr_name = "External price forecast accuracy"
    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "external_price_forecast_accuracy")

    @property
    def native_value(self) -> str:
        return self.coordinator.data.get("price_forecast_accuracy", "unknown")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        keys = (
            "price_forecast_enabled",
            "price_forecast_source",
            "price_forecast_planning_source",
            "price_forecast_sources",
            "price_forecast_status",
            "price_forecast_last_updated",
            "price_forecast_available_slots",
            "price_forecast_used_slots",
            "price_forecast_samples",
            "price_forecast_mae_dkk_per_kwh",
            "price_forecast_bias_dkk_per_kwh",
            "price_forecast_within_uncertainty_pct",
            "price_patterns",
        )
        return {key: self.coordinator.data.get(key) for key in keys} | {
            "meaning": "Each configured source is scored independently. MAE is the average absolute forecast error; bias is forecast minus actual, so positive means over-prediction.",
            "uncertainty_setting": "Price forecast uncertainty number",
        }


class FbpHistoricalPriceSensor(Fbp1200Entity, SensorEntity):
    """Expose a historical import price threshold in DKK/kWh."""

    _attr_native_unit_of_measurement = "DKK/kWh"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: Fbp1200Coordinator, bound: Literal["low", "high"]) -> None:
        super().__init__(coordinator, f"historical_{bound}_price")
        self._attr_name = f"Historical {bound} electricity price"
        self._attr_icon = "mdi:chart-line-variant"
        self._value_key = f"{bound}_dkk_per_kwh"
        self._percentile = 10 if bound == "low" else 90

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.get("historical_prices", {}).get(self._value_key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        history = self.coordinator.data.get("historical_prices", {})
        return {"percentile": self._percentile, **{
            key: history.get(key) for key in (
                "window_days", "window_start", "window_end", "observed_hours",
                "minimum_dkk_per_kwh", "maximum_dkk_per_kwh",
            )
        }}


class FbpDecisionHistorySensor(Fbp1200Entity, SensorEntity):
    _attr_name = "Decision history"
    _attr_icon = "mdi:history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "decision_history")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.runtime.decisions)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"recent": self.coordinator.data.get("recent_decisions", [])}


class FbpLocalLoadDiagnosticsSensor(Fbp1200Entity, SensorEntity):
    """Expose local load scopes without feeding them into control yet."""

    _attr_name = "Local load diagnostics"
    _attr_icon = "mdi:meter-electric-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: Fbp1200Coordinator) -> None:
        super().__init__(coordinator, "local_load_diagnostics")

    @property
    def native_value(self) -> str:
        diagnostics = self.coordinator.data.get("local_load_diagnostics")
        if diagnostics and diagnostics.get("off_grid_load_validation_error"):
            return "inconsistent"
        return (
            "ready"
            if diagnostics
            and any(
                isinstance(diagnostics.get(key), (int, float))
                for key in (
                    "smart_load_power_w",
                    "backup_load_power_w",
                    "off_grid_load_power_total_w",
                )
            )
            else "unavailable"
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            **(self.coordinator.data.get("local_load_diagnostics") or {}),
            "selection_status": (
                "Uses the complete per-storage off-grid total as the battery-served "
                "load only when it agrees with the device total backup power; "
                "incomplete or contradictory frames fail closed."
            ),
            "field_meanings": {
                "meter_total_active_power_w": "Whole-site meter total; never a battery-load candidate.",
                "smart_load_power_w": "FOSSiBOT smart-load total.",
                "backup_load_power_w": "FOSSiBOT backup/off-grid output total.",
                "off_grid_load_power_per_unit_w": "Per-storage off-grid readings in Storage_list order; null means that unit did not report it.",
                "off_grid_load_power_total_w": "Sum of every per-storage reading, available only when every unit reported one.",
                "off_grid_load_validation_error": "Contradiction between the per-storage sum and device backup total; a value here blocks planning from using the load.",
            },
        }


class FbpValueSensor(Fbp1200Entity, SensorEntity):
    # Value sensors have no explanatory payloads. Preserve all statistics
    # metadata, including last_reset for signed calendar-period money totals.
    _unrecorded_attributes = frozenset()

    def __init__(
        self, coordinator: Fbp1200Coordinator, description: FbpSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.description = description
        self._attr_name = description.name
        self._attr_icon = description.icon
        self._attr_native_unit_of_measurement = description.unit
        self._attr_suggested_display_precision = description.precision
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.description.key == "planning_efficiency_pct":
            return {"source": self.coordinator.data.get("planning_efficiency_source")}
        return None

    @property
    def last_reset(self) -> datetime | None:
        """Separate calendar rollovers from genuine negative monetary changes."""
        if (
            self.description.device_class is not SensorDeviceClass.MONETARY
            or self.description.state_class is not SensorStateClass.TOTAL
        ):
            return None
        for period in (
            "today",
            "yesterday",
            "week",
            "last_week",
            "month",
            "last_month",
        ):
            if self.description.key.startswith(f"{period}_"):
                start = self.coordinator.data.get("accounting_period_starts", {}).get(
                    period
                )
                return datetime.fromisoformat(start) if start else None
        return None

    @property
    def native_value(self) -> Any:
        for period in (
            "today",
            "yesterday",
            "week",
            "last_week",
            "month",
            "last_month",
        ):
            prefix = f"{period}_"
            if self.description.key.startswith(prefix):
                return self.coordinator.data.get(period, {}).get(
                    self.description.key.removeprefix(prefix)
                )
        return self.coordinator.data.get(self.description.key)
