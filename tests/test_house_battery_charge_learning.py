"""Charge calibration from consecutive, verified automatic charging periods."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components"))

from house_battery.charge_learning import ChargeLearning

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def observe_run(model, day, *, load=200, measured=True, start=30, temp=None, scale=1, scope="a"):
    for minute in range(11):
        model.observe(
            NOW + timedelta(days=day, minutes=minute), scope=scope,
            soc=start + minute * .5 * scale, target=100,
            load_w=load, setpoint_w=1200, temperature=temp,
            capacity_wh=3600, efficiency=.81,
            input_w=load + 1200 * scale if measured else None,
            ac_limit_w=2400,
        )


def test_soc_only_calibration_is_read_only():
    model = ChargeLearning()
    for day in range(5):
        observe_run(model, day, measured=False)
    report = model.summary(NOW + timedelta(days=5), None)
    assert report["samples"] == 10
    assert report["observed_gain_pct_per_hour"] == pytest.approx(30)
    assert report["predicted_gain_pct_per_hour"] == pytest.approx(25)
    assert report["semantics"] == "unverified"


def test_independent_ac_meter_requires_diverse_load_and_later_confirmation():
    model = ChargeLearning()
    for day in range(4):
        observe_run(model, day)
    assert model.summary(NOW + timedelta(days=4), None)["semantics"] == "unverified"
    for day in range(4, 8):
        observe_run(model, day, load=400 if day % 2 else 200)
    assert model.summary(NOW + timedelta(days=8), None)["semantics"] == "charge_only"
    assert model.summary(NOW + timedelta(days=45), None)["semantics"] == "unverified"


def test_curve_and_temperature_are_independent_and_survive_restart():
    model = ChargeLearning()
    for day in range(6):
        observe_run(model, day, temp=21, load=200 if day % 2 else 400)
        observe_run(model, day + .25, temp=21, start=80, scale=.6)
        observe_run(model, day + .5, temp=2, scale=.5)
    restored = ChargeLearning.from_dict(model.as_dict())
    later = NOW + timedelta(days=7)
    assert restored.summary(later, 20)["charge_fractions"] == {0: 1, 80: .6}
    assert restored.summary(later, 0)["charge_fractions"] == {0: .5}
    assert restored.summary(later, None)["charge_fractions"] == {}
    restored.configure("different")
    assert restored.summary(later, 20)["samples"] == 0


def test_planning_and_replay_integrate_through_a_taper_boundary():
    from house_battery.capabilities import ControlCapabilities
    from house_battery.models import PlannerSettings, PriceSlot
    from house_battery.planner import optimize
    from house_battery.replay import ReplayHistory
    from house_battery.replay_model import evaluate_policies

    caps = ControlCapabilities(charge_power_semantics="charge_only", ac_input_limit_w=1500,
                               charge_curve=((80, .5),))
    settings = PlannerSettings(1000, 0, 100, 1000, 800, 1, 0, 0, 0, control_capabilities=caps)
    end = NOW + timedelta(minutes=15)
    slots = [PriceSlot(NOW, end, -1, 100)]
    plan = optimize(slots, now=NOW, soc=75, settings=settings)
    # First 50 Wh in three minutes, then 100 Wh in twelve minutes.
    assert plan.slots[0].battery_charge_wh == pytest.approx(150)
    history = ReplayHistory()
    from house_battery.models import Action
    history.record(NOW, slots=slots, settings=settings, soc=75, current_action=Action.GRID, scope="a")
    history.record_actual({"start": NOW.isoformat(), "end": end.isoformat(), "load_wh": 100,
                           "covered_seconds": 900, "price": -1, "quality": "good"})
    result = evaluate_policies(ReplayHistory.from_dict(history.as_dict()), settlement_price_dkk_per_kwh=1)
    assert result["policies"]["current"]["charge_kwh"] == pytest.approx(.15)


def test_calibration_needs_opt_in_and_current_meter_and_preserves_commands():
    import asyncio

    from house_battery.runtime import RuntimeState
    from test_house_battery_cutoff_gate import coordinator

    async def scenario():
        coord, _, hass, _ = await coordinator()
        coord.entry.options = {"battery_input_meter_entity": "sensor.input_w"}
        hass.states.async_set("sensor.input_w", "300", {"unit_of_measurement": "W"})
        coord.runtime.settings.update(capacity_kwh=3.6, charge_power_w=1200)
        data = await coord._async_update_data()
        assert not data["charge_calibration"]["active"]
        model = coord.runtime.charge_learning
        for day in range(6):
            observe_run(model, day + (datetime.now(UTC) - NOW).days - 7, scope=model.scope, load=200 if day % 2 else 400)
        coord.runtime.charge_learning = RuntimeState.from_dict(coord.runtime.as_dict()).charge_learning
        data = await coord._async_update_data()
        assert data["charge_calibration"]["semantics"] == "charge_only"
        assert not data["charge_calibration"]["active"]
        coord.entry.options["use_charge_calibration"] = True
        data = await coord._async_update_data()
        assert data["charge_calibration"]["active"]
        assert data["control_capabilities"]["charge_power_semantics"] == "charge_only"
        assert data["control_capabilities"]["maximum_setpoint_w"] == 1200
        hass.states.async_remove("sensor.input_w")
        data = await coord._async_update_data()
        assert not data["charge_calibration"]["active"]
        assert data["control_capabilities"]["charge_power_semantics"] == "unverified_custom_charge_setpoint"

    asyncio.run(scenario())


def test_charge_model_rejects_meter_inconsistent_with_soc_or_missing_telemetry():
    model = ChargeLearning()
    for day in range(6):
        for minute in range(11):
            load = 200 if day % 2 else 400
            model.observe(
                NOW + timedelta(days=day, minutes=minute), scope="a",
                soc=30 + minute * .2, target=90, setpoint_w=1200, load_w=load,
                capacity_wh=3600, efficiency=.81, temperature=None,
                input_w=1200 + load, ac_limit_w=2400,
            )
    assert model.summary(NOW + timedelta(days=6), None)["semantics"] == "unverified"


def test_runtime_forecast_distinguishes_beyond_horizon_and_incomplete_load():
    from house_battery.forecast_runtime import forecast_runtime
    from house_battery.models import PlannerSettings

    settings = PlannerSettings(1000, 10, 90, 1000, 800, .81, 0, 0, 0)
    assert forecast_runtime(NOW, 50, settings, [], lambda *args: (0, 0)) == {
        "status": "beyond_forecast", "minimum_hours": 72, "hours": None,
    }
    assert forecast_runtime(NOW, 50, settings, [], lambda *args: None)["status"] == "missing_load"
    assert forecast_runtime(NOW, 10, settings, [], lambda *args: None)["hours"] == 0


def test_grid_plus_load_does_not_get_counted_twice_for_combined_setpoint():
    model = ChargeLearning()
    for day in range(6):
        load = 200 if day % 2 else 400
        observe_run(model, day, load=load, scale=(1200 - load) / 1200)
    report = model.summary(NOW + timedelta(days=6), None)
    assert report["semantics"] == "combined"
    assert report["charge_fractions"] == {0: 1}


def test_missing_samples_do_not_bridge_charge_sessions():
    model = ChargeLearning()
    for minute in [0, 1, 2, 5, 6, 7]:
        model.observe(
            NOW + timedelta(minutes=minute), scope="a",
            soc=20 + minute, target=90, setpoint_w=1200, load_w=200,
            temperature=None, capacity_wh=1800, efficiency=.81,
            input_w=1400, ac_limit_w=2400,
        )
    assert model.summary(NOW + timedelta(minutes=8), None)["samples"] == 0


def test_tuning_runs_in_background_only_when_adaptive_and_leaves_settings_alone():
    import asyncio

    from house_battery.models import PlannerSettings, PriceSlot
    from test_house_battery_cutoff_gate import coordinator

    async def scenario():
        coord, _, _, _ = await coordinator()
        start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(days=7)
        history = coord.runtime.replay_history
        settings = PlannerSettings(200, 0, 100, 400, 200, 1, 0, .5, 0)
        for i in range(130):
            at = start + timedelta(hours=i)
            end = at + timedelta(hours=1)
            history.record(at, slots=[PriceSlot(at, end, 2, 75)], soc=50, settings=settings, scope="abc")
            history.record_actual({"start": at.isoformat(), "end": end.isoformat(), "load_wh": 75,
                                   "covered_seconds": 3600, "price": 2, "quality": "good", "scope": "abc"})
        manual = dict(coord.runtime.settings)
        assert (await coord._async_update_data())["policy_tuning"]["status"] == "disabled"
        await coord.async_set_adaptive_enabled(True)
        assert (await coord._async_update_data())["policy_tuning"]["status"] == "evaluating"
        await coord.hass.async_block_till_done()
        report = (await coord._async_update_data())["policy_tuning"]
        assert report["status"] == "learning"
        assert not report["applied"]
        assert coord.runtime.settings == manual

    asyncio.run(scenario())
