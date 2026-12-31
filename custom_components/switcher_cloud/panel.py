"""Admin-only Switcher overview, sourced exclusively from HA memory and Recorder."""

from __future__ import annotations

import logging
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import CONF_TARIFF, DOMAIN
from .devices import PRODUCTS, model_code
from .firmware import cached_version, display_version
from .local_reports import local_report
from .sensor import watts

_LOGGER = logging.getLogger(__name__)
_PATH = "switcher-cloud"
_MODULE = "/switcher_cloud_static/panel.js"
_REGISTERED = f"{DOMAIN}_panel"
_ENTRY_IDS = f"{DOMAIN}_panel_entries"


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
            })
        accounts.append({
            "entry": entry.entry_id,
            "tariff": entry.options.get(CONF_TARIFF),
            "watching": inbox["armed"],
            "saved": inbox["saved_count"],
            "devices": devices,
        })
    return accounts


async def report(hass: HomeAssistant, entry_id: str, key: str, days: int) -> dict:
    """Bind a bounded history request to the current account and circuit."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        not entry or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED
        or type(days) is not int or days not in (1, 7, 30)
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
    first = now.date() - timedelta(days=days - 1)
    start = dt_util.start_of_local_day(first).astimezone(UTC)
    stop = now.astimezone(UTC)
    result: dict[str, Any] = {"records": None, "usage": None}
    try:
        history = await local_report(hass, co, data, start, stop, 30, monthly=False)
        result["records"] = history["records"]
    except HomeAssistantError:
        pass  # History and power sensors can be disabled independently.
    try:
        rate = entry.options.get(CONF_TARIFF)
        usage = await local_report(
            hass, co, {**data, "tariff_ils_per_kwh": rate if rate is not None else 0},
            start, stop, 30, monthly=False, daily=True,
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


@websocket_api.websocket_command({"type": "switcher_cloud/overview"})
@websocket_api.require_admin
@callback
def overview_command(hass, connection, msg) -> None:
    connection.send_result(msg["id"], snapshot(hass))


@websocket_api.websocket_command({
    "type": "switcher_cloud/activity",
    vol.Required("entry"): str,
    vol.Required("key"): str,
    vol.Required("days"): vol.In([1, 7, 30]),
})
@websocket_api.require_admin
@websocket_api.async_response
async def activity_command(hass, connection, msg) -> None:
    try:
        result = await report(hass, msg["entry"], msg["key"], msg["days"])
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
