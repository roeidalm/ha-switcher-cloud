"""One-shot passive LAN discovery for a device selected in the options flow."""

from __future__ import annotations

import asyncio
import re

from aioswitcher.bridge import SwitcherBridge
from aioswitcher.device import SwitcherBase
from homeassistant.core import HomeAssistant, callback

from .devices import model_code
from .lan_config import MODELS, SL04, valid_host

_LISTEN_SECONDS = 6


def _mac(value: object) -> str | None:
    """Normalize a unicast MAC without discarding arbitrary punctuation."""
    if not isinstance(value, str):
        return None
    value = value.lower()
    if re.fullmatch(r"[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}", value):
        value = value.replace(":", "").replace("-", "")
    elif re.fullmatch(r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}", value):
        value = value.replace(".", "")
    if not re.fullmatch("[0-9a-f]{12}", value) or value == "000000000000" or int(value[:2], 16) & 1:
        return None
    return value


async def discover(hass: HomeAssistant, st: dict) -> dict[str, str] | None:
    """Suggest one unambiguous LAN endpoint without querying or logging into a device."""
    mac = _mac(st.get("dmac"))
    model = MODELS.get(model_code(st.get("device_type")) or "")
    if not mac or not model or model is SL04 or hass.is_stopping:
        return None

    match: dict[str, str] | None = None
    ambiguous = False

    @callback
    def receive(device: SwitcherBase) -> None:
        nonlocal match, ambiguous
        if ambiguous or device.device_type != model or _mac(device.mac_address) != mac:
            return
        if (
            not valid_host(device.ip_address)
            or not isinstance(device.device_id, str)
            or not re.fullmatch("[0-9a-fA-F]{6}", device.device_id)
            or not isinstance(device.device_key, str)
            or not re.fullmatch("[0-9a-fA-F]{2}", device.device_key)
        ):
            return
        endpoint = {
            "host": device.ip_address,
            "device_id": device.device_id.lower(),
            "device_key": device.device_key.lower(),
        }
        if match is not None and match != endpoint:
            ambiguous = True
        else:
            match = endpoint

    # switcher_kis has no public discovery lookup. Listen for the whole window
    # so a second, conflicting broadcast cannot silently select the wrong host.
    bridge = SwitcherBridge(receive)
    try:
        try:
            async with asyncio.timeout(2):
                await bridge.start()
            await asyncio.sleep(_LISTEN_SECONDS)
        finally:
            # start() binds several ports and can fail after a partial bind.
            await bridge.stop()
    except OSError:
        return None
    return None if ambiguous or hass.is_stopping else match
