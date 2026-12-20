"""Constants for the House Battery integration."""

from datetime import timedelta

DOMAIN = "house_battery"
NAME = "House Battery"
CONF_DEVICE_TYPE = "device_type"
DEVICE_FOSSIBOT = "fossibot"
DEVICE_ECOFLOW = "ecoflow"
DEVICE_ENTITY_CONTROLS = "home_assistant_entities"
PLATFORMS = ["sensor", "binary_sensor", "number", "switch", "button", "select"]
UPDATE_INTERVAL = timedelta(minutes=1)
# The HA Store *major* version deliberately stays at 1 across the schema-v2
# rewrite. HA 2026.x has no ``migrate_func`` on its Store, so bumping the
# major version would activate HA's own storage-migration path, which raises
# ``NotImplementedError`` (and, on a version mismatch, refuses to read the data
# at all) - i.e. upgrading a user would lose access to their state entirely.
# Instead the payload's ``schema_version`` field carries the semantic version.
# RuntimeState.from_dict reads existing state regardless and applies the
# reset-on-load migration itself: battery-learning and flow-accounting evidence
# produced before this model used the (incorrect) FBP ``Discharge`` telemetry,
# so those totals are discarded while settings, scheduled loads, forecast
# evidence and the manual mode preference are preserved. The on-disk file
# identity (STORAGE_KEY) is unchanged, so state is read and migrated, not
# discarded wholesale.
STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.state"

CONF_SOC = "soc_entity"
CONF_LOAD_POWER = "load_power_entity"
CONF_GRID_IMPORT_POWER = "grid_import_power_entity"
# Independent active-power source for efficiency learning. A supplying phase
# can be quieter than the whole-site meter used for grid/export protection.
CONF_EFFICIENCY_GRID_POWER = "efficiency_grid_power_entity"
CONF_ACCOUNTING_LOAD_POWER = "accounting_load_power_entity"
CONF_GRID_AVAILABLE = "grid_available_entity"
CONF_BATTERY_INPUT_METER = "battery_input_meter_entity"
CONF_BATTERY_TEMPERATURE = "battery_temperature_entity"
CONF_APPLY_VALIDATED_TUNING = "apply_validated_tuning"
CONF_USE_CHARGE_CALIBRATION = "use_charge_calibration"
CONF_BATTERY_CHARGE_POWER = "battery_charge_power_entity"
CONF_BATTERY_DISCHARGE_POWER = "battery_discharge_power_entity"
CONF_FAULT = "fault_entity"
CONF_ONLINE = "online_entity"
CONF_OPERATING_MODE = "operating_mode_entity"
CONF_CHARGE_POWER_CONTROL = "charge_power_control_entity"
CONF_DISCHARGE_POWER_CONTROL = "discharge_power_control_entity"
CONF_MIN_SOC_CONTROL = "minimum_soc_control_entity"
CONF_MAX_SOC_CONTROL = "maximum_soc_control_entity"
CONF_GRID_ISOLATION_SWITCH = "grid_isolation_switch_entity"
CONF_ECOFLOW_AC_PORT_SWITCH = "ecoflow_ac_port_switch_entity"
CONF_ECOFLOW_CAPACITY_KWH = "ecoflow_capacity_kwh"
# Retained only so pre-change config entries deserialize; EF BLE now supplies
# the AC charge range and the old manually entered value is ignored.
CONF_ECOFLOW_CHARGE_POWER_W = "ecoflow_charge_power_w"
CONF_ECOFLOW_DISCHARGE_POWER_W = "ecoflow_discharge_power_w"
CONF_PRICE_ENTITIES = "price_entities"
# `CONF_PRICE_FORECAST_ENTITY` remains readable for entries created before
# forecast comparisons supported more than one source.
CONF_PRICE_FORECAST_ENTITY = "price_forecast_entity"
CONF_PRICE_FORECAST_ENTITIES = "price_forecast_entities"
CONF_COMMISSIONED = "commissioned"
# The direct adapter's canonical connected-load source is the FOSSiBOT
# smart-load total. This versioned identifier intentionally invalidates any
# load profile learned from the previous off-grid-load source, so the learner
# is reset on load.
DIRECT_LOAD_SOURCE = "direct:off_grid_total:v3"

# A direct local connection is the default setup path. The entity keys above
# remain supported for entries created before direct local support existed.
DEFAULT_PORT = 8080

ACTION_CHARGE = "charge"
ACTION_GRID = "grid"
ACTION_BATTERY = "battery"
ACTION_SAFE = "safe"

# Manual operating override for the storage controller. `auto` follows the
# optimizer plan; the other options force the commanded battery action
# regardless of price so the physical functions can be tested in isolation.
# `charge` raises the native ceiling to target_soc (never above it) and
# `battery` lowers the native floor to reserve_soc (never below it), so an
# override can never breach the configured SOC limits.
OVERRIDE_AUTO = "auto"
OVERRIDE_CHARGE = "charge"
OVERRIDE_BATTERY = "battery"
OVERRIDE_GRID = "grid"
OVERRIDE_OPTIONS = (
    OVERRIDE_AUTO,
    OVERRIDE_CHARGE,
    OVERRIDE_BATTERY,
    OVERRIDE_GRID,
)
# Runtime storage key for the persistent override selection.
CONF_MODE_OVERRIDE = "mode_override"

