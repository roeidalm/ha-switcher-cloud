"""Admin-only Switcher overview, sourced exclusively from HA memory and Recorder."""

from __future__ import annotations

import logging
from datetime import UTC, date, timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import CONF_TARIFF, DOMAIN
from .devices import PRODUCTS, Family, classify_line, model_code
from .firmware import cached_version, display_version
from .history import _months
from .local_reports import _entity, local_report
from .onboarding import label_status
from .sensor import watts

_LOGGER = logging.getLogger(__name__)
_PATH = "switcher-cloud"
_MODULE = "/switcher_cloud_static/panel.js"
_REGISTERED = f"{DOMAIN}_panel"
_ENTRY_IDS = f"{DOMAIN}_panel_entries"


def _target(hass: HomeAssistant, entry, key: str, row: dict) -> dict:
    """Allow only a loaded entity for this exact account and circuit.

    The frontend confirms the action, checks this binding again, and invokes
    the existing HA service as the signed-in user. No generic command endpoint.
    """
    line = row.get("line_no", 0)
    if type(line) is not int or type(row.get("did_int")) is not int:
        return {}
    family, _, _ = classify_line(row.get("device_type", ""), line, row.get("line_type", 0))
    if (
        family is Family.UNKNOWN or family != row.get("family")
        or not (row.get("device_pwd") or (
            row.get("_lan_restored") is True and entry.runtime_data.lan.restored(key, row)
        ))
        or type(row.get("on")) is not bool
        or key != str(row["did_int"]) + (f"_L{line}" if line else "")
    ):
        return {}
    try:
        target = _entity(hass, entry.runtime_data, {
            "config_entry_id": entry.entry_id, "did": row["did_int"], "line_no": line,
        }, False)
    except HomeAssistantError:
        return {}
    registry = er.async_get(hass)
    entity = registry.async_get(target)
    state = hass.states.get(target)
    if not entity or not state or state.state in ("unavailable", "unknown"):
        return {}
    info = {"entity": target, "binding": entity.id}
    if row.get("timed") and target.startswith("switch."):
        maximum = row.get("auto_shutdown_s")
        info["timer"] = min(150, maximum // 60) if maximum and maximum > 0 else 150
    if row.get("on"):
        for field in ("time_remaining", "time_on"):
            sensor = registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{key}_{field}")
            item = registry.async_get(sensor) if sensor else None
            if item and item.config_entry_id == entry.entry_id and not item.disabled:
                reading = hass.states.get(item.entity_id)
                if reading and reading.state not in ("unknown", "unavailable"):
                    seconds = reading.attributes.get("seconds")
                    if type(seconds) is int and seconds >= 0:
                        info[field] = seconds
    return {"target": info}


def snapshot(hass: HomeAssistant) -> list[dict]:
    """Allowlist UI fields. Never forward an account row or an inbox message."""
    accounts = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        co = entry.runtime_data
        inbox = co.inbox.status()
        devices = []
        for key, row in (co.data or {}).items():
            online = bool(co.last_update_success and row.get("online"))
            code = model_code(row.get("device_type"))
            devices.append({
                "key": key,
                "name": str(row.get("name") or "Switcher")[:96],
                "model": PRODUCTS.get(code, code or "Switcher"),
                "family": row.get("family"),
                "line": row.get("line_no", 0),
                "boiler": bool(row.get("boiler")),
                "owner": bool(row.get("owner")),
                "online": online,
                "source": row.get("state_source", "cloud") if online else None,
                "control_mode": row.get("control_mode", "cloud"),
                "on": row.get("on") if online else None,
                "power": watts(row) if online else None,
                "position": row.get("position") if online else None,
                "temperature": row.get("temperature") if online else None,
                "firmware": display_version(row.get("firmware")),
                "catalog": cached_version(co, code) if code else None,
                **(_target(hass, entry, key, row) if online else {}),
            })
        accounts.append({
            "entry": entry.entry_id,
            "tariff": entry.options.get(CONF_TARIFF),
            "watching": inbox["armed"],
            "saved": inbox["saved_count"],
            "devices": devices,
        })
    return accounts


async def report(
    hass: HomeAssistant, entry_id: str, key: str, days: int | None = None, *,
    start_date: str | None = None, end_date: str | None = None, months: int | None = None,
) -> dict:
    """Bind a bounded history request to the current account and circuit."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        not entry or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED
    ):
        raise ValueError
    co = entry.runtime_data
    row = (co.data or {}).get(key)
    if not row:
        raise ValueError
    identity = ("did_int", "line_no", "line_type", "dmac", "device_type", "owner")
    original = tuple(row.get(field) for field in identity)
    data = {
        "config_entry_id": entry_id,
        "did": row["did_int"],
        "line_no": int(row.get("line_no") or 0),
        "page": 1,
    }
    now = dt_util.now()
    last = now.date()
    if months is not None:
        if type(months) is not int or months not in (3, 6, 12) or any(
            val is not None for val in (days, start_date, end_date)
        ):
            raise ValueError
        first = _months(last, 1 - months)
    elif start_date is not None or end_date is not None:
        if days is not None or not isinstance(start_date, str) or not isinstance(end_date, str):
            raise ValueError
        first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if (
            not date(1970, 1, 1) <= first <= last <= now.date()
            or (last - first).days >= 366
        ):
            raise ValueError
    else:
        if type(days) is not int or days not in (1, 7, 30):
            raise ValueError
        first = last - timedelta(days=days - 1)
    monthly = months is not None or (last - first).days >= 31
    start = dt_util.start_of_local_day(first).astimezone(UTC)
    stop = min(now, dt_util.start_of_local_day(last + timedelta(days=1))).astimezone(UTC)
    result: dict[str, Any] = {"records": None, "usage": None}
    try:
        history = await local_report(hass, co, data, start, stop, 90, monthly=False, runs=True)
        result["records"] = history["records"]
        if "activity" in history:
            result["activity"] = history["activity"]
    except HomeAssistantError:
        pass  # History and power sensors can be disabled independently.
    try:
        rate = entry.options.get(CONF_TARIFF)
        usage = await local_report(
            hass, co, {**data, "tariff_ils_per_kwh": rate if rate is not None else 0},
            start, stop, 30, monthly=monthly, daily=True,
        )
        result["usage"] = {
            "estimated_kwh": usage["estimated_kwh"],
            "estimated_cost_ils": usage["estimated_cost_ils"] if rate is not None else None,
            "drawing_seconds": usage["drawing_seconds"],
            "missing_seconds": usage["missing_seconds"],
            "observed_seconds": usage["observed_seconds"],
            "days": usage["days"],
        }
    except HomeAssistantError:
        pass
    if (
        entry.state is not ConfigEntryState.LOADED or entry.runtime_data is not co
        or tuple((co.data or {}).get(key, {}).get(field) for field in identity) != original
    ):
        raise ValueError
    return result


@websocket_api.websocket_command({
    "type": "switcher_cloud/label_status",
    vol.Required("entry"): str,
    vol.Required("mac"): vol.All(str, vol.Match(r"^[0-9a-f]{12}\Z")),
})
@websocket_api.require_admin
@callback
def label_command(hass, connection, msg) -> None:
    """The browser strips the QR link and sends only the hardware address."""
    entry = hass.config_entries.async_get_entry(msg["entry"])
    selected = entry if entry and entry.domain == DOMAIN else None
    connection.send_result(msg["id"], label_status(selected, msg["mac"]))


@websocket_api.websocket_command({"type": "switcher_cloud/overview"})
@websocket_api.require_admin
@callback
def overview_command(hass, connection, msg) -> None:
    connection.send_result(msg["id"], snapshot(hass))


@websocket_api.websocket_command({
    "type": "switcher_cloud/activity",
    vol.Required("entry"): str,
    vol.Required("key"): str,
    vol.Optional("days"): vol.In([1, 7, 30]),
    vol.Optional("months"): vol.In([3, 6, 12]),
    vol.Optional("start_date"): vol.All(str, vol.Match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")),
    vol.Optional("end_date"): vol.All(str, vol.Match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")),
})
@websocket_api.require_admin
@websocket_api.async_response
async def activity_command(hass, connection, msg) -> None:
    try:
        result = await report(
            hass, msg["entry"], msg["key"], msg.get("days"), months=msg.get("months"),
            start_date=msg.get("start_date"), end_date=msg.get("end_date"),
        )
    except (ValueError, HomeAssistantError):
        connection.send_error(msg["id"], "not_found", "Device unavailable")
        return
    connection.send_result(msg["id"], result)


async def setup_panel(hass: HomeAssistant) -> None:
    """Serve the bundled module only when the HA frontend is enabled."""
    if "frontend" not in hass.config.components or not hass.http:
        return
    try:
        await hass.http.async_register_static_paths([
            StaticPathConfig(_MODULE, str(Path(__file__).with_name("panel.js")), False)
        ])
    except (OSError, RuntimeError, ValueError):
        _LOGGER.warning("Switcher overview unavailable. Could not serve the panel module")
        return
    websocket_api.async_register_command(hass, overview_command)
    websocket_api.async_register_command(hass, activity_command)
    websocket_api.async_register_command(hass, label_command)
    hass.data[_ENTRY_IDS] = set()


async def add_panel(hass: HomeAssistant, entry_id: str) -> None:
    if _ENTRY_IDS not in hass.data:
        return
    if not hass.data.get(_REGISTERED):
        try:
            await panel_custom.async_register_panel(
                hass, frontend_url_path=_PATH, webcomponent_name="switcher-cloud-overview",
                sidebar_title="Switcher", sidebar_icon="mdi:water-boiler",
                module_url=_MODULE, require_admin=True, embed_iframe=False,
            )
        except ValueError:
            _LOGGER.warning("Switcher overview unavailable. Sidebar path already registered")
            return
        hass.data[_REGISTERED] = True
    hass.data[_ENTRY_IDS].add(entry_id)


@callback
def remove_panel(hass: HomeAssistant, entry_id: str) -> None:
    if _ENTRY_IDS not in hass.data:
        return
    entries = hass.data[_ENTRY_IDS]
    entries.discard(entry_id)
    if not entries and hass.data.pop(_REGISTERED, False):
        frontend.async_remove_panel(hass, _PATH)
