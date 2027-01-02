"""Read / update per-device notification preferences with a verified readback."""

from __future__ import annotations

import asyncio
import struct
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .account import StaleSelection, checked_request
from .api import SwitcherApiError, SwitcherClient
from .const import DOMAIN
from .management import coordinator_for

EVENTS = {
    401: "on",
    402: "off",
    404: "peak_temperature",
    405: "zero_current",
    406: "up",
    407: "down",
}
SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): str,
        vol.Required("did"): vol.All(str, vol.Match(r"^[1-9][0-9]{0,9}$")),
        vol.Optional("event"): vol.In(list(EVENTS.values())),
        vol.Optional("enabled"): bool,
    },
    extra=vol.PREVENT_EXTRA,
)


def _limit(value: object) -> int:
    if type(value) not in (int, float) or not 1 <= value <= 100 or not float(value).is_integer():
        raise vol.Invalid("Expected an integer between 1 and 100")
    return int(value)


RECENT_SCHEMA = vol.Schema({
    vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
    vol.Optional("limit", default=20): _limit,
})


def read_preferences(client: SwitcherClient, did: int) -> dict[str, bool]:
    raw = checked_request(client, 0x1417, struct.pack("<II", client.uid, did))
    if not raw or len(raw) != 1 + raw[0] * 3:
        raise SwitcherApiError("Invalid notification list")
    result = {}
    for code, enabled in struct.iter_unpack("<HB", raw[1:]):
        if code not in EVENTS:
            continue
        name = EVENTS[code]
        if enabled not in (0, 1) or name in result:
            raise SwitcherApiError("Invalid notification setting")
        result[name] = bool(enabled)
    return result


def preferences(client: SwitcherClient, data: dict[str, Any]) -> dict[str, bool]:
    did = int(data["did"])
    if not 0 < did <= 0xFFFFFFFF or not any(
        str(d.get("DID")) == data["did"] for d in client.get_devices()
    ):
        raise StaleSelection
    current = read_preferences(client, did)
    if "event" not in data and "enabled" not in data:
        return current
    event = data.get("event")
    if event not in current or "enabled" not in data:
        raise StaleSelection
    if current[event] == data["enabled"]:
        return current
    code = next(key for key, value in EVENTS.items() if value == event)
    checked_request(
        client, 0x1418, struct.pack("<IIBHB", client.uid, did, 1, code, data["enabled"])
    )
    updated = read_preferences(client, did)
    if updated.get(event) != data["enabled"]:
        raise SwitcherApiError("Unconfirmed notification change")
    return updated


@callback
def register_notifications(hass: HomeAssistant) -> None:
    lock = asyncio.Lock()

    async def recent(call: ServiceCall) -> dict:
        co = coordinator_for(hass, call.data["config_entry_id"])
        try:
            return await co.inbox.async_recent_events(call.data["limit"])
        except StaleSelection as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="stale"
            ) from exc

    async_register_admin_service(
        hass, DOMAIN, "get_device_events", recent, RECENT_SCHEMA, SupportsResponse.ONLY
    )

    async def handle(call: ServiceCall) -> dict:
        async with lock:
            co = coordinator_for(hass, call.data["config_entry_id"])
            try:
                result = await hass.async_add_executor_job(preferences, co.client, call.data)
                return {"settings": result}
            except StaleSelection as exc:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="stale"
                ) from exc
            except (SwitcherApiError, OSError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="account_failed"
                ) from exc

    async_register_admin_service(
        hass, DOMAIN, "device_notifications", handle, SCHEMA, SupportsResponse.OPTIONAL
    )