# Internal planning policy. These values are deliberately not exposed as
# Home Assistant settings: they tune optimizer behavior rather than describe
# the installed battery or a household preference.
OPPORTUNISTIC_TARGET_SOC = 100.0
SWITCHING_PENALTY_DKK = 0.05
LOW_SOC_CHARGE_THRESHOLD = 20.0
LOW_SOC_CHARGE_PREMIUM_DKK_PER_KWH = 0.25
HIGH_SOC_DISCHARGE_THRESHOLD = 90.0
HIGH_SOC_DISCHARGE_DISCOUNT_DKK_PER_KWH = 0.25

MODE_CHARGE = "Charge"
MODE_GRID = "Idle"
MODE_BATTERY = "Self-Gen/Zero Export"
MODE_SAFE = "Self-Gen/Zero Export"

# Map a manual override selection onto the planner action it forces.
OVERRIDE_TO_ACTION = {
    OVERRIDE_CHARGE: ACTION_CHARGE,
    OVERRIDE_BATTERY: ACTION_BATTERY,
    OVERRIDE_GRID: ACTION_GRID,
}

DEFAULT_SETTINGS: dict[str, float] = {
    "capacity_kwh": 1.958,
    "absolute_min_soc": 10.0,
    "reserve_soc": 20.0,
    "target_soc": 90.0,
    # 800 W is the highest local charge setpoint verified on this installation.
    # The device supports higher setpoints, but planning should use a proven
    # power rate unless the user raises this setting explicitly.
    "charge_power_w": 800.0,
    "discharge_power_w": 800.0,
    "round_trip_efficiency": 85.0,
    "degradation_cost_dkk_per_kwh": 0.35,
    "minimum_profit_dkk_per_kwh": 0.75,
    "cycle_life": 6000.0,
    "forecast_uncertainty_dkk_per_kwh": 0.25,
    "sizing_expansion_capacity_kwh": 1.958,
    "sizing_expansion_cost_dkk": 3000.0,
    "sizing_payback_target_years": 10.0,
}

SETTING_LIMITS: dict[str, tuple[float, float, float, str | None]] = {
    "capacity_kwh": (0.1, 20.0, 0.001, "kWh"),
    "absolute_min_soc": (0.0, 50.0, 1.0, "%"),
    "reserve_soc": (5.0, 80.0, 1.0, "%"),
    "target_soc": (20.0, 100.0, 1.0, "%"),
    "charge_power_w": (100.0, 1200.0, 50.0, "W"),
    "discharge_power_w": (100.0, 800.0, 50.0, "W"),
    "round_trip_efficiency": (50.0, 100.0, 1.0, "%"),
    "degradation_cost_dkk_per_kwh": (0.0, 5.0, 0.01, "DKK/kWh"),
    "minimum_profit_dkk_per_kwh": (0.0, 10.0, 0.05, "DKK/kWh"),
    "cycle_life": (500.0, 15000.0, 100.0, "cycles"),
    "forecast_uncertainty_dkk_per_kwh": (0.0, 10.0, 0.01, "DKK/kWh"),
    "sizing_expansion_capacity_kwh": (0.1, 100.0, 0.001, "kWh"),
    "sizing_expansion_cost_dkk": (0.0, 100000.0, 100.0, "DKK"),
    "sizing_payback_target_years": (1.0, 30.0, 1.0, "years"),
}

TELEMETRY_STALE_AFTER = timedelta(minutes=5)
# Forecasts remain optional and must be fresh; this conservative, fixed policy
# avoids exposing a tuning knob that can accidentally accept obsolete prices.
FORECAST_MAX_AGE = timedelta(minutes=180)
# A PS240/FBP1200 can briefly lose its TCP session or return a spurious SOC.
# During recovery the coordinator pauses automatic writes and keeps their
# authorization intact. Independent safety failures still take priority.
LOCAL_TCP_RECOVERY_GRACE = timedelta(minutes=2)
RECOVERY_RELOAD_AFTER_FAILURES = 3
RECOVERY_RELOAD_COOLDOWN = timedelta(minutes=15)
DECISION_HISTORY_LIMIT = 500
LEDGER_HISTORY_LIMIT = 96 * 62

# Canonical power-flow thresholds. ``FLOW_NOISE_FLOOR_W`` is the small bound
# used when deriving physical flow (meter jitter around zero export is
# ignored). ``FLOW_UI_ACTIVE_THRESHOLD_W`` is the slightly larger bound used
# to classify the observed power source, so ordinary measurement noise does
# not make the Power source entity jump between states. ``EXPORT_SAFETY_W`` is
# the grid-meter export level that is treated as a real export fault rather
# than noise; export is only ever observed at the meter, never commanded.
FLOW_NOISE_FLOOR_W = 5.0
FLOW_UI_ACTIVE_THRESHOLD_W = 20.0
EXPORT_SAFETY_W = 10.0
