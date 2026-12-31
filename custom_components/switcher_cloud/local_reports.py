"""Read only this entry's retained Recorder data, without contacting Switcher."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import chain
from operator import attrgetter

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .devices import CURTAIN_LINE, LIGHT_LINE, Family


def _entity(hass: HomeAssistant, co, data: Mapping, cost: bool) -> str:
    """Derive the entity from this account's latest inventory, never an arbitrary ID."""
    did, line = data["did"], data["line_no"]
    key = f"{did}_L{line}" if f"{did}_L{line}" in (co.data or {}) else str(did)
    device = (co.data or {}).get(key, {})
    family = device.get("family")
    kind = device.get("line_type")
    if (
        device.get("did_int") != did
        or (line or family == Family.MIX)
        and device.get("line_no") != line
        or family == Family.UNKNOWN
    ):
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="history_device")
    if cost:
        domain, suffix = "sensor", "power"
    elif family == Family.CURTAIN or (family == Family.MIX and kind == CURTAIN_LINE):
        domain = suffix = "cover"
    elif family == Family.MIX and kind == LIGHT_LINE:
        domain = suffix = "light"
    elif family == Family.AIRCON:
        domain = suffix = "climate"
    else:
        domain, suffix = "switch", "power"

    registry = er.async_get(hass)
    uid = f"{DOMAIN}_{key}_{suffix}"
    entity_id = registry.async_get_entity_id(domain, DOMAIN, uid)
    entry = registry.async_get(entity_id) if entity_id else None
    if not entry or entry.disabled or entry.config_entry_id != data["config_entry_id"]:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="history_recorder")
    return entry.entity_id


def _estimate(states: Sequence[State], start: datetime, stop: datetime, rate: float) -> dict:
    """Integrate each valid reading until its successor. Gaps have no assigned energy."""
    watt_seconds = observed = drawing = 0.0
    cursor = start
    watts = None
    for state in chain(states, (None,)):
        boundary = stop if state is None else min(stop, max(cursor, state.last_updated))
        if watts is not None:
            seconds = (boundary - cursor).total_seconds()
            observed += seconds
            watt_seconds += watts * seconds
            if watts > 0:
                drawing += seconds
        if boundary == stop:
            break
        cursor = boundary
        unit = state.attributes.get("unit_of_measurement")
        try:
            value = float(state.state) * {"W": 1, "kW": 1000, "mW": 0.001}[unit]
            watts = value if math.isfinite(value) and 0 <= value <= 1_000_000 else None
        except (TypeError, KeyError, ValueError, OverflowError):
            watts = None
    energy = watt_seconds / 3_600_000
    return {
        "tariff_ils_per_kwh": rate,
        "estimated_kwh": round(energy, 6) if observed else None,
        "estimated_cost_ils": round(energy * rate, 4) if observed else None,
        "drawing_seconds": round(drawing, 3) if observed else None,
        "observed_seconds": round(observed, 3),
        "missing_seconds": round(max(0.0, (stop - start).total_seconds() - observed), 3),
    }


def _monthly_estimates(
    states: Sequence[State], start: datetime, stop: datetime, rate: float
) -> list[dict]:
    """Split a single Recorder query at local month boundaries, including DST changes."""
    months = []
    first = 0
    while start < stop:
        day = dt_util.as_local(start).date()
        next_month = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        end = min(stop, dt_util.start_of_local_day(next_month).astimezone(UTC))
        last = bisect_left(states, end, lo=first, key=attrgetter("last_updated"))
        # Carry over the previous sample, including an unavailable state. The
        # estimate clips its contribution to this month, never the previous one.
        samples = states[max(0, first - 1) : last]
        months.append({"month": day.isoformat()[:7], **_estimate(samples, start, end, rate)})
        first, start = last, end
    return months


def _days(states: Sequence[State], start: datetime, stop: datetime) -> list[dict]:
    """Preserve partial and missing local days, including DST transitions."""
    days = []
    first = 0
    while start < stop:
        day = dt_util.as_local(start).date()
        end = min(stop, dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC))
        last = bisect_left(states, end, lo=first, key=attrgetter("last_updated"))
        segment = _estimate(states[max(0, first - 1):last], start, end, 0)
        days.append({
            "date": day.isoformat(),
            "kwh": segment["estimated_kwh"],
            "missing_seconds": segment["missing_seconds"],
        })
        first, start = last, end
    return days


def _records(states: Sequence[State], page: int, size: int) -> dict:
    fields = ("current_position", "temperature", "fan_mode", "swing_mode", "hvac_action")
    changes = []
    previous = None
    for state in states:
        row = {"state": state.state}
        for key in fields:
            value = state.attributes.get(key)
            if isinstance(value, (str, int, float)):
                row[key] = value
        if row != previous:
            previous = row
            changes.append({"changed_at": dt_util.as_local(state.last_updated).isoformat(), **row})
    changes.reverse()
    records = changes[(page - 1) * size : page * size]
    return {"page": page, "page_full": len(records) == size, "records": records}


def _read(
    hass: HomeAssistant,
    entity_id: str,
    start: datetime,
    stop: datetime,
    data: Mapping,
    page_size: int,
    monthly: bool,
    daily: bool = False,
) -> dict:
    """Import the optional Recorder component and process samples in its executor."""
    from homeassistant.components.recorder.history import get_significant_states

    cost = "tariff_ils_per_kwh" in data
    states = get_significant_states(
        hass,
        start,
        stop,
        [entity_id],
        include_start_time_state=cost,
        significant_changes_only=False,
    ).get(entity_id, [])
    if monthly:
        return {"months": _monthly_estimates(states, start, stop, data["tariff_ils_per_kwh"])}
    if cost:
        usage = _estimate(states, start, stop, data["tariff_ils_per_kwh"])
        if daily:
            usage["days"] = _days(states, start, stop)
        return usage
    return _records(states, data["page"], page_size)


async def local_report(
    hass: HomeAssistant,
    co,
    data: Mapping,
    start: datetime,
    stop: datetime,
    page_size: int,
    *,
    monthly: bool,
    daily: bool = False,
) -> dict:
    """Use only local samples from the selected, registered Switcher entity."""
    entity_id = _entity(hass, co, data, "tariff_ils_per_kwh" in data)
    if "recorder" not in hass.config.components:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="history_recorder")
    result = await get_instance(hass).async_add_executor_job(
        _read, hass, entity_id, start, stop, data, page_size, monthly, daily
    )
    return {"entity_id": entity_id, "scope": "entity", **result}
