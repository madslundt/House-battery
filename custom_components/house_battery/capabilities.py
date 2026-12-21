"""Pure, shared constraints for planning and issuing battery commands."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from math import isfinite
from typing import Any

DISCHARGE_EXPORT_SAFETY_MARGIN_W = 50.0
DIRECT_SETPOINT_CEILING_W = 1200.0
ISOLATED_HANDOVER_MARGIN_PCT = 3


def isolated_discharge_floor(reserve: float, target: float) -> float:
    """Allow for SOC rounding and the time needed to return to mains."""
    return min(target, reserve + ISOLATED_HANDOVER_MARGIN_PCT)


class DeliveryTopology(StrEnum):
    """Whether the grid can supply a shortfall during battery operation."""

    GRID_PARALLEL = "grid_parallel"
    MAINS_ISOLATED = "mains_isolated"


@dataclass(frozen=True, slots=True)
class ControlCapabilities:
    """Known command constraints; unverified power semantics stay explicit."""

    topology: DeliveryTopology = DeliveryTopology.GRID_PARALLEL
    discharge_margin_w: float = 0.0
    maximum_setpoint_w: float | None = None
    charge_power_semantics: str = "combined_ac_input_budget"
    backup_setpoint_semantics_verified: bool = False
    ac_input_limit_w: float | None = None
    charge_curve: tuple[tuple[int, float], ...] = ()

    @classmethod
    def direct_local(cls, *, mains_isolated: bool = False) -> ControlCapabilities:
        return cls(
            topology=(DeliveryTopology.MAINS_ISOLATED if mains_isolated
                      else DeliveryTopology.GRID_PARALLEL),
            discharge_margin_w=DISCHARGE_EXPORT_SAFETY_MARGIN_W,
            maximum_setpoint_w=DIRECT_SETPOINT_CEILING_W,
            charge_power_semantics="unverified_custom_charge_setpoint",
        )

    def validate(self) -> None:
        if not isinstance(self.topology, DeliveryTopology):
            raise TypeError("Unknown battery delivery topology")
        if not isfinite(self.discharge_margin_w) or self.discharge_margin_w < 0:
            raise ValueError("Discharge margin must be finite and nonnegative")
        if self.maximum_setpoint_w is not None and (
            not isfinite(self.maximum_setpoint_w) or self.maximum_setpoint_w <= 0
        ):
            raise ValueError("Setpoint ceiling must be finite and positive")

        if self.ac_input_limit_w is not None and (
            not isfinite(self.ac_input_limit_w) or self.ac_input_limit_w <= 0
        ):
            raise ValueError("Invalid AC input limit")
        previous = -1
        for band, fraction in self.charge_curve:
            if not previous < band < 100 or not 0 < fraction <= 1:
                raise ValueError("Invalid charge curve")
            previous = band

    def charge_available_wh(self, watts: float, hours: float, load_wh: float) -> float:
        available = watts * hours
        if self.charge_power_semantics != "charge_only":
            available -= load_wh
        if self.ac_input_limit_w is not None:
            available = min(available, self.ac_input_limit_w * hours - load_wh)
        return max(0.0, available)

    def tapered_input_wh(
        self, available_wh: float, stored_wh: float, capacity_wh: float, efficiency: float,
    ) -> float:
        """Spend the available time across each SOC band at its own rate."""
        used = 0.0
        fraction = 1.0
        for band, rate in self.charge_curve:
            to_edge = (capacity_wh * band / 100 - stored_wh) / efficiency - used
            if to_edge > 0:
                if to_edge >= available_wh * fraction:
                    break
                used += to_edge
                available_wh -= to_edge / fraction
            fraction = rate
        return used + available_wh * fraction

    def discharge_setpoint_w(self, requested_w: float, load_w: float | None) -> float:
        """Fail closed when a command cannot stay below a fresh load reading."""
        if load_w is None or not isfinite(load_w) or not isfinite(requested_w):
            return 0.0
        power = min(max(0.0, requested_w), max(0.0, load_w - self.discharge_margin_w))
        if self.maximum_setpoint_w is not None:
            power = min(power, self.maximum_setpoint_w)
            # Direct-local custom slots accept integer watts. Planning must not
            # count a sub-watt command that execution rounds to Idle/0 W.
            power = float(round(power))
        return power

    def discharge_load_feasible(self, requested_w: float, load_w: float | None) -> bool:
        """Check command eligibility and the entire isolated load's power."""
        if self.discharge_setpoint_w(requested_w, load_w) <= 0:
            return False
        if self.topology is DeliveryTopology.MAINS_ISOLATED:
            bound = min(requested_w, self.maximum_setpoint_w or requested_w)
            return load_w <= bound + 1e-9
        return True

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "topology": self.topology.value}
