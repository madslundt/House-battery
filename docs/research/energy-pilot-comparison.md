# House Battery and Energy Pilot

Reviewed 2026-12-19 against House Battery 1.18.1 (`f04d196`) and
[Energy Pilot at `f6af126`](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/README.md).
This is a source comparison with a local replay reproduction. No head-to-head
hardware trial or measured savings comparison was performed.

**Implementation update, 2026-12-20.** The working tree now carries each replay
candidate's published schedule across tariff boundaries. The real-solver
regression checks all three delays below. See [charge calibration](../optimization.md#charge-calibration),
[policy trials](../optimization.md#policy-tuning) and [diagnostics](../entity-reference.md#optimizer-state-diagnostics)
for the implemented features. The following comparison describes the original
1.18.1 baseline.

**Keep the existing solver and direct FBP1200 adapter.** The most valuable
ideas are to check how well the battery follows a plan and to test policy changes
on the home's own history. Fix the simulation issue below before using a replay
score to change settings.

## What already overlaps

Both [House Battery](../../custom_components/house_battery/planner.py) and
[Energy Pilot](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/engine.py#L518-L645)
use dynamic programming over stored energy, with loss, wear and a value for
remaining energy. Both can schedule quarter-hour prices and run in shadow.
House Battery already models partial charge ceilings, the cost of switching
modes and [whether the entire isolated load can be served](../../custom_components/house_battery/capabilities.py).
Its [small-horizon oracle tests](../../tests/test_house_battery_planner_oracle.py)
give us a way to check solver changes.

Energy Pilot covers more equipment and can jointly account for solar, sales
and EV demand. Its [adapter catalogue](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/adapters.py)
includes EcoFlow profiles. I found no equivalent of House Battery's
[FBP1200 local TCP register verification](../../custom_components/house_battery/local_tcp.py#L506-L547)
in that catalogue. The optional [demand tariff calculation](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/engine.py#L453-L516)
would be relevant for an actual peak-based bill. Adding it to an energy-only
tariff would distort the objective.

## 1. Fix offline policy replay before tuning

[Energy Pilot's tuning loop](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/tune.py#L60-L116)
compares small changes to terminal energy value and the extra demand assumed in
expensive hours. It requires at least five usable days, a 0.5% improvement
relative to the sum of absolute daily costs, and wins on at least 60% of days
where costs differ. These thresholds are useful examples to test locally.

House Battery already [archives forecasts at issue time](../llm-evaluation.md#offline-policy-replay).
Its [replay](../../custom_components/house_battery/replay_model.py#L207-L259)
keeps each simulated battery's energy through a short tariff handoff, but
stores only the previous plan's **first** slot. When the next snapshot arrives
just after a boundary, that slot has expired. The [partial-interval rule](../../custom_components/house_battery/planner.py#L626-L657)
can then lock in the previous action. The [live coordinator](../../custom_components/house_battery/coordinator.py#L1869-L1889)
can supply the newly active slot from the previously published schedule.

### Reproduced on the real local planner

Use the [replay test helpers](../../tests/test_house_battery_replay.py#L18-L76)
with their default settings, 0% starting SOC, three 15-minute slots priced
at 1, 5 and 1 DKK/kWh, and 25 Wh load each. The initial solution is charge,
battery, grid. Record actuals for the first two slots. Issue the second
snapshot at the second boundary or 1 ms later, retaining the original tariff
start, the planned second slot as commitment and the remaining load prorated.
Settle inventory at 1 DKK/kWh.

| Second snapshot | Energy charged over both intervals | Delivered energy | Simulated net benefit vs grid |
| --- | ---: | ---: | ---: |
| On the boundary | 75 Wh | 25 Wh | +0.10 DKK |
| 1 ms later | ≈150 Wh | 0 Wh | −0.30 DKK |

Both runs stayed in one segment. Passing the second planned slot directly
to the planner produced discharge in both cases. This demonstrates a simulation
error under a controlled input change. It does not show a live control failure.
The existing short-delay test replaces the solver with a stub, so it checks
inventory continuity without exercising the partial-interval rule.

**Acceptance test for a fix.** Retain each candidate's own previously
published schedule for the next boundary, including partial charge ceilings.
Never borrow the other candidate's future choices. Verify the same actions
for delays of 0, 1 ms and 1 s with the real solver. Exclude the elapsed delay
from costs, preserve genuine within-slot commitments, and keep resets for
interruptions and changed measurement scope.

Once replay passes, compare one policy adjustment at a time on common days,
then confirm on later, unused days. Keep wear, switching and ending inventory
separate. Energy Pilot's [shadow comparison](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/rival.py)
uses hindsight and discounts positive gains by 20%. Its [tuning replay](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/tune.py#L60-L81)
also uses the current hour's realized demand and fills missing forecasts with
actuals. Preserve House Battery's issued inputs and exclude unavailable periods
to avoid giving a candidate information it would not have had.

## 2. Measure charge delivery before learning a taper curve

The [planner](../../custom_components/house_battery/planner.py#L129-L145)
subtracts predicted connected load from the charge budget. The
[actuator](../../custom_components/house_battery/actuator.py#L318-L327)
sends the configured watts to the device. Whether the device includes the
connected load in that setpoint remains [unverified](../optimization.md).
If it excludes the load, the planner can reserve too many cheap quarters
for charging.

Compare planned and observed SOC changes between adjacent tariff boundaries
during uninterrupted charging well below the ceiling. Check independent AC
input, connected load, battery input and SOC at several load levels with the
same setpoint. Compare both interpretations on separate days. Integer SOC,
usable capacity, conversion losses and sampling delays can all affect this
test. Check [matched household meter coverage](../configuration.md)
before claiming realized bill savings.

Only then consider [Energy Pilot's charge curves](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/blend.py#L417-L461).
It estimates how charging slows near full or when cold using high observed
power within each band. Start with read-only estimates from this device.
Exclude partial targets, interrupted sessions and intentionally limited power.
Require valid battery temperature before fitting a temperature curve.

## 3. Smaller improvements worth borrowing

- **Warn about competing controllers.** [Energy Pilot](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/outside.py#L1-L54)
  tracks repeated external setting changes and unexpected energy flows.
  Compare fresh register reads with the last verified command, excluding
  manual overrides, recovery and the integration's own writes. Start with
  a diagnostic. Its 1 kW flow threshold would miss lower-power conflicts.
- **Estimate time to reserve from expected load.** [Energy Pilot](https://github.com/Clahen86/Energy-pilot/blob/f6af126738f9d71158e05945b9459834224bde48/energy_pilot/energy_pilot/runtime.py#L69-L95)
  integrates future demand. Keep [our current-load estimate](../../custom_components/house_battery/models.py#L110-L134)
  and offer a separate estimate using the learned load profile, scheduled
  appliances, conversion losses and power limits. Report when the forecast
  ends before the reserve is reached.
- **Defer broader controls.** Solar export, EV charging and demand caps
  need corresponding equipment, measurements and tariff terms. None is
  required to validate the existing battery-only economics.
