"""Persistent runtime state for one optimizer entry."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.helpers.storage import Store

from .accounting import EnergyLedger, IntervalAccumulator
from .actual_history import ActualDailyHistory
from .charge_learning import ChargeLearning
from .const import (
    DECISION_HISTORY_LIMIT,
    DEFAULT_SETTINGS,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .dailyplan import DailyPlan
from .efficiency import MatchedSocEfficiency
from .forecast import ForecastAccuracy
from .learning import BatteryLearner, LoadLearner
from .load_forecast_evidence import LoadForecastEvidence
from .price_patterns import PricePatternLearner
from .replay import ReplayHistory
from .sizing import SizingHistory


@dataclass(slots=True)
class RuntimeState:
    """All state that must survive a Home Assistant restart."""

    settings: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    ecoflow_setup_settings_applied: bool = False
    load_learner: LoadLearner = field(default_factory=LoadLearner)
    load_learner_source: str | None = None
    load_forecast_evidence: LoadForecastEvidence = field(default_factory=LoadForecastEvidence)
    replay_history: ReplayHistory = field(default_factory=ReplayHistory)
    charge_learning: ChargeLearning = field(default_factory=ChargeLearning)
    battery_learner: BatteryLearner = field(default_factory=BatteryLearner)
    battery_learner_source: str | None = None
    measured_efficiency: MatchedSocEfficiency = field(default_factory=MatchedSocEfficiency)
    ledger: EnergyLedger = field(default_factory=EnergyLedger)
    accounting_interval: IntervalAccumulator | None = None
    accounting_sample_at: datetime | None = None
    actual_history: ActualDailyHistory = field(default_factory=ActualDailyHistory)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    scheduled_loads: list[dict[str, Any]] = field(default_factory=list)
    execution_enabled: bool = False
    pending_safe: bool = False
    # Native SOC read-back cannot prove the separate backup output cuts off.
    # This remains false until independent physical verification is recorded.
    # It is diagnostic evidence, not an authorization gate for normal control.
    backup_cutoff_verified: bool = False
    export_safety_fault_latched: bool = False
    last_action: str = "safe"
    last_action_at: str | None = None
    transitions: list[str] = field(default_factory=list)
    forecast_enabled: bool = False
    opportunistic_charging_enabled: bool = False
    # Evidence-gated economic tuning is separate from authorization to control
    # hardware. Preserve the operator's manual settings for immediate opt-out.
    adaptive_enabled: bool = False
    adaptive_history: list[dict[str, Any]] = field(default_factory=list)
    sizing_history: SizingHistory = field(default_factory=SizingHistory)
    sizing_assessment: dict[str, Any] = field(default_factory=dict)
    # Manual operating override. `auto` follows the optimizer plan; a forced
    # mode (charge/battery/grid) commands that action every refresh so the
    # physical functions can be verified independently of the price plan.
    override_action: str = "auto"
    forecast_accuracies: dict[str, ForecastAccuracy] = field(default_factory=dict)
    price_patterns: PricePatternLearner = field(default_factory=PricePatternLearner)
    # ISO-8601 timestamp recorded when the schema-v2 power-flow model first
    # loaded this entry. Pre-v2 battery-learning and flow-accounting evidence
    # used the (incorrect) FBP "Discharge" telemetry, so those totals are
    # reset on migration while everything else is preserved.
    flow_model_started_at: str | None = None
    # Persisted, reconciled timeline for the current local calendar day.  The
    # optimizer only plans the future; this is what the dashboard shows as the
    # complete 00:00 -> 24:00 day.  It survives restarts and midnight and is
    # only ever updated by reconciling a fresh optimization on top of the
    # immutable published past.
    daily_plan: DailyPlan = field(default_factory=lambda: DailyPlan(date=""))

    def prune(self, now: datetime, forecast_sources: set[str] | None = None) -> None:
        """Apply age limits independently of new samples or successful planning."""
        if now.tzinfo is None:
            raise ValueError("Runtime retention requires an aware timestamp")
        self.load_learner.prune(now)
        self.price_patterns.prune(now)
        self.load_forecast_evidence.prune(now)
        self.replay_history.prune(now)
        self.ledger.prune(now)
        try:
            local_now = now.astimezone(
                ZoneInfo(self.load_learner.bucket_timezone or "UTC")
            )
        except (ZoneInfoNotFoundError, ValueError):
            local_now = now
        self.actual_history.prune(local_now)
        self.charge_learning.prune(now)
        self.measured_efficiency.prune(now)
        self.sizing_history.prune(now)
        self.adaptive_history = [
            item for item in self.adaptive_history
            if _is_recent_timestamp(item.get("timestamp"), now - timedelta(days=30))
        ][-100:]
        if self.daily_plan.date and self.daily_plan.date != local_now.date().isoformat():
            self.daily_plan = DailyPlan(date="")
        cutoff = now - timedelta(days=7)
        self.decisions = [
            item
            for item in self.decisions
            if isinstance(item, dict)
            and _is_recent_timestamp(item.get("timestamp"), cutoff)
        ][-DECISION_HISTORY_LIMIT:]
        self.transitions_used(now)
        self.scheduled_loads = [
            item
            for item in self.scheduled_loads
            if isinstance(item, dict) and _is_recent_timestamp(item.get("end"), now)
        ]
        if forecast_sources is not None:
            self.forecast_accuracies = {
                source: accuracy
                for source, accuracy in self.forecast_accuracies.items()
                if source in forecast_sources
            }
        for accuracy in self.forecast_accuracies.values():
            accuracy.prune(now)

    def forecast_accuracy_for(self, source: str) -> ForecastAccuracy:
        """Return the independent accuracy history for one forecast entity."""
        return self.forecast_accuracies.setdefault(source, ForecastAccuracy())

    def migrate_legacy_forecast_accuracy(self, source: str) -> None:
        """Associate pre-multi-source evidence with its configured source."""
        legacy = self.forecast_accuracies.get("legacy")
        if legacy is not None and source not in self.forecast_accuracies:
            self.forecast_accuracies[source] = self.forecast_accuracies.pop("legacy")

    @property
    def forecast_accuracy(self) -> ForecastAccuracy:
        """Backward-compatible access to unassigned legacy accuracy evidence."""
        return self.forecast_accuracy_for("legacy")

    def transitions_used(self, now: datetime) -> int:
        """Prune and count recent action changes for diagnostics."""
        cutoff = now - timedelta(hours=24)
        self.transitions = [
            value for value in self.transitions if _is_recent_timestamp(value, cutoff)
        ]
        return len(self.transitions)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 3,
            "settings": self.settings,
            "ecoflow_setup_settings_applied": self.ecoflow_setup_settings_applied,
            "load_learner": self.load_learner.as_dict(),
            "load_learner_source": self.load_learner_source,
            "load_forecast_evidence": self.load_forecast_evidence.as_dict(),
            "replay_history": self.replay_history.as_storage_dict(),
            "battery_learner": self.battery_learner.as_dict(),
            "battery_learner_source": self.battery_learner_source,
            "charge_learning": self.charge_learning.as_dict(),
            "measured_efficiency": self.measured_efficiency.as_dict(),
            "ledger": self.ledger.as_dict(),
            "accounting_interval": (
                self.accounting_interval.as_dict() if self.accounting_interval else None
            ),
            "accounting_sample_at": (
                self.accounting_sample_at.isoformat() if self.accounting_sample_at else None
            ),
            "actual_history": self.actual_history.as_dict(),
            "decisions": self.decisions[-500:],
            "scheduled_loads": self.scheduled_loads,
            "execution_enabled": self.execution_enabled,
            "pending_safe": self.pending_safe,
            "backup_cutoff_verified": self.backup_cutoff_verified,
            "export_safety_fault_latched": self.export_safety_fault_latched,
            "last_action": self.last_action,
            "last_action_at": self.last_action_at,
            "transitions": self.transitions[-100:],
            "forecast_enabled": self.forecast_enabled,
            "price_patterns": self.price_patterns.as_dict(),
            "opportunistic_charging_enabled": self.opportunistic_charging_enabled,
            "adaptive_enabled": self.adaptive_enabled,
            "adaptive_history": self.adaptive_history[-100:],
            "sizing_history": self.sizing_history.as_dict(),
            "sizing_assessment": self.sizing_assessment,
            "forecast_accuracies": {
                source: accuracy.as_dict()
                for source, accuracy in self.forecast_accuracies.items()
            },
            "daily_plan": self.daily_plan.as_dict(),
            "override_action": self.override_action,
            "flow_model_started_at": self.flow_model_started_at,
        }

    def export(
        self, entry_title: str, status: dict[str, Any], *, compact_replay: bool = False,
    ) -> dict[str, Any]:
        """Return a stable evidence bundle for diagnostics and offline analysis."""
        return {
            "schema_version": 1,
            "generated_at": datetime.now(UTC).isoformat(),
            "entry": {"title": entry_title, "domain": DOMAIN},
            "settings": self.settings,
            "status": status,
            "load_model": self.load_learner.as_dict(),
            "load_forecast_evidence": self.load_forecast_evidence.as_dict(),
            "replay": self.replay_history.export(compact=compact_replay),
            "battery_model": self.battery_learner.as_dict(),
            "charge_learning": self.charge_learning.as_dict(),
            "efficiency_model": self.measured_efficiency.as_dict(),
            "ledger": self.ledger.as_dict(),
            "actual_history": self.actual_history.as_dict(),
            "decisions": self.decisions,
            "scheduled_loads": self.scheduled_loads,
            "forecast": {
                "enabled": self.forecast_enabled,
                "patterns": self.price_patterns.as_dict(),
                "accuracies": {
                    source: accuracy.as_dict()
                    for source, accuracy in self.forecast_accuracies.items()
                },
            },
            "adaptive_enabled": self.adaptive_enabled,
            "adaptive_history": self.adaptive_history[-100:],
            "sizing_history": self.sizing_history.as_dict(),
            "sizing_assessment": self.sizing_assessment,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuntimeState:
        # Schema-v2 introduced the canonical load-vs-grid power-flow model. Any
        # payload produced before it (no schema_version, or an explicit 1) used
        # the incorrect FBP "Discharge" telemetry for both battery learning and
        # flow accounting, so those totals must be discarded on first load. Every
        # other field is preserved so the optimizer keeps its settings, forecast
        # evidence and manual mode preference across the upgrade.
        is_legacy = data.get("schema_version", 1) < 2
        settings = dict(DEFAULT_SETTINGS)
        settings.update(
            {
                key: float(value)
                for key, value in data.get("settings", {}).items()
                if key in settings
            }
        )
        accuracies: dict[str, ForecastAccuracy] = {}
        for source, accuracy in data.get("forecast_accuracies", {}).items():
            if isinstance(source, str) and isinstance(accuracy, dict):
                accuracies[source] = ForecastAccuracy.from_dict(accuracy)
        legacy_accuracy = data.get("forecast_accuracy")
        if not accuracies and isinstance(legacy_accuracy, dict):
            accuracies["legacy"] = ForecastAccuracy.from_dict(legacy_accuracy)
        state = cls(
            settings=settings,
            ecoflow_setup_settings_applied=(
                data.get("ecoflow_setup_settings_applied") is True
            ),
            load_learner=LoadLearner.from_dict(data.get("load_learner", {})),
            load_forecast_evidence=LoadForecastEvidence.from_dict(data.get("load_forecast_evidence")),
            replay_history=ReplayHistory.from_dict(data.get("replay_history")),
            load_learner_source=(
                data.get("load_learner_source")
                if isinstance(data.get("load_learner_source"), str)
                else None
            ),
            battery_learner_source=data.get("battery_learner_source"),
            battery_learner=(
                BatteryLearner()
                if is_legacy
                else BatteryLearner.from_dict(data.get("battery_learner", {}))
            ),
            charge_learning=ChargeLearning.from_dict(data.get("charge_learning")),
            measured_efficiency=MatchedSocEfficiency.from_dict(
                data.get("measured_efficiency", {})
            ),
            ledger=(
                EnergyLedger()
                if is_legacy
                else EnergyLedger.from_dict(data.get("ledger", {}))
            ),
            accounting_interval=(
                None if is_legacy else IntervalAccumulator.from_dict(
                    data.get("accounting_interval")
                )
            ),
            accounting_sample_at=_parse_timestamp(data.get("accounting_sample_at")),
            actual_history=ActualDailyHistory.from_dict(data.get("actual_history", {})),
            decisions=list(data.get("decisions", []))[-500:],
            scheduled_loads=list(data.get("scheduled_loads", [])),
            execution_enabled=bool(data.get("execution_enabled", False)),
            pending_safe=data.get("pending_safe") is True,
            backup_cutoff_verified=data.get("backup_cutoff_verified") is True,
            export_safety_fault_latched=bool(
                data.get("export_safety_fault_latched", False)
            ),
            last_action=str(data.get("last_action", "safe")),
            last_action_at=data.get("last_action_at"),
            transitions=list(data.get("transitions", []))[-100:],
            forecast_enabled=bool(data.get("forecast_enabled", False)),
            opportunistic_charging_enabled=bool(
                data.get("opportunistic_charging_enabled", False)
            ),
            adaptive_enabled=data.get("adaptive_enabled") is True,
            adaptive_history=[
                dict(item) for item in (data.get("adaptive_history") or [])[-100:]
                if isinstance(item, dict)
            ] if isinstance(data.get("adaptive_history", []), list) else [],
            sizing_history=SizingHistory.from_dict(data.get("sizing_history", {})),
            sizing_assessment=(
                dict(data["sizing_assessment"])
                if isinstance(data.get("sizing_assessment"), dict) else {}
            ),
            override_action=str(data.get("override_action", "auto") or "auto"),
            forecast_accuracies=accuracies,
            price_patterns=PricePatternLearner.from_dict(data.get("price_patterns", {})),
            daily_plan=DailyPlan.from_dict(data.get("daily_plan", {})),
            flow_model_started_at=(
                data.get("flow_model_started_at")
                if isinstance(data.get("flow_model_started_at"), str)
                else None
            ),
        )
        # Stamp the moment the v2 flow model first loaded this entry. Legacy
        # payloads have no timestamp, so the first v2 load records "now"; a
        # v2 payload preserves the value it already carried.
        if not state.flow_model_started_at:
            state.flow_model_started_at = datetime.now(UTC).isoformat()
        return state


class RuntimeStore:
    """Small persistence adapter."""

    def __init__(self, hass: Any, entry_id: str) -> None:
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}"
        )

    async def load(self, now: datetime | None = None) -> RuntimeState:
        data = await self._store.async_load()
        state = await self._hass.async_add_executor_job(RuntimeState.from_dict, data or {})
        state.prune(now or datetime.now(UTC))
        return state

    async def save(self, state: RuntimeState, now: datetime | None = None) -> None:
        state.prune(now or datetime.now(UTC))
        await self._store.async_save(state.as_dict())


def _is_recent_timestamp(value: str | None, cutoff: datetime) -> bool:
    timestamp = _parse_timestamp(value)
    return (
        timestamp is not None and timestamp.tzinfo is not None and timestamp >= cutoff
    )


def _parse_timestamp(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
