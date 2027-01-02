"""Read only this entry's retained Recorder data, without contacting Switcher."""

from __future__ import annotations

import math
import unicodedata
from bisect import bisect_left
from collections import deque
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


def _days(
    states: Sequence[State], start: datetime, stop: datetime, *, detail: bool = False
) -> list[dict]:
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
            **({"drawing_seconds": segment["drawing_seconds"]} if detail else {}),
        })
        first, start = last, end
    return days


def display_name(value: object) -> str | None:
    """Allow short names only. Never echo account addresses, markup or bidi controls."""
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return None
    name = unicodedata.normalize("NFC", value).strip(" ")
    if not name or not name[0].isalpha() or name.casefold() in {"unknown", "null", "none"}:
        return None
    if any(
        not (c.isalpha() or unicodedata.category(c) == "Mn" or c in " -'’")
        for c in name
    ):
        return None
    return name


def _actor(state: State) -> dict:
    """Reveal only the kind of initiator when HA has retained reliable context."""
    context = getattr(state, "context", None)
    return {"actor": "ha_user"} if getattr(context, "user_id", None) else {}


def _runs(states: Sequence[State], start: datetime, stop: datetime) -> dict:
    """Measure known ON intervals. Only observed OFF→ON→OFF is a completed run."""
    cursor, previous, opened = start, None, None
    observed = elapsed = 0.0
    runs: deque[dict] = deque(maxlen=90)
    count = 0
    for state in chain(states, (None,)):
        boundary = stop if state is None else min(stop, max(cursor, state.last_updated))
        seconds = (boundary - cursor).total_seconds()
        if previous in ("on", "off"):
            observed += seconds
            if previous == "on":
                elapsed += seconds
        if state is None or boundary == stop:
            break
        cursor = boundary
        if state.state == "on" and previous == "off" and state.last_updated >= start:
            opened = boundary
        elif state.state != "on":
            if state.state == "off" and opened is not None and boundary > opened:
                count += 1
                runs.append({
                    "start": dt_util.as_local(opened).isoformat(),
                    "end": dt_util.as_local(boundary).isoformat(),
                    "seconds": round((boundary - opened).total_seconds(), 3),
                })
            opened = None  # An unknown sample also breaks the chain of evidence.
        previous = state.state
    return {
        "on_seconds": round(elapsed, 3) if observed else None,
        "missing_seconds": round(max(0.0, (stop - start).total_seconds() - observed), 3),
        "count": count,
        "runs": list(reversed(runs)),
    }


def _records(
    states: Sequence[State], page: int, size: int, *, preserve_timestamp: bool = False
) -> dict:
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
            record = {"changed_at": dt_util.as_local(state.last_updated).isoformat(),
                      **row, **_actor(state)}
            if preserve_timestamp:
                # The ISO display time loses sub-microsecond Recorder precision.
                record["_stamp"] = state.last_updated_timestamp
            changes.append(record)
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
    relay: str | None = None,
    runs: bool = False,
) -> dict:
    """Import the optional Recorder component and process samples in its executor."""
    from homeassistant.components.recorder.history import get_significant_states

    cost = "tariff_ils_per_kwh" in data
    grouped = get_significant_states(
        hass,
        start,
        stop,
        [entity_id, relay] if relay else [entity_id],
        include_start_time_state=cost or runs,
        significant_changes_only=False,
    )
    states = grouped.get(entity_id, [])
    if cost:
        rate = data["tariff_ils_per_kwh"]
        if monthly:
            rows = _monthly_estimates(states, start, stop, rate)
            if not daily:
                return {"months": rows}
        usage = _estimate(states, start, stop, rate)
        if daily:
            if monthly:
                usage["days"] = [
                    {"date": r["month"], "kwh": r["estimated_kwh"],
                     "drawing_seconds": r["drawing_seconds"], "missing_seconds": r["missing_seconds"]}
                    for r in rows
                ]
            else:
                usage["days"] = _days(states, start, stop, detail=True)
        elif relay:
            activity = _runs(grouped.get(relay, []), start, stop)
            usage.update(
                on_seconds=activity["on_seconds"], state_missing_seconds=activity["missing_seconds"]
            )
        return usage
    if not runs:
        return _records(
            states, data["page"], page_size,
            preserve_timestamp=data.get("include_actor_names") is True,
        )
    # Recorder can insert an initial boundary sample. It is a baseline,
    # not evidence of a transition at the start of the selected period.
    first = 1 if states and states[0].last_updated <= start else 0
    result = _records(states[first:], data["page"], page_size)
    if states and entity_id.startswith(("switch.", "light.")):
        result["activity"] = _runs(states, start, stop)
    return result


def _recorder_users(
    hass: HomeAssistant, entity_id: str, keys: list[tuple[float, str]]
) -> dict[int, str]:
    """Resolve only exact states on the selected page. LazyState omits user context."""
    if not keys:
        return {}
    from homeassistant.components.recorder.db_schema import States, StatesMeta
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import select

    stmt = (
        select(States.last_updated_ts, States.state, States.context_user_id_bin)
        .join(StatesMeta, States.metadata_id == StatesMeta.metadata_id)
        .where(
            StatesMeta.entity_id == entity_id,
            States.last_updated_ts.in_([stamp for stamp, _ in keys]),
        )
        .limit(2 * len(keys) + 1)
    )
    with session_scope(hass=hass, read_only=True) as session:
        records = session.execute(stmt).all()
    if len(records) > 2 * len(keys):
        return {}
    # Even two rows with the same name or user ID leave attribution ambiguous.
    found = {}
    for stamp, state, identity in records:
        key = (stamp, state)
        if key in found or not isinstance(identity, bytes) or len(identity) != 16:
            found[key] = None
        else:
            found[key] = identity.hex()
    return {index: uid for index, key in enumerate(keys) if (uid := found.get(key))}


async def _annotate_users(hass: HomeAssistant, entity_id: str, rows: list[dict]) -> None:
    """Look up active users on the event loop. Never put a user ID in the report."""
    if not rows:
        return
    from sqlalchemy.exc import SQLAlchemyError

    keys = [(row.pop("_stamp"), row["state"]) for row in rows]
    try:
        links = await get_instance(hass).async_add_executor_job(
            _recorder_users, hass, entity_id, keys
        )
    except (ImportError, AttributeError, SQLAlchemyError):
        # Older Recorder installations can lack the optional context column.
        return
    names = {}
    for uid in set(links.values()):
        user = await hass.auth.async_get_user(uid)
        if user and user.is_active and not user.system_generated:
            names[uid] = display_name(user.name)
    for index, uid in links.items():
        if name := names.get(uid):
            rows[index].update(actor="ha_user", actor_name=name)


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
    runs: bool = False,
) -> dict:
    """Use only local samples from the selected, registered Switcher entity."""
    entity_id = _entity(hass, co, data, "tariff_ils_per_kwh" in data)
    if "recorder" not in hass.config.components:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="history_recorder")
    relay = None
    if not (daily or monthly) and "tariff_ils_per_kwh" in data:
        try:
            control = _entity(hass, co, data, False)
        except ServiceValidationError:
            pass
        else:
            if control.startswith(("light.", "switch.")):
                relay = control
    result = await get_instance(hass).async_add_executor_job(
        _read, hass, entity_id, start, stop, data, page_size, monthly, daily, relay, runs
    )
    if data.get("include_actor_names") is True and not runs and "records" in result:
        await _annotate_users(hass, entity_id, result["records"])
        if _entity(hass, co, data, False) != entity_id:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="history_device")
    return {"entity_id": entity_id, "scope": "entity", **result}
