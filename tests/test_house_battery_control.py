"""Safety-boundary tests for local FBP1200 control."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components"))

from house_battery.actuator import LocalControlAdapter
from house_battery.config_flow import _direct_schema, _schema
from house_battery.const import (
    CONF_ACCOUNTING_LOAD_POWER,
    CONF_BATTERY_CHARGE_POWER,
    CONF_BATTERY_DISCHARGE_POWER,
    CONF_CHARGE_POWER_CONTROL,
    CONF_COMMISSIONED,
    CONF_DEVICE_TYPE,
    CONF_ECOFLOW_AC_PORT_SWITCH,
    CONF_ECOFLOW_CAPACITY_KWH,
    CONF_ECOFLOW_CHARGE_POWER_W,
    CONF_ECOFLOW_DISCHARGE_POWER_W,
    CONF_GRID_AVAILABLE,
    CONF_GRID_IMPORT_POWER,
    CONF_GRID_ISOLATION_SWITCH,
    CONF_LOAD_POWER,
    CONF_MAX_SOC_CONTROL,
    CONF_MIN_SOC_CONTROL,
    CONF_OPERATING_MODE,
    CONF_PRICE_ENTITIES,
    CONF_SOC,
    DEVICE_ECOFLOW,
    DIRECT_LOAD_SOURCE,
)
from house_battery.coordinator import Fbp1200Coordinator
from house_battery.dailyplan import DailyPlan
from house_battery.local_tcp import FbpLocalSnapshot, LocalProtocolError
from house_battery.models import Action, PlannedSlot, PriceSlot
from house_battery.runtime import RuntimeState


@pytest.fixture(autouse=True)
def short_confirmation_deadlines(monkeypatch) -> None:
    """Keep rejected/unavailable control cases fast without weakening read-back."""
    monkeypatch.setattr("house_battery.actuator._STATE_CONFIRM_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr("house_battery.actuator._STATE_CONFIRM_POLL_SECONDS", 0.001)


class FakeStates:
    """Small HA-state facade with number bounds."""

    def __init__(self, values: dict[str, SimpleNamespace]) -> None:
        self.values = values

    def get(self, entity_id: str) -> SimpleNamespace | None:
        return self.values.get(entity_id)


class FakeServices:
    """Service facade that can deliberately leave state read-back stale."""

    def __init__(self, states: FakeStates, *, apply_updates: bool = True) -> None:
        self.states = states
        self.apply_updates = apply_updates
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.timeline: list[tuple[str, str]] = []

    async def async_call(
        self, domain: str, service: str, data: dict[str, object], **kwargs: object
    ) -> None:
        self.calls.append((domain, service, data))
        self.timeline.append(("service", service))
        if not self.apply_updates:
            return
        state = self.states.get(str(data["entity_id"]))
        if state is None:
            return
        if domain == "number":
            state.state = str(data["value"])
        elif domain == "select":
            state.state = str(data["option"])
        elif domain == "switch":
            state.state = "on" if service == "turn_on" else "off"


class FakeHass:
    """Only the HA APIs exercised by the adapter seam."""

    def __init__(self, states: FakeStates, services: FakeServices) -> None:
        self.states = states
        self.services = services
        self.flushes = 0

    async def async_block_till_done(self) -> None:
        self.flushes += 1


class Entry:
    """Minimal ConfigEntry contract needed by DataUpdateCoordinator."""

    entry_id = "control-test"
    title = "FBP1200"

    def __init__(self, data: dict[str, object]) -> None:
        self.data = data
        self.options: dict[str, object] = {}

    def async_on_unload(self, callback: object) -> None:
        del callback


class StaticStore:
    """Persistence seam used to verify restart fail-closed behavior."""

    def __init__(self, state: RuntimeState) -> None:
        self.state = state
        self.saved = False

    async def load(self) -> RuntimeState:
        return self.state

    async def save(self, state: RuntimeState) -> None:
        self.state = state
        self.saved = True


def number(value: float, minimum: float = 0, maximum: float = 100) -> SimpleNamespace:
    return SimpleNamespace(
        state=str(value), attributes={"min": minimum, "max": maximum, "step": 1}
    )


def config() -> dict[str, object]:
    return {
        CONF_OPERATING_MODE: "select.fbp_mode",
        CONF_MIN_SOC_CONTROL: "number.fbp_min_soc",
        CONF_MAX_SOC_CONTROL: "number.fbp_max_soc",
        "commissioned": True,
    }


def test_options_require_native_soc_controls_before_commissioning() -> None:
    options = {
        CONF_SOC: "sensor.soc",
        CONF_LOAD_POWER: "sensor.load",
        CONF_GRID_IMPORT_POWER: "sensor.grid_import",
        CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
        CONF_OPERATING_MODE: "select.fbp_mode",
        CONF_PRICE_ENTITIES: ["sensor.price"],
        CONF_BATTERY_CHARGE_POWER: "sensor.battery_charge",
        CONF_BATTERY_DISCHARGE_POWER: "sensor.battery_discharge",
        CONF_MIN_SOC_CONTROL: "number.fbp_min_soc",
        CONF_MAX_SOC_CONTROL: "number.fbp_max_soc",
        CONF_COMMISSIONED: False,
    }

    assert _schema({}, options=True)(options) == options
    incomplete = dict(options)
    incomplete.pop(CONF_MAX_SOC_CONTROL)
    # Home Assistant replaces voluptuous' exception class with probatio's
    # equivalent after imports, so assert the stable validation message.
    with pytest.raises(Exception, match="required key not provided"):
        _schema({}, options=True)(incomplete)


def test_direct_load_uses_only_complete_off_grid_total() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        coordinator = Fbp1200Coordinator(
            HomeAssistant("/tmp"), Entry({"host": "192.168.30.90"})
        )
        coordinator._local_snapshot = FbpLocalSnapshot(
            50,
            106,
            0,
            0,
            0,
            {
                "SSumInfoList": [{"TotalSmartLoadElectricalPower": 106}],
                "Storage_list": [{"OffGridLoadPower": 106}],
            },
        )

        assert coordinator._load_power() == 106
        assert coordinator._direct_load_problem() is None

    asyncio.run(scenario())


def _direct_local_coordinator() -> Fbp1200Coordinator:
    # HomeAssistant() needs a running event loop.
    async def build() -> Fbp1200Coordinator:
        from homeassistant.core import HomeAssistant

        coordinator = Fbp1200Coordinator(
            HomeAssistant("/tmp"), Entry({"host": "192.168.30.90"})
        )
        # A truthy local client makes the entry "direct-local" (no HA meter entities).
        coordinator.local_client = SimpleNamespace()
        coordinator._local_controls = {}
        return coordinator

    return asyncio.run(build())


def _snapshot(charge, discharge, off_grid_load) -> FbpLocalSnapshot:
    return FbpLocalSnapshot(
        50,
        off_grid_load,
        0,
        charge,
        discharge,
        {
            "SSumInfoList": [
                {"TotalChargePower": charge, "TotalBatteryOutputPower": discharge}
            ],
            "Storage_list": [{"OffGridLoadPower": off_grid_load}],
        },
    )


def test_direct_power_source_uses_raw_charge_discharge_when_no_meter() -> None:
    """Without a CT meter the load-vs-grid balance is meaningless, so the power
    source must be classified from the reliable raw charge/discharge fields."""
    coord = _direct_local_coordinator()

    # Grid charges the battery.
    coord._local_snapshot = _snapshot(charge=197, discharge=0, off_grid_load=0)
    assert coord._classify_power_source(None) == "charging"

    # Islanded discharge serves the load.
    coord._local_snapshot = _snapshot(charge=0, discharge=150, off_grid_load=0)
    assert coord._classify_power_source(None) == "battery"

    # Grid-tied idle: neither charge nor discharge, but the grid serves the load.
    coord._local_snapshot = _snapshot(charge=0, discharge=0, off_grid_load=107)
    assert coord._classify_power_source(None) == "grid"

    # Idle with no connected load.
    coord._local_snapshot = _snapshot(charge=0, discharge=0, off_grid_load=0)
    assert coord._classify_power_source(None) == "off"


def test_legacy_power_source_still_uses_flow_balance() -> None:
    from house_battery.models import derive_power_flow

    coord = _direct_local_coordinator()
    coord.local_client = None  # legacy, HA-entity metered entry.
    # Grid serves the load exactly, so the battery net flow is idle.
    flow = derive_power_flow(50, 107, 107)  # 107 W grid import, 107 W load
    assert flow is not None
    assert coord._classify_power_source(flow) == "grid"


def test_direct_setup_requires_only_grid_and_price_sources() -> None:
    direct_sources = {
        CONF_GRID_IMPORT_POWER: "sensor.watts_live_effekt",
        CONF_GRID_AVAILABLE: "binary_sensor.watts_grid_available",
        CONF_PRICE_ENTITIES: ["sensor.stromligning_current_price_vat"],
    }

    assert _direct_schema({})(direct_sources) == direct_sources
    with_isolation = {
        **direct_sources,
        CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input",
    }
    assert _direct_schema({})(with_isolation) == with_isolation


def runtime() -> RuntimeState:
    state = RuntimeState()
    state.settings.update({"absolute_min_soc": 10, "target_soc": 90})
    return state


def adapter(
    *, apply_updates: bool = True, maximum: float = 100
) -> tuple[LocalControlAdapter, RuntimeState, FakeServices, FakeHass]:
    states = FakeStates(
        {
            "number.fbp_min_soc": number(5),
            "number.fbp_max_soc": number(90, maximum=maximum),
            "select.fbp_mode": SimpleNamespace(state="Idle", attributes={}),
        }
    )
    services = FakeServices(states, apply_updates=apply_updates)
    hass = FakeHass(states, services)
    state = runtime()

    async def save() -> None:
        return None

    return LocalControlAdapter(hass, config, lambda: state, save), state, services, hass


def test_command_rejects_out_of_range_native_soc_limit_before_mode_change() -> None:
    control, state, services, _ = adapter(maximum=80)

    success, result = asyncio.run(
        control.async_command(Action.GRID, datetime.now(UTC), target_soc=90)
    )

    assert not success
    assert "outside native bounds" in result
    assert not any(domain == "select" for domain, _, _ in services.calls)
    assert not state.execution_enabled


def test_command_requires_soc_limit_readback_before_mode_change() -> None:
    control, state, services, hass = adapter(apply_updates=False)

    success, result = asyncio.run(
        control.async_command(Action.CHARGE, datetime.now(UTC), target_soc=90)
    )

    assert not success
    assert "SOC limit read-back" in result
    assert not any(domain == "select" for domain, _, _ in services.calls)
    assert hass.flushes == 0
    assert not state.execution_enabled


def test_command_confirms_limits_then_mode_without_global_task_drain() -> None:
    control, state, services, hass = adapter()

    success, result = asyncio.run(
        control.async_command(Action.CHARGE, datetime.now(UTC), target_soc=90)
    )

    assert success
    assert result == "command confirmed by Operating Mode entity"
    assert state.last_action == Action.CHARGE.value
    assert any(domain == "select" for domain, _, _ in services.calls)
    assert hass.flushes == 0


def test_ecoflow_actions_use_ef_ble_controls_and_clamp_charge_speed() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="50", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="5", attributes={"min": 0, "max": 100, "step": 1,
                                        "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="70", attributes={"min": 0, "max": 100, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_charge_speed": SimpleNamespace(
                state="0.64",
                attributes={
                    "min": 0.1, "max": 0.64, "step": 0.1,
                    "unit_of_measurement": "kW",
                },
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="on", attributes={}),
        })
        services = FakeServices(states)
        hass = FakeHass(states, services)
        state = runtime()
        values = {
            CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
            CONF_SOC: "sensor.river_soc",
            CONF_MIN_SOC_CONTROL: "number.river_min_soc",
            CONF_MAX_SOC_CONTROL: "number.river_max_soc",
            CONF_CHARGE_POWER_CONTROL: "number.river_charge_speed",
            CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
            CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
        }
        async def save() -> None:
            return None

        adapter = LocalControlAdapter(hass, lambda: values, lambda: state, save)
        success, _ = await adapter.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90
        )
        assert success
        assert states.get("switch.grid_isolation").state == "off"
        assert states.get("switch.river_ac_port").state == "on"
        battery_calls = [
            (domain, service, data.get("entity_id"))
            for domain, service, data in services.calls
        ]
        assert battery_calls.index(("number", "set_value", "number.river_min_soc")) < battery_calls.index(
            ("switch", "turn_off", "switch.grid_isolation")
        )

        success, _ = await adapter.async_command(
            Action.CHARGE, datetime.now(UTC), target_soc=90
        )
        assert success
        assert states.get("switch.grid_isolation").state == "on"
        assert float(states.get("number.river_min_soc").state) == 50
        assert float(states.get("number.river_max_soc").state) == 90
        assert float(states.get("number.river_charge_speed").state) == 0.6
        assert not any(domain == "select" for domain, _, _ in services.calls)

        success, _ = await adapter.async_command(
            Action.GRID, datetime.now(UTC)
        )
        assert success
        assert states.get("switch.grid_isolation").state == "on"
        assert states.get("switch.river_ac_port").state == "on"
        assert float(states.get("number.river_min_soc").state) == 50
        assert float(states.get("number.river_max_soc").state) == 50

        success, _ = await adapter.async_command(
            Action.SAFE, datetime.now(UTC), grid_available=False
        )
        assert success
        assert float(states.get("number.river_min_soc").state) == 10
        assert float(states.get("number.river_max_soc").state) == 50
        assert states.get("switch.grid_isolation").state == "off"

    asyncio.run(scenario())


def test_ecoflow_measured_battery_flow_uses_device_input_and_output() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        hass.states.async_set("sensor.river_ac_input", "0", {
            "unit_of_measurement": "W",
        })
        hass.states.async_set("sensor.river_ac_output", "103.6", {
            "unit_of_measurement": "W",
        })
        hass.states.async_set("sensor.river_soc", "40", {
            "unit_of_measurement": "%",
        })
        hass.states.async_set("sensor.house_load", "98.7", {
            "unit_of_measurement": "W",
        })
        hass.states.async_set("sensor.house_grid_import", "504", {
            "unit_of_measurement": "W",
        })
        coordinator = Fbp1200Coordinator(hass, Entry({
            CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
            CONF_SOC: "sensor.river_soc",
            CONF_LOAD_POWER: "sensor.house_load",
            CONF_GRID_IMPORT_POWER: "sensor.house_grid_import",
            CONF_BATTERY_CHARGE_POWER: "sensor.river_ac_input",
            CONF_BATTERY_DISCHARGE_POWER: "sensor.river_ac_output",
        }))

        assert coordinator._power_flow() is None
        assert not coordinator._balanced_learning_supported
        assert coordinator._measured_battery_power(None) == pytest.approx((0, 103.6))
        coordinator.entry.options[CONF_ACCOUNTING_LOAD_POWER] = "sensor.whole_house"
        hass.states.async_set("sensor.whole_house", "607.6", {"unit_of_measurement": "W"})
        flow = coordinator._power_flow()
        assert flow is not None
        assert coordinator._balanced_learning_supported
        assert flow.battery_output_power_w == pytest.approx(103.6)
        assert coordinator._load_power() == 98.7
        assert coordinator._measured_battery_power(flow) == pytest.approx((0, 103.6))
        from test_house_battery_cutoff_gate import Store
        runtime = RuntimeState()
        for _ in range(5):
            runtime.battery_learner.add_capacity_sample(1800)
        coordinator.store = Store(runtime)
        await coordinator.async_initialize()
        assert not coordinator.runtime.battery_learner.capacity_samples_wh
        for _ in range(5):
            runtime.battery_learner.add_capacity_sample(1600)
        coordinator.store = Store(RuntimeState.from_dict(runtime.as_dict()))
        await coordinator.async_initialize()
        assert coordinator._learned_capacity_wh == 1600

    asyncio.run(scenario())


def test_ecoflow_grid_hold_below_charge_floor_rejects_before_switching() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="41", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="10", attributes={"min": 0, "max": 30, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="50", attributes={"min": 50, "max": 100, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="off", attributes={}),
        })
        services = FakeServices(states)

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            runtime,
            save,
        )

        success, reason = await adapter.async_command(Action.GRID, datetime.now(UTC))

        assert not success
        assert "grid connection would charge the battery" in reason
        assert services.calls == []
        assert states.get("switch.grid_isolation").state == "off"
        assert states.get("switch.river_ac_port").state == "off"

    asyncio.run(scenario())


def test_ecoflow_grid_hold_uses_disjoint_native_limits_at_charge_floor() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="50", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="10", attributes={"min": 0, "max": 30, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="70", attributes={"min": 50, "max": 100, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="off", attributes={}),
        })
        services = FakeServices(states)

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            runtime,
            save,
        )

        success, _ = await adapter.async_command(Action.GRID, datetime.now(UTC))

        assert success
        assert float(states.get("number.river_min_soc").state) == 30
        assert float(states.get("number.river_max_soc").state) == 50
        assert states.get("switch.grid_isolation").state == "on"
        assert states.get("switch.river_ac_port").state == "on"

    asyncio.run(scenario())


def test_ecoflow_charge_without_writable_speed_freezes_soc_and_grid() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="47.3", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="10", attributes={"min": 0, "max": 100, "step": 5,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="90", attributes={"min": 0, "max": 100, "step": 5,
                                         "unit_of_measurement": "%"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="off", attributes={}),
        })
        services = FakeServices(states)

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            runtime,
            save,
        )

        success, reason = await adapter.async_command(
            Action.CHARGE, datetime.now(UTC), target_soc=90
        )

        assert not success
        assert "frozen safely" in reason
        assert float(states.get("number.river_min_soc").state) == 45
        assert float(states.get("number.river_max_soc").state) == 45
        assert states.get("switch.grid_isolation").state == "on"
        assert states.get("switch.river_ac_port").state == "on"

    asyncio.run(scenario())


def test_ecoflow_charge_control_disappearing_mid_command_freezes_soc() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="50", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="5", attributes={"min": 0, "max": 100, "step": 1,
                                        "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="70", attributes={"min": 0, "max": 100, "step": 1,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_charge_speed": SimpleNamespace(
                state="640", attributes={"min": 100, "max": 640, "step": 10,
                                          "unit_of_measurement": "W"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="on", attributes={}),
        })

        class DisappearingChargeControlServices(FakeServices):
            async def async_call(self, domain, service, data, **kwargs):
                await super().async_call(domain, service, data, **kwargs)
                if domain == "number" and data.get("entity_id") == "number.river_max_soc":
                    self.states.values.pop("number.river_charge_speed", None)

        services = DisappearingChargeControlServices(states)
        current_runtime = runtime()

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_CHARGE_POWER_CONTROL: "number.river_charge_speed",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            lambda: current_runtime,
            save,
        )

        success, reason = await adapter.async_command(
            Action.CHARGE, datetime.now(UTC), target_soc=90
        )

        assert not success
        assert "frozen safely" in reason
        assert float(states.get("number.river_min_soc").state) == 50
        assert float(states.get("number.river_max_soc").state) == 50
        assert states.get("switch.grid_isolation").state == "on"

    asyncio.run(scenario())


def test_ecoflow_freezes_soc_even_when_isolation_switch_fails(monkeypatch) -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="47.3", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="10", attributes={"min": 0, "max": 100, "step": 5,
                                         "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="90", attributes={"min": 0, "max": 100, "step": 5,
                                         "unit_of_measurement": "%"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="off", attributes={}),
        })

        class StaleIsolationServices(FakeServices):
            async def async_call(self, domain, service, data, **kwargs):
                if data.get("entity_id") == "switch.grid_isolation":
                    self.calls.append((domain, service, data))
                    return
                await super().async_call(domain, service, data, **kwargs)

        monkeypatch.setattr("house_battery.actuator._GRID_SWITCH_ATTEMPTS", 1)
        services = StaleIsolationServices(states)

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            runtime,
            save,
        )

        success, reason = await adapter.async_command(
            Action.CHARGE, datetime.now(UTC), target_soc=90
        )

        assert not success
        assert "SOC limits frozen" in reason
        assert float(states.get("number.river_min_soc").state) == 45
        assert float(states.get("number.river_max_soc").state) == 45
        assert states.get("switch.grid_isolation").state == "off"

    asyncio.run(scenario())


def test_ecoflow_outage_below_reserve_keeps_native_soc_limits_ordered() -> None:
    async def scenario() -> None:
        states = FakeStates({
            "sensor.river_soc": SimpleNamespace(state="7.3", attributes={}),
            "number.river_min_soc": SimpleNamespace(
                state="5", attributes={"min": 0, "max": 100, "step": 5,
                                        "unit_of_measurement": "%"}
            ),
            "number.river_max_soc": SimpleNamespace(
                state="90", attributes={"min": 0, "max": 100, "step": 5,
                                         "unit_of_measurement": "%"}
            ),
            "switch.river_ac_port": SimpleNamespace(state="off", attributes={}),
            "switch.grid_isolation": SimpleNamespace(state="off", attributes={}),
        })
        services = FakeServices(states)
        current_runtime = runtime()
        current_runtime.settings["absolute_min_soc"] = 10

        async def save() -> None:
            return None

        adapter = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {
                CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
                CONF_SOC: "sensor.river_soc",
                CONF_MIN_SOC_CONTROL: "number.river_min_soc",
                CONF_MAX_SOC_CONTROL: "number.river_max_soc",
                CONF_ECOFLOW_AC_PORT_SWITCH: "switch.river_ac_port",
                CONF_GRID_ISOLATION_SWITCH: "switch.grid_isolation",
            },
            lambda: current_runtime,
            save,
        )

        success, _ = await adapter.async_command(
            Action.SAFE, datetime.now(UTC), grid_available=False
        )

        assert success
        assert float(states.get("number.river_min_soc").state) == 10
        assert float(states.get("number.river_max_soc").state) == 10
        assert float(states.get("number.river_min_soc").state) <= float(
            states.get("number.river_max_soc").state
        )
        assert states.get("switch.grid_isolation").state == "off"

    asyncio.run(scenario())


def test_ecoflow_settings_seed_once_and_track_last_commanded_action() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        hass.states.async_set(
            "number.river_charge_speed", "640", {
                "min": 100, "max": 640, "step": 10,
                "unit_of_measurement": "W",
            }
        )
        entry = Entry({
            CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
            CONF_CHARGE_POWER_CONTROL: "number.river_charge_speed",
            CONF_ECOFLOW_CAPACITY_KWH: 0.286,
            CONF_ECOFLOW_CHARGE_POWER_W: 9999,
            CONF_ECOFLOW_DISCHARGE_POWER_W: 600,
        })
        coordinator = Fbp1200Coordinator(hass, entry)
        state = runtime()
        coordinator.store = StaticStore(state)

        await coordinator.async_initialize()
        assert coordinator.runtime.settings["capacity_kwh"] == 0.286
        assert coordinator.runtime.settings["charge_power_w"] == 640
        assert coordinator.runtime.settings["discharge_power_w"] == 600
        assert coordinator.runtime.ecoflow_setup_settings_applied

        coordinator.runtime.settings["capacity_kwh"] = 0.3
        await coordinator.async_initialize()
        assert coordinator.runtime.settings["capacity_kwh"] == 0.3
        coordinator.runtime.last_action = "battery"
        assert coordinator._observed_action() is Action.BATTERY

    asyncio.run(scenario())


def test_ecoflow_charge_power_setting_is_ignored_without_writable_device_range() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        entry = Entry({
            CONF_DEVICE_TYPE: DEVICE_ECOFLOW,
            CONF_CHARGE_POWER_CONTROL: "number.read_only_or_wrong_unit",
        })
        coordinator = Fbp1200Coordinator(HomeAssistant("/tmp"), entry)
        coordinator.runtime = runtime()
        original = coordinator.runtime.settings["charge_power_w"]

        await coordinator.async_set_setting("charge_power_w", 500)

        assert coordinator.runtime.settings["charge_power_w"] == original

    asyncio.run(scenario())


def test_direct_tcp_command_uses_allowlisted_client_and_updates_commanded_mode() -> None:
    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

        async def async_set_self_consumption(self) -> None:
            self.calls.append(("self_consumption",))

    state = runtime()
    direct = DirectClient()
    modes: list[str] = []

    async def save() -> None:
        return None

    adapter = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
        modes.append,
    )

    success, result = asyncio.run(
        adapter.async_command(Action.CHARGE, datetime.now(UTC), target_soc=90)
    )

    assert success
    assert "SOC limits read back" in result
    assert direct.calls == [("limits", 20, 90), ("mode", "Charge", 800, 20, 90)]
    assert modes == ["Charge"]


def test_direct_battery_reports_the_custom_slot_not_the_native_label() -> None:
    """The reported commanded mode must match what the local adapter actually
    writes: a load-capped fixed-power Discharge slot."""

    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

    state = runtime()
    direct = DirectClient()
    modes: list[str] = []

    async def save() -> None:
        return None

    adapter = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
        modes.append,
    )

    success, _result = asyncio.run(
        adapter.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=150
        )
    )

    assert success
    assert direct.calls == [("limits", 20, 90), ("mode", "Discharge", 100, 20, 90)]
    assert modes == ["Discharge"]


def test_configured_grid_isolation_switch_brackets_battery_mode() -> None:
    class DirectClient:
        def __init__(self, timeline: list[tuple[str, str]]) -> None:
            self.calls: list[tuple[object, ...]] = []
            self.timeline = timeline

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))
            self.timeline.append(("tcp", "Idle"))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))
            self.timeline.append(("tcp", mode))

    states = FakeStates(
        {"switch.fbp_grid_input": SimpleNamespace(state="on", attributes={})}
    )
    services = FakeServices(states)
    timeline = services.timeline
    hass = FakeHass(states, services)
    direct = DirectClient(timeline)
    state = runtime()

    async def save() -> None:
        return None

    configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
    control = LocalControlAdapter(
        hass, lambda: configured, lambda: state, save, lambda: direct
    )

    async def scenario() -> None:
        success, _ = await control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=150
        )
        assert success
        assert states.get("switch.fbp_grid_input").state == "off"
        assert direct.calls[-1][0:3] == ("mode", "Discharge", 100)

        success, _ = await control.async_command(
            Action.GRID, datetime.now(UTC), target_soc=90
        )
        assert success
        assert direct.calls[-1][0] == "grid_idle"
        assert states.get("switch.fbp_grid_input").state == "on"

    asyncio.run(scenario())
    assert timeline == [
        ("service", "turn_off"),
        ("tcp", "Discharge"),
        ("service", "turn_on"),
        ("tcp", "Idle"),
    ]
    assert [(domain, service) for domain, service, _ in services.calls] == [
        ("switch", "turn_off"),
        ("switch", "turn_on"),
    ]


@pytest.mark.parametrize("action", [Action.BATTERY, Action.GRID, Action.CHARGE])
@pytest.mark.parametrize("state_delay", [0, 0.005])
def test_command_completes_while_unrelated_home_assistant_work_is_pending(
    action, state_delay
) -> None:
    """A mode transition must not freeze polling after the grid plug changes."""
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant, callback

        hass = HomeAssistant("/tmp")
        pending = asyncio.Event()
        unrelated = hass.async_create_task(pending.wait(), "unrelated device update")
        state = runtime()
        calls = []

        class DirectClient:
            async def async_set_limits(self, minimum, maximum):
                calls.append(("limits", minimum, maximum))

            async def async_set_grid_idle(self, minimum, maximum):
                calls.append(("idle", minimum, maximum))

            async def async_set_mode(self, mode, power, **kwargs):
                calls.append(("mode", mode, power))

        @callback
        def change_switch(call):
            hass.loop.call_later(
                state_delay, hass.states.async_set,
                call.data["entity_id"], "on" if call.service == "turn_on" else "off"
            )

        @callback
        def change_number(call):
            entity_id = call.data["entity_id"]
            current = hass.states.get(entity_id)
            hass.loop.call_later(
                state_delay, hass.states.async_set,
                entity_id, call.data["value"], current.attributes,
            )

        @callback
        def change_mode(call):
            hass.loop.call_later(
                state_delay, hass.states.async_set,
                call.data["entity_id"], call.data["option"],
            )

        hass.services.async_register("switch", "turn_on", change_switch)
        hass.services.async_register("switch", "turn_off", change_switch)
        hass.services.async_register("number", "set_value", change_number)
        hass.services.async_register("select", "select_option", change_mode)
        hass.states.async_set("switch.fbp_grid_input", "on" if action is Action.BATTERY else "off")
        hass.states.async_set("number.fbp_min_soc", "5", {"min": 0, "max": 100})
        hass.states.async_set("number.fbp_max_soc", "90", {"min": 0, "max": 100})
        hass.states.async_set("select.fbp_mode", "Idle")

        async def save():
            return None

        configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
        control = LocalControlAdapter(
            hass, lambda: configured, lambda: state, save,
            (lambda: DirectClient()) if action is not Action.CHARGE else None,
        )
        try:
            async with asyncio.timeout(0.2):
                success, result = await control.async_command(
                    action, datetime.now(UTC), target_soc=90, load_w=150
                )
            assert success, result
            assert not unrelated.done()
            if action is Action.BATTERY:
                assert hass.states.get("switch.fbp_grid_input").state == "off"
                assert calls[-1] == ("mode", "Discharge", 100)
            elif action is Action.GRID:
                assert hass.states.get("switch.fbp_grid_input").state == "on"
                assert calls[-1] == ("idle", 20, 90)
            else:
                assert hass.states.get("select.fbp_mode").state == "Charge"
        finally:
            pending.set()
            await unrelated

    asyncio.run(scenario())


def test_unavailable_grid_isolation_inhibits_battery_discharge_without_crashing() -> None:
    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

    states = FakeStates(
        {"switch.fbp_grid_input": SimpleNamespace(state="unavailable", attributes={})}
    )
    services = FakeServices(states, apply_updates=False)
    direct = DirectClient()
    state = runtime()
    state.execution_enabled = True

    async def save() -> None:
        return None

    configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
    control = LocalControlAdapter(
        FakeHass(states, services), lambda: configured, lambda: state, save,
        lambda: direct,
    )

    success, result = asyncio.run(
        control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=150
        )
    )

    assert success
    assert "discharge inhibited" in result
    assert direct.calls == [("grid_idle", 20, 90)]
    assert state.execution_enabled


def test_hung_grid_switch_service_returns_failure_without_stalling_control() -> None:
    class HungServices(FakeServices):
        async def async_call(self, domain, service, data, **kwargs):
            self.calls.append((domain, service, data))
            await asyncio.Event().wait()

    async def scenario() -> None:
        states = FakeStates(
            {"switch.fbp_grid_input": SimpleNamespace(state="on", attributes={})}
        )
        services = HungServices(states)
        state = runtime()
        state.execution_enabled = True

        async def save():
            return None

        control = LocalControlAdapter(
            FakeHass(states, services),
            lambda: {CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"},
            lambda: state, save,
        )
        async with asyncio.timeout(1.5):
            assert not await control.async_set_grid_isolation(False)
        assert len(services.calls) == 3
        assert states.get("switch.fbp_grid_input").state == "on"
        assert state.execution_enabled

    asyncio.run(scenario())


def test_failed_battery_command_stops_output_and_restores_grid_path() -> None:
    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))
            raise RuntimeError("mode write failed")

    states = FakeStates(
        {"switch.fbp_grid_input": SimpleNamespace(state="on", attributes={})}
    )
    services = FakeServices(states)
    direct = DirectClient()
    state = runtime()
    state.execution_enabled = True

    async def save() -> None:
        return None

    configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
    control = LocalControlAdapter(
        FakeHass(states, services), lambda: configured, lambda: state, save,
        lambda: direct,
    )

    success, _ = asyncio.run(
        control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=150
        )
    )

    assert not success
    assert direct.calls == [
        ("limits", 20, 90),
        ("mode", "Discharge", 100, 20, 90),
        ("grid_idle", 20, 90),
    ]
    assert states.get("switch.fbp_grid_input").state == "on"
    assert state.execution_enabled


def test_direct_battery_discharge_is_capped_by_device_and_load() -> None:
    """A manual discharge never exceeds the device or current-load ceiling."""

    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            del minimum, maximum

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

    state = runtime()
    state.settings["discharge_power_w"] = 5000
    direct = DirectClient()

    async def save() -> None:
        return None

    control = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
    )

    success, _result = asyncio.run(
        control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=2000
        )
    )

    assert success
    assert direct.calls == [("mode", "Discharge", 1200, 20, 90)]


def test_battery_command_raises_the_native_minimum_to_the_arbitrage_reserve() -> None:
    """An energy-neutral planner reserve must be physically enforceable."""

    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

    state = runtime()
    state.settings["reserve_soc"] = 20
    direct = DirectClient()

    async def save() -> None:
        return None

    control = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
    )

    success, _result = asyncio.run(
        control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=150
        )
    )

    assert success
    assert direct.calls == [("limits", 20, 90), ("mode", "Discharge", 100, 20, 90)]


def test_direct_battery_discharge_clamps_to_the_device_setpoint_ceiling() -> None:
    """The inverter only accepts fixed-power discharge slots up to 1200 W; a
    larger requested power is clamped at the command boundary."""

    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            del minimum, maximum

        async def async_set_mode(self, mode, power, *, min_soc, max_soc) -> None:
            self.calls.append((mode, power))

    state = runtime()
    state.settings["discharge_power_w"] = 2000
    direct = DirectClient()

    async def save() -> None:
        return None

    control = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
    )

    success, _result = asyncio.run(
        control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=1600
        )
    )

    assert success
    assert direct.calls == [("Discharge", 1200)]


def test_direct_battery_fails_closed_without_load_telemetry() -> None:
    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            del minimum, maximum

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(self, mode, power, *, min_soc, max_soc) -> None:
            self.calls.append((mode, power))

    state = runtime()
    direct = DirectClient()

    async def save() -> None:
        return None

    control = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
    )

    success, _result = asyncio.run(
        control.async_command(Action.BATTERY, datetime.now(UTC), target_soc=90)
    )

    assert success
    assert direct.calls == [("grid_idle", 20, 90)]


def test_failed_grid_exit_keeps_the_native_reserve_protected() -> None:
    """A failed Idle command must not expose a prior Self-Gen reserve."""

    class DirectClient:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum: int, maximum: int) -> None:
            self.calls.append(("grid_idle", minimum, maximum))
            raise RuntimeError("Idle rejected")

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            self.calls.append(("mode", mode, power, min_soc, max_soc))

    state = runtime()
    state.execution_enabled = True
    direct = DirectClient()

    async def save() -> None:
        return None

    control = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        lambda: direct,
    )

    success, result = asyncio.run(
        control.async_command(Action.GRID, datetime.now(UTC), target_soc=90)
    )

    assert not success
    assert "local TCP command failed" in result
    assert direct.calls == [("grid_idle", 20, 90)]
    assert state.execution_enabled


def test_repeated_direct_command_does_not_consume_transition_budget() -> None:
    class DirectClient:
        async def async_set_limits(self, minimum: int, maximum: int) -> None:
            del minimum, maximum

        async def async_set_mode(
            self, mode: str, power: int, *, min_soc: int, max_soc: int
        ) -> None:
            del mode, power, min_soc, max_soc

        async def async_set_self_consumption(self) -> None:
            return None

    state = runtime()

    async def save() -> None:
        return None

    adapter = LocalControlAdapter(
        FakeHass(FakeStates({}), FakeServices(FakeStates({}))),
        config,
        lambda: state,
        save,
        DirectClient,
    )
    first = datetime(2026, 9, 21, 16, tzinfo=UTC)

    asyncio.run(adapter.async_command(Action.CHARGE, first, target_soc=90))
    asyncio.run(
        adapter.async_command(Action.CHARGE, first.replace(minute=1), target_soc=90)
    )

    assert state.transitions == [first.isoformat()]
    assert state.last_action_at == first.isoformat()


def test_command_disables_control_when_operating_mode_readback_is_stale() -> None:
    control, state, services, hass = adapter(apply_updates=False)
    hass.states.get("number.fbp_min_soc").state = "20"

    success, result = asyncio.run(
        control.async_command(Action.CHARGE, datetime.now(UTC), target_soc=90)
    )

    assert not success
    assert result == "mode read-back did not confirm Charge"
    assert any(domain == "select" for domain, _, _ in services.calls)
    assert not state.execution_enabled


def test_enabling_control_requires_commissioned_native_soc_controls() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry({"commissioned": True}))
        coordinator.async_request_refresh = _no_refresh

        with pytest.raises(ValueError, match="minimum and maximum SOC"):
            await coordinator.async_set_execution_enabled(True)

        assert not coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_control_requires_available_native_soc_controls() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        data = config()
        coordinator = Fbp1200Coordinator(hass, Entry(data))
        coordinator.async_request_refresh = _no_refresh

        hass.states.async_set("number.fbp_min_soc", "10", {"min": 0, "max": 100})
        with pytest.raises(ValueError, match="maximum SOC control is unavailable"):
            await coordinator.async_set_execution_enabled(True)

        assert not coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_control_requires_native_bounds_for_all_configured_soc_targets() -> (
    None
):
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        data = config()
        coordinator = Fbp1200Coordinator(hass, Entry(data))
        coordinator.async_request_refresh = _no_refresh
        hass.states.async_set("number.fbp_min_soc", "10", {"min": 0, "max": 100})
        hass.states.async_set("number.fbp_max_soc", "80", {"min": 0, "max": 80})

        with pytest.raises(ValueError, match="cannot accept configured"):
            await coordinator.async_set_execution_enabled(True)

        assert not coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_control_requires_native_bounds_for_the_arbitrage_reserve() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry(config()))
        coordinator.async_request_refresh = _no_refresh
        hass.states.async_set("number.fbp_min_soc", "10", {"min": 0, "max": 15})
        hass.states.async_set("number.fbp_max_soc", "90", {"min": 0, "max": 100})

        with pytest.raises(ValueError, match="cannot accept configured 20%"):
            await coordinator.async_set_execution_enabled(True)

        assert not coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_control_requires_native_bounds_for_the_emergency_minimum() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry(config()))
        coordinator.async_request_refresh = _no_refresh
        hass.states.async_set("number.fbp_min_soc", "20", {"min": 15, "max": 100})
        hass.states.async_set("number.fbp_max_soc", "90", {"min": 0, "max": 100})

        with pytest.raises(ValueError, match="cannot accept configured 10%"):
            await coordinator.async_set_execution_enabled(True)

        assert not coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_control_accepts_commissioned_reachable_native_soc_controls() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry(config()))
        coordinator.store = StaticStore(RuntimeState())
        coordinator.async_request_refresh = _no_refresh
        hass.states.async_set("number.fbp_min_soc", "10", {"min": 0, "max": 100})
        hass.states.async_set("number.fbp_max_soc", "90", {"min": 0, "max": 100})

        await coordinator.async_set_execution_enabled(True)

        assert coordinator.runtime.execution_enabled

    asyncio.run(scenario())


def test_enabling_direct_control_keeps_transition_history_as_diagnostics() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(
            hass, Entry({"host": "192.168.30.90", "commissioned": True})
        )
        coordinator.store = StaticStore(RuntimeState())
        coordinator.async_request_refresh = _no_refresh
        coordinator.async_soc_control_problems = _no_soc_control_problems
        coordinator._direct_load_problem = lambda: None
        first = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=4)
        coordinator.runtime.transitions = [
            (first + timedelta(minutes=minute)).isoformat() for minute in range(4)
        ]

        await coordinator.async_set_execution_enabled(True)

        assert coordinator.runtime.execution_enabled
        assert len(coordinator.runtime.transitions) == 4

    asyncio.run(scenario())


def test_restart_preserves_persisted_control_without_native_soc_controls() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry({"commissioned": True}))
        persisted = RuntimeState(execution_enabled=True)
        store = StaticStore(persisted)
        coordinator.store = store

        await coordinator.async_initialize()

        assert coordinator.runtime.execution_enabled
        assert coordinator._startup_control_gate_reason is not None

    asyncio.run(scenario())


def test_direct_restart_preserves_control_until_fresh_telemetry_validates_it() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(
            hass, Entry({"host": "192.168.30.90", "commissioned": True})
        )
        persisted = RuntimeState(execution_enabled=True)
        store = StaticStore(persisted)
        coordinator.store = store

        await coordinator.async_initialize()

        assert coordinator.runtime.execution_enabled
        assert store.saved  # Learner provenance is migrated before validation.
        assert coordinator._startup_control_gate_reason is not None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "interrupt", ["timeout", "fault", "outage", "pending_safe", "native_bounds"]
)
@pytest.mark.parametrize("failure", ["disconnect", "soc_spike"])
def test_transient_local_tcp_loss_leaves_controls_untouched(
    monkeypatch, interrupt, failure,
) -> None:
    """Even frequent refreshes must not switch mains or reload during the grace."""
    import house_battery.coordinator as coordinator_module

    start = datetime(2026, 11, 3, 18, 18, 30, tzinfo=UTC)
    fixed_now = start
    native_minimum = "20"

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    class InterruptedClient:
        async def async_snapshot(self):
            if failure == "disconnect":
                raise LocalProtocolError("temporary disconnect")
            return replace(_snapshot(0, 0, 250), soc=0)

        async def async_read_controls(self):
            return {"3023": native_minimum, "3024": "90"}

    async def scenario():
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry({
            "host": "192.168.30.90", "commissioned": True,
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
            CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input",
            "fault_entity": "binary_sensor.battery_fault",
        }))
        coordinator.local_client = InterruptedClient()
        coordinator._local_telemetry_validator.validate(
            replace(_snapshot(0, 250, 250), soc=38), start - timedelta(seconds=71)
        )
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator.runtime.execution_enabled = True
        coordinator._startup_guard_passed = True
        hass.states.async_set("binary_sensor.grid_available", "on")
        hass.states.async_set("binary_sensor.battery_fault", "off")
        hass.states.async_set("switch.fbp_grid_input", "off")
        writes = []

        async def command(*args, **kwargs):
            writes.append("inverter")
            return True, "safe"

        async def isolation(*args, **kwargs):
            writes.append("mains")
            return True

        coordinator.actuator.async_command = command
        coordinator.actuator.async_set_grid_isolation = isolation
        nonlocal fixed_now, native_minimum
        for elapsed in (0, 1, 30, 61, 75, 119):
            fixed_now = start + timedelta(seconds=elapsed)
            status = await coordinator._async_update_data()
            assert status["system_state"] == "RECOVERING"
            assert status["execution_enabled"]
            assert status["soc"] is None
            assert status["battery_output_power_w"] is None
            assert not writes, "a transient unknown state changed battery controls"
            assert not coordinator._recovery_reload_scheduled
        if interrupt == "fault":
            hass.states.async_set("binary_sensor.battery_fault", "on")
        elif interrupt == "outage":
            hass.states.async_set("binary_sensor.grid_available", "off")
        elif interrupt == "pending_safe":
            coordinator.runtime.pending_safe = True
        elif interrupt == "native_bounds":
            native_minimum = "100"
        else:
            fixed_now = start + timedelta(seconds=120)
        status = await coordinator._async_update_data()
        if interrupt == "native_bounds" and failure == "disconnect":
            assert status["system_state"] == "RECOVERING"
            assert not writes
            return
        assert status["system_state"] == (
            "OUTAGE" if interrupt == "outage" else
            "RECOVERING" if interrupt == "pending_safe" else "DEGRADED"
        )
        assert writes == ["inverter"]
        assert coordinator._recovery_reload_scheduled == (
            interrupt == "timeout" and failure == "disconnect"
        )

    monkeypatch.setattr(coordinator_module, "datetime", FrozenDatetime)
    asyncio.run(scenario())


def test_transient_local_tcp_loss_pauses_writes_without_disabling_control() -> None:
    """A short local-network loss must not require manual re-authorisation."""

    class UnavailableDirectClient:
        async def async_snapshot(self) -> FbpLocalSnapshot:
            raise LocalProtocolError("connection refused")

        async def async_read_controls(self) -> dict[str, str]:
            raise AssertionError("controls must not be read after a failed snapshot")

    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        data = {
            "host": "192.168.30.90",
            "commissioned": True,
            CONF_GRID_IMPORT_POWER: "sensor.grid_import",
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
        }
        coordinator = Fbp1200Coordinator(hass, Entry(data))
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator.local_client = UnavailableDirectClient()
        coordinator.runtime.execution_enabled = True
        hass.states.async_set("sensor.grid_import", "500")
        hass.states.async_set("binary_sensor.grid_available", "on")
        safe_calls: list[datetime] = []

        async def force_safe(now: datetime) -> str:
            safe_calls.append(now)
            return "safe command requested"

        coordinator._force_safe_if_needed = force_safe
        coordinator._local_tcp_unavailable_since = datetime.now(UTC) - timedelta(
            seconds=30
        )

        recovering = await coordinator._async_update_data()

        assert recovering["system_state"] == "RECOVERING"
        assert not recovering["healthy"]
        assert recovering["execution_enabled"]
        assert recovering["local_tcp_recovery_remaining_seconds"] > 0
        assert not safe_calls
        assert "Local TCP recovery in progress" in recovering["health_problems"][0]

        coordinator._local_tcp_unavailable_since = datetime.now(UTC) - timedelta(
            minutes=2
        )
        degraded = await coordinator._async_update_data()

        assert degraded["system_state"] == "DEGRADED"
        assert degraded["execution_enabled"]
        assert len(safe_calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("published_target", [90, 100])
def test_charge_plan_resumes_after_disconnect_across_price_boundary(
    monkeypatch, published_target: float,
) -> None:
    """A missed poll must retain the published charge ceiling and resume fresh."""
    import house_battery.coordinator as coordinator_module

    boundary = datetime(2026, 10, 22, 3, tzinfo=UTC)
    fixed_now = boundary - timedelta(seconds=4)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    class FlakyClient:
        unavailable = False

        async def async_snapshot(self) -> FbpLocalSnapshot:
            if self.unavailable:
                raise LocalProtocolError("temporary disconnect")
            return replace(_snapshot(1100, 0, 250), soc=87)

        async def async_read_controls(self) -> dict[str, str]:
            # The device can reconnect in idle; the held plan still owns this interval.
            return {
                "3000": "1", "3003": "1,0,0,0", "3030": "1",
                "3023": "10", "3024": "100",
            }

    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(hass, Entry({
            "host": "192.168.30.90", "commissioned": True,
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
        }))
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator._startup_guard_passed = True
        coordinator.runtime.execution_enabled = True
        coordinator.runtime.opportunistic_charging_enabled = True
        coordinator.runtime.settings.update({"reserve_soc": 10, "absolute_min_soc": 5})
        client = FlakyClient()
        coordinator.local_client = client
        hass.states.async_set("binary_sensor.grid_available", "on")
        prices = [1.1, 1.15, 1.2] + [4.0] * 8
        price_slots = [PriceSlot(
            boundary + timedelta(minutes=15 * (index - 1)),
            boundary + timedelta(minutes=15 * index), price,
            expected_load_wh=62.5 if index < 3 else 200,
        ) for index, price in enumerate(prices)]
        coordinator._price_slots = lambda now: price_slots
        coordinator._extreme_price_ratio = 0.0
        coordinator._extreme_price_is_extreme = False
        published = tuple(PlannedSlot(
            start=s.start, end=s.end, action=Action.CHARGE,
            price=s.price, expected_load_wh=62.5, grid_import_wh=250,
            battery_charge_wh=150, battery_discharge_wh=0,
            soc_start=87, soc_end=100, interval_cost_dkk=.2,
            baseline_cost_dkk=.1, reason="published charge",
            charge_target_soc=published_target,
        ) for s in price_slots[:2])
        coordinator.runtime.daily_plan = DailyPlan(date="2026-10-22", slots=published)
        commands = []

        async def capture_command(action, now, **kwargs):
            commands.append((action, kwargs["target_soc"]))
            return True, "acknowledged"

        coordinator.actuator.async_command = capture_command
        active = await coordinator._async_update_data()
        assert active["executable_slot"]["action"] == "charge"
        assert commands == [(Action.CHARGE, published_target)]
        saved = coordinator.runtime.daily_plan.as_dict()
        next_target = coordinator.runtime.daily_plan.slot_at(
            boundary + timedelta(seconds=1)
        ).charge_target_soc
        assert next_target is not None and 90 < next_target <= 100
        assert next_target == int(next_target)

        nonlocal fixed_now
        fixed_now = boundary + timedelta(seconds=1)
        client.unavailable = True
        recovering = await coordinator._async_update_data()
        assert recovering["system_state"] == "RECOVERING"
        assert recovering["soc"] is None
        assert recovering["execution_enabled"]
        assert coordinator.runtime.daily_plan.as_dict() == saved
        assert len(commands) == 1

        fixed_now = boundary + timedelta(seconds=8)
        client.unavailable = False
        resumed = await coordinator._async_update_data()
        assert resumed["system_state"] == "ACTIVE"
        assert resumed["healthy"]
        assert coordinator._local_tcp_unavailable_since is None
        assert coordinator._consecutive_local_failures == 0
        assert not coordinator._recovery_reload_scheduled
        assert resumed["executable_slot"]["action"] == "charge"
        assert resumed["plan"]["slots"][0]["action"] == "charge"
        assert resumed["plan"]["slots"][0]["soc_end"] > 90
        assert commands == [(Action.CHARGE, published_target), (Action.CHARGE, next_target)]

    monkeypatch.setattr(coordinator_module, "datetime", FrozenDatetime)
    asyncio.run(scenario())


def test_direct_load_history_is_reset_when_migrating_legacy_source() -> None:
    async def scenario() -> None:
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant("/tmp")
        coordinator = Fbp1200Coordinator(
            hass,
            Entry(
                {
                    "host": "192.168.30.90",
                }
            ),
        )
        persisted = RuntimeState(load_learner_source="direct:smart_load")
        persisted.load_learner.recent_w = 442
        store = StaticStore(persisted)
        coordinator.store = store

        await coordinator.async_initialize()

        assert (            coordinator.runtime.load_learner_source
            == DIRECT_LOAD_SOURCE
        )
        assert not coordinator.runtime.load_learner.recent_w
        assert store.saved

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "soc,load_w,can_discharge",
    [(0, 0, False), (10, 250, False), (20, 250, False), (50, 0, False),
     (21, 250, False), (23, 250, False), (30, 250, True)],
)
@pytest.mark.parametrize("override", ["auto", "battery"])
@pytest.mark.parametrize("reserve_soc,emergency_soc", [(10, 5), (20, 10), (60, 40)])
def test_unusable_battery_restores_grid_despite_published_discharge(
    monkeypatch, soc: float, load_w: float, can_discharge: bool, override: str,
    reserve_soc: float, emergency_soc: float,
) -> None:
    """Physical reserve/no-output limits must beat held and forced battery mode."""
    import house_battery.coordinator as coordinator_module

    soc = min(100, max(0, soc + reserve_soc - 20))
    fixed_now = datetime(2026, 10, 22, 12, 5, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    class DirectClient:
        def __init__(self) -> None:
            self.calls = []

        async def async_snapshot(self):
            return replace(_snapshot(0, 0, load_w), soc=soc)

        async def async_read_controls(self):
            return {
                "3000": "1", "3003": "1,0,0,0", "3030": "1",
                "3023": "20", "3024": "90",
            }

        async def async_set_limits(self, minimum, maximum):
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum, maximum):
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(self, mode, power, **kwargs):
            self.calls.append(("mode", mode, power))

    async def scenario() -> None:
        from homeassistant.core import HomeAssistant, callback

        hass = HomeAssistant("/tmp")

        @callback
        def change_switch(call):
            hass.states.async_set(
                call.data["entity_id"], "on" if call.service == "turn_on" else "off"
            )

        hass.services.async_register("switch", "turn_on", change_switch)
        hass.services.async_register("switch", "turn_off", change_switch)
        hass.states.async_set("switch.fbp_grid_input", "off")
        hass.states.async_set("binary_sensor.grid_available", "on")
        coordinator = Fbp1200Coordinator(hass, Entry({
            "host": "192.168.30.90", "commissioned": True,
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
            CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input",
        }))
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator._startup_guard_passed = True
        coordinator.runtime.execution_enabled = True
        coordinator.runtime.override_action = override
        coordinator.runtime.settings.update({
            "reserve_soc": reserve_soc, "absolute_min_soc": emergency_soc,
        })
        client = DirectClient()
        coordinator.local_client = client
        # A confirmed empty battery is valid telemetry after the initial warmup.
        coordinator._local_telemetry_validator.validate(
            await client.async_snapshot(), fixed_now - timedelta(minutes=1)
        )
        start = fixed_now.replace(minute=0)
        prices = [PriceSlot(
            start + timedelta(minutes=15 * index),
            start + timedelta(minutes=15 * (index + 1)), price,
            expected_load_wh=62.5,
        ) for index, price in enumerate([4.0, 4.0, 1.0, 1.0])]
        coordinator._price_slots = lambda now: prices
        coordinator._extreme_price_ratio = 0.0
        coordinator._extreme_price_is_extreme = False
        published = PlannedSlot(
            start=start, end=start + timedelta(minutes=15), action=Action.BATTERY,
            price=4, expected_load_wh=62.5, grid_import_wh=0,
            battery_charge_wh=0, battery_discharge_wh=62.5,
            soc_start=30, soc_end=20, interval_cost_dkk=0,
            baseline_cost_dkk=.25, reason="published battery interval",
        )
        coordinator.runtime.daily_plan = DailyPlan(date="2026-10-22", slots=(published,))

        status = await coordinator._async_update_data()

        assert status["system_state"] == "ACTIVE"
        assert status["healthy"]
        assert hass.states.get("switch.fbp_grid_input").state == (
            "off" if can_discharge else "on"
        ), (
            f"SOC={soc}, load={load_w}, override={override}: grid remains isolated; "
            f"commands={client.calls}, executable={status['executable_slot']}"
        )
        assert any(
            call[:2] == ("mode", "Discharge") for call in client.calls
        ) is can_discharge
        assert coordinator.runtime.execution_enabled

    monkeypatch.setattr(coordinator_module, "datetime", FrozenDatetime)
    asyncio.run(scenario())


@pytest.mark.parametrize("load_w", [None, 0, 25, 50, 1000, float("nan"), float("inf")])
@pytest.mark.parametrize("initial_grid_state", ["off", "on"])
def test_unusable_discharge_load_restores_grid_without_isolating_it(
    load_w: float | None, initial_grid_state: str,
) -> None:
    """An Idle/0 W fallback must leave the connected load supplied by mains."""
    class DirectClient:
        def __init__(self) -> None:
            self.calls = []

        async def async_set_limits(self, minimum, maximum):
            self.calls.append(("limits", minimum, maximum))

        async def async_set_grid_idle(self, minimum, maximum):
            self.calls.append(("grid_idle", minimum, maximum))

        async def async_set_mode(self, mode, power, **kwargs):
            self.calls.append(("mode", mode, power))

    states = FakeStates({
        "switch.fbp_grid_input": SimpleNamespace(state=initial_grid_state, attributes={}),
    })
    services = FakeServices(states)
    state = runtime()
    state.execution_enabled = True
    direct = DirectClient()

    async def save():
        return None

    configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
    control = LocalControlAdapter(
        FakeHass(states, services), lambda: configured, lambda: state, save,
        lambda: direct,
    )

    success, result = asyncio.run(control.async_command(
        Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=load_w,
    ))

    assert success, result
    assert states.get("switch.fbp_grid_input").state == "on"
    assert direct.calls == [("grid_idle", 20, 90)]
    assert not any(service == "turn_off" for _, service, _ in services.calls)
    assert state.last_action == Action.GRID.value
    assert state.execution_enabled


def test_unusable_discharge_reports_failed_grid_restore_and_keeps_retrying(
    monkeypatch,
) -> None:
    """An unavailable plug must not report a successful zero-output handoff."""
    monkeypatch.setattr("house_battery.actuator._GRID_SWITCH_RETRY_DELAY_SECONDS", 0)
    states = FakeStates({
        "switch.fbp_grid_input": SimpleNamespace(state="off", attributes={}),
    })
    services = FakeServices(states, apply_updates=False)
    state = runtime()
    state.execution_enabled = True
    calls = []

    class DirectClient:
        async def async_set_grid_idle(self, minimum, maximum):
            calls.append(("grid_idle", minimum, maximum))

    async def save():
        return None

    configured = {**config(), CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input"}
    control = LocalControlAdapter(
        FakeHass(states, services), lambda: configured, lambda: state, save,
        DirectClient,
    )

    async def scenario():
        success, result = await control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=0,
        )
        assert not success
        assert "did not confirm on" in result
        assert calls == [("grid_idle", 20, 90)]
        assert len(services.calls) == 3
        assert state.execution_enabled

        # Once the grid plug recovers, the same authorization restores supply.
        services.apply_updates = True
        success, result = await control.async_command(
            Action.BATTERY, datetime.now(UTC), target_soc=90, load_w=0,
        )
        assert success, result
        assert states.get("switch.fbp_grid_input").state == "on"
        assert calls == [("grid_idle", 20, 90), ("grid_idle", 20, 90)]
        assert state.execution_enabled

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "pause", ["startup_waiting", "first_refresh_low_soc"],
)
@pytest.mark.parametrize("reserve_soc,emergency_soc", [(10, 5), (20, 5), (60, 40)])
def test_paused_inverter_writes_still_restore_grid_supply(
    monkeypatch, pause, reserve_soc: float, emergency_soc: float,
) -> None:
    """Pausing inverter writes must not leave an empty battery's mains isolated."""
    import house_battery.coordinator as coordinator_module

    fixed_now = datetime(2026, 10, 22, 12, 5, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    class DirectClient:
        async def async_snapshot(self):
            return replace(_snapshot(0, 0, 250), soc=10)

        async def async_read_controls(self):
            return {
                "3000": "1", "3003": "1,0,0,0", "3030": "1",
                "3023": "20", "3024": "90",
            }

    async def scenario():
        from homeassistant.core import HomeAssistant, callback

        hass = HomeAssistant("/tmp")

        @callback
        def change_switch(call):
            hass.states.async_set(
                call.data["entity_id"], "on" if call.service == "turn_on" else "off"
            )

        hass.services.async_register("switch", "turn_on", change_switch)
        hass.states.async_set("switch.fbp_grid_input", "off")
        hass.states.async_set(
            "binary_sensor.grid_available", "unknown" if pause == "startup_waiting" else "on"
        )
        coordinator = Fbp1200Coordinator(hass, Entry({
            "host": "192.168.30.90", "commissioned": True,
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
            CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input",
        }))
        coordinator.local_client = DirectClient()
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator.runtime.execution_enabled = True
        coordinator.runtime.settings.update({
            "reserve_soc": reserve_soc, "absolute_min_soc": emergency_soc,
        })
        if pause == "startup_waiting":
            coordinator._startup_control_gate_reason = "post-restart validation pending"
        start = fixed_now.replace(minute=0)
        prices = [PriceSlot(
            start + timedelta(minutes=15 * index),
            start + timedelta(minutes=15 * (index + 1)), price,
            expected_load_wh=62.5,
        ) for index, price in enumerate([4.0, 4.0, 1.0, 1.0])]
        coordinator._price_slots = lambda now: prices
        coordinator._extreme_price_ratio = 0.0
        coordinator._extreme_price_is_extreme = False
        commands = []

        async def capture_inverter_command(action, now, **kwargs):
            commands.append(action)
            return True, "unexpected inverter write"

        coordinator.actuator.async_command = capture_inverter_command

        status = await coordinator._async_update_data()

        assert hass.states.get("switch.fbp_grid_input").state == "on", pause
        assert not commands, "inverter writes must remain paused"
        assert status["execution_enabled"]
        if pause == "startup_waiting":
            assert status["system_state"] == "BOOTSTRAP"

    monkeypatch.setattr(coordinator_module, "datetime", FrozenDatetime)
    asyncio.run(scenario())


@pytest.mark.parametrize("reserve_soc,emergency_soc", [(10, 5), (20, 10), (60, 40)])
@pytest.mark.parametrize("grid_state", ["on", "off", "unknown", "unavailable"])
@pytest.mark.parametrize("failure", ["missing_prices", "battery_fault"])
@pytest.mark.parametrize("soc_offset", [-1, 0, 1])
@pytest.mark.parametrize("override", ["auto", "battery"])
def test_safety_floor_is_emergency_only_during_confirmed_outage(
    reserve_soc: float, emergency_soc: float, grid_state: str,
    failure: str, soc_offset: float, override: str,
) -> None:
    """Data failures must not release the emergency reserve for ordinary use."""
    class DirectClient:
        def __init__(self):
            self.calls = []

        async def async_snapshot(self):
            return replace(_snapshot(0, 0, 250), soc=emergency_soc + soc_offset)

        async def async_read_controls(self):
            return {
                "3000": "1", "3003": "1,0,0,0", "3030": "1",
                "3023": "10", "3024": "90",
            }

        async def async_set_grid_idle(self, minimum, maximum):
            self.calls.append(("grid_idle", minimum, maximum))

    async def scenario():
        from homeassistant.core import HomeAssistant, callback

        hass = HomeAssistant("/tmp")

        @callback
        def change_switch(call):
            hass.states.async_set(call.data["entity_id"], "on")

        hass.services.async_register("switch", "turn_on", change_switch)
        hass.states.async_set("switch.fbp_grid_input", "off")
        hass.states.async_set("binary_sensor.grid_available", grid_state)
        hass.states.async_set(
            "binary_sensor.battery_fault", "on" if failure == "battery_fault" else "off"
        )
        coordinator = Fbp1200Coordinator(hass, Entry({
            "host": "192.168.30.90", "commissioned": True,
            CONF_GRID_AVAILABLE: "binary_sensor.grid_available",
            CONF_GRID_ISOLATION_SWITCH: "switch.fbp_grid_input",
            "fault_entity": "binary_sensor.battery_fault",
        }))
        coordinator.store = StaticStore(coordinator.runtime)
        coordinator._startup_guard_passed = True
        coordinator.runtime.execution_enabled = True
        coordinator.runtime.override_action = override
        coordinator.runtime.settings.update({
            "reserve_soc": reserve_soc, "absolute_min_soc": emergency_soc,
        })
        client = DirectClient()
        coordinator.local_client = client
        coordinator._price_slots = lambda now: []
        coordinator._extreme_price_ratio = 0.0
        coordinator._extreme_price_is_extreme = False

        status = await coordinator._async_update_data()

        assert hass.states.get("switch.fbp_grid_input").state == "on"
        expected_minimum = emergency_soc if grid_state == "off" else reserve_soc
        assert client.calls == [("grid_idle", expected_minimum, 90)], (
            f"grid={grid_state}, failure={failure}, actual SOC={emergency_soc + soc_offset}: "
            f"safety command exposed the wrong reserve: {client.calls}"
        )
        assert status["system_state"] == ("OUTAGE" if grid_state == "off" else "DEGRADED")
        assert coordinator.runtime.execution_enabled

    asyncio.run(scenario())


async def _no_refresh() -> None:
    """Prevent update scheduling; this test targets the control-enable seam only."""


async def _no_soc_control_problems() -> list[str]:
    """Treat native direct SOC controls as reachable for the recovery seam."""
    return []
