"""Estimate how long the battery alone could carry the connected load."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from math import isfinite, sqrt
from typing import Any

from .models import PlannerSettings


def forecast_runtime(
    now: datetime, soc: float | None, settings: PlannerSettings,
    schedules: list[dict[str, Any]],
    predict: Callable[[datetime, datetime], tuple[float, float] | None],
) -> dict[str, Any]:
    """Integrate real elapsed time to the discharge floor, ignoring future grid charging."""
    if soc is None or not 0 <= soc <= 100:
        return {"status": "unavailable", "hours": None}
    start = now.astimezone(UTC)
    end = start + timedelta(hours=72)
    edges = {end}
    for item in schedules:
        for key in ("start", "end"):
            try:
                edge = datetime.fromisoformat(item[key])
                if edge.tzinfo and start < edge < end:
                    edges.add(edge.astimezone(UTC))
            except (TypeError, KeyError, ValueError):
                continue
    edge = start.replace(minute=start.minute // 15 * 15, second=0, microsecond=0)
    while (edge := edge + timedelta(minutes=15)) < end:
        edges.add(edge)
    remaining = max(0, soc - settings.discharge_floor_soc) / 100 * settings.capacity_wh
    remaining *= sqrt(settings.round_trip_efficiency)
    cursor = start
    for edge in sorted(edges):
        if remaining <= 0:
            break
        demand = predict(cursor, edge)
        if demand is None or not isfinite(sum(demand)) or sum(demand) < 0:
            return {"status": "missing_load", "hours": None}
        wh = sum(demand)
        power = wh * 3600 / (edge - cursor).total_seconds()
        if power > settings.discharge_power_w + 1e-6:
            return {"status": "power_limit", "hours": (cursor - start).total_seconds() / 3600,
                    "until": cursor.isoformat()}
        if wh >= remaining:
            cursor += (edge - cursor) * (remaining / wh)
            break
        remaining -= wh
        cursor = edge
    else:
        return {"status": "beyond_forecast", "hours": None, "minimum_hours": 72}
    return {"status": "reserve", "hours": (cursor - start).total_seconds() / 3600,
            "until": cursor.isoformat()}
