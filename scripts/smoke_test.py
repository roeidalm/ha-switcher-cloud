"""Start an isolated HA instance, simulate an empty account and a new shared fleet."""

from __future__ import annotations

import asyncio
import base64
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.runner import create_event_loop

ROOT = Path(__file__).resolve().parents[1]


async def run(directory: str) -> None:
    Path(directory, "custom_components").symlink_to(ROOT / "custom_components")
    hass = HomeAssistant(directory)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    assert await bootstrap.async_from_config_dict(
        {
            "homeassistant": {
                "name": "Offline test",
                "time_zone": "Asia/Jerusalem",
                "latitude": 32.0,
                "longitude": 34.0,
                "elevation": 10,
                "unit_system": "metric",
                "currency": "ILS",
                "country": "IL",
                "language": "he",
            }
        },
        hass,
    )
    await hass.async_start()
    try:
        flow = hass.config_entries.flow
        start = await flow.async_init("switcher_cloud", context={"source": "user"})
        print("Config flow", start["type"], start.get("menu_options"))
        fid = start["flow_id"]
        login = await flow.async_configure(fid, {"next_step_id": "login"})
        assert login["step_id"] == "login"
        from custom_components.switcher_cloud.account import Invitation
        from custom_components.switcher_cloud.api import SwitcherClient
        from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS

        offers = [Invitation(123, "Share", "A shared home", 0, 55)]
        fleet = {}
        for did, product in enumerate(PRODUCTS, 100):
            status = bytearray(65 if product in PANEL_LINES else 32)
            if product == "0E01":
                status[4:7] = bytes([4, 24, 16])
                status[9:17] = b"ELEC7022"
            for n, kind in enumerate(PANEL_LINES.get(product, (0,)), 1):
                dev = {
                    "DID": did,
                    "DeviceType": product,
                    "FirmwareVersion": "021A",
                    "DeviceName": "Test " + product,
                    "LineNo": n if kind else 0,
                    "LineType": kind,
                    "UserType": 2,
                    "OnlineStatus": 1,
                    "WorkStatus": base64.b64encode(status).decode(),
                }
                row = SwitcherClient.device_state(dev)
                fleet[SwitcherClient.state_key(dev)] = dict(row, device_pwd="mock")
        with (
            patch(
                "custom_components.switcher_cloud.config_flow.validate_input",
                return_value={"uid": 11},
            ),
            patch.object(SwitcherClient, "start_listener"),
            patch.object(SwitcherClient, "poll", return_value={}) as poll,
            patch("custom_components.switcher_cloud.options.invitations", return_value=(offers, 0)),
            patch("custom_components.switcher_cloud.options.respond") as respond,
        ):
            result = await flow.async_configure(
                fid, {"email": "test@example.invalid", "password": "unused"}
            )
            await hass.async_block_till_done()
            entry = result["result"]
            print("Entry", entry.state)
            assert entry.state.value == "loaded"
            opt = hass.config_entries.options
            opts = await opt.async_init(entry.entry_id)
            fid = opts["flow_id"]
            inbox = await opt.async_configure(fid, {"next_step_id": "inbox"})
            assert inbox["step_id"] == "inbox"
            confirm = await opt.async_configure(fid, {"invitation": "123", "decision": "accept"})
            assert confirm["step_id"] == "confirm"
            respond.assert_not_called()
            poll.return_value = fleet
            await opt.async_configure(fid, {"confirm_action": "accept"})
            respond.assert_called_once()
            await hass.async_block_till_done()
            counts = Counter(s.domain for s in hass.states.async_all())
            print("Fleet", len(PRODUCTS), len(fleet), counts)
            print("Actions", sorted(hass.services.async_services()["switcher_cloud"]))
            assert counts["climate"] == 1 and counts["light"] == 16 and counts["cover"] == 5
            assert counts["water_heater"] == 6 and counts["switch"] == 13
            assert counts["update"] == 4
            assert len(hass.services.async_services()["switcher_cloud"]) >= 19
            opts = await opt.async_init(entry.entry_id)
            fid = opts["flow_id"]
            await opt.async_configure(fid, {"next_step_id": "browse"})
            key = next(iter(fleet))
            await opt.async_configure(fid, {"device": key, "report": "firmware_info"})
            report = await opt.async_configure(fid, {"check_latest": False})
            assert report["step_id"] == "version"
            assert report["description_placeholders"]["installed"] == "2.26"
            await opt.async_configure(fid, {})
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await hass.async_stop(force=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(directory), loop_factory=create_event_loop)
