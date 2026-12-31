"""Redacted account diagnostics, without inbox contents or raw device snapshots."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import SwitcherCloudConfigEntry

TO_REDACT = {
    "password",
    "account",
    "device_pwd",
    "dmac",
    "name",
    "did",
    "did_int",
    "workstatus_hex",
    "product_features",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SwitcherCloudConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "update_interval": str(coordinator.update_interval),
        },
        "connection": dict(coordinator.client.stats),
        "inbox": coordinator.inbox.status(),
        "devices": {
            f"device_{i}": async_redact_data(st, TO_REDACT)
            for i, st in enumerate((coordinator.data or {}).values())
        },
        "note": "Model mapping is experimental. DeviceType is main_type and sub_type as two hex bytes.",
    }
