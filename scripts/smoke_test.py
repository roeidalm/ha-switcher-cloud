"""Start an isolated HA instance, simulate an empty account and a new shared fleet."""

from __future__ import annotations

import asyncio
import base64
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        from custom_components.switcher_cloud.account import INBOX_HEADER, MESSAGE
        from custom_components.switcher_cloud.api import SwitcherClient
        from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS
        from custom_components.switcher_cloud.inbox import inbox_store

        page = INBOX_HEADER.pack(1, 0) + MESSAGE.pack(
            123, 108, 0, 0, 55, b"Share", 2, 1, 0, 0, 0, 0, b"", 0, 13
        ) + b"A shared home"

        def simulate_login(client):
            client.uid = 11
            return {}
        fleet = {}
        for did, product in enumerate(PRODUCTS, 100):
            status = bytearray(65 if product in PANEL_LINES else 32)
            if product == "0E01":
                status[4:7] = bytes([4, 24, 16])
                status[9:17] = b"ELEC7022"
            for n, kind in enumerate(PANEL_LINES.get(product, (0,)), 1):
                dev = {
                    "DID": did,
                    "DMAC": f"02{did:010x}",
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
            patch.object(SwitcherClient, "poll", autospec=True, side_effect=simulate_login) as poll,
            patch("custom_components.switcher_cloud.inbox.fetch_page", return_value=page) as read,
            patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
        ):
            result = await flow.async_configure(
                fid, {"email": "test@example.invalid", "password": "unused"}
            )
            await hass.async_block_till_done()
            entry = result["result"]
            print("Entry", entry.state)
            assert entry.state.value == "loaded"
            inbox_cache = entry.runtime_data.inbox
            assert (await inbox_cache.async_watch("start"))["armed"]
            await inbox_cache.async_list()
            assert not inbox_cache.armed and not inbox_cache.status()["storage_failed"]
            disk = await inbox_store(hass, entry.entry_id).async_load()
            assert base64.b64decode(disk["frames"]["first_share"]["body"]) == page
            assert "123" in disk["offers"]
            read.return_value = INBOX_HEADER.pack(0, 0)
            opt = hass.config_entries.options
            opts = await opt.async_init(entry.entry_id)
            fid = opts["flow_id"]
            inbox = await opt.async_configure(fid, {"next_step_id": "inbox"})
            assert inbox["step_id"] == "inbox"
            confirm = await opt.async_configure(fid, {"invitation": "123", "decision": "accept"})
            assert confirm["step_id"] == "confirm_saved"
            respond.assert_not_called()
            poll.side_effect = None
            poll.return_value = fleet
            await opt.async_configure(fid, {"confirm_action": "accept"})
            respond.assert_called_once()
            await hass.async_block_till_done()
            counts = Counter(s.domain for s in hass.states.async_all())
            print("Fleet", len(PRODUCTS), len(fleet), counts)
            print("Actions", sorted(hass.services.async_services()["switcher_cloud"]))
            from custom_components.switcher_cloud import panel

            # Use HA's actual WebSocket decorators and sidebar registry. Only
            # static path registration is mocked, so no HTTP server is started.
            with patch.object(hass, "http", SimpleNamespace(async_register_static_paths=AsyncMock())):
                hass.config.components.add("frontend")
                try:
                    await panel.setup_panel(hass)
                    await panel.add_panel(hass, entry.entry_id)
                    assert len(panel.snapshot(hass)[0]["devices"]) == len(fleet)
                    msg = {"type": "switcher_cloud/activity", "id": 1, "entry": entry.entry_id,
                           "key": next(iter(fleet)), "days": 7}
                    assert panel.activity_command._ws_schema(msg) == msg
                    panel.remove_panel(hass, entry.entry_id)
                finally:
                    hass.config.components.remove("frontend")
            print("Admin panel, device inventory and WebSocket schema OK")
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
            touch = next(k for k, row in fleet.items() if row["device_type"] == "030B")
            assert not hass.states.async_entity_ids("button")
            fid = (await opt.async_init(entry.entry_id))["flow_id"]
            await opt.async_configure(fid, {"next_step_id": "shortcuts"})
            step = await opt.async_configure(fid, {"device": touch})
            assert step["step_id"] == "shortcut_add"
            with patch.object(entry.runtime_data, "async_set_switch") as press:
                await opt.async_configure(fid, {"command": "run_15", "confirm": True})
                await hass.async_block_till_done()
                button, = hass.states.async_entity_ids("button")
                press.assert_not_awaited()
                await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
                assert press.await_count == 1 and press.await_args.kwargs["run_seconds"] == 900
                uid, = entry.options["shortcuts"]
                fid = (await opt.async_init(entry.entry_id))["flow_id"]
                await opt.async_configure(fid, {"next_step_id": "shortcuts"})
                await opt.async_configure(fid, {"device": uid})
                await opt.async_configure(fid, {"confirm": True})
                await hass.async_block_till_done()
                assert not hass.states.async_entity_ids("button")
            print("Opt-in shortcut, simulated timed action and removal OK")
            with (
                patch("custom_components.switcher_cloud.lan.SwitcherApi") as local,
                patch("custom_components.switcher_cloud.lan.lan_api.read") as sample,
                patch("custom_components.switcher_cloud.lan.lan_api.write") as send,
                patch.object(SwitcherClient, "send_control_single") as cloud,
                patch.object(SwitcherClient, "session_ready", return_value=True),
                patch.object(SwitcherClient, "get_devices", return_value=[
                    {"DID": int(touch), "DeviceType": "030B", "UserType": 2, "DMAC": fleet[touch]["dmac"]}
                ]),
            ):
                sample.return_value = {"on": False, "power_raw": 0, "remaining": 0}
                fid = (await opt.async_init(entry.entry_id))["flow_id"]
                await opt.async_configure(fid, {"next_step_id": "lan"})
                step = await opt.async_configure(fid, {
                    "device": touch, "mode": "prefer_local", "discover": False,
                })
                assert step["step_id"] == "lan_manual"
                local.assert_not_called()
                await opt.async_configure(fid, {
                    "host": "192.168.50.61", "device_id": "aabbcc",
                    "device_key": "22", "confirm": True,
                })
                await hass.async_block_till_done()
                co = entry.runtime_data
                assert co.data[touch]["state_source"] == "lan"
                sample.side_effect = [sample.return_value, {"on": True, "power_raw": 700}]
                await co.async_set_switch(touch, True)
                send.assert_awaited_once()
                cloud.assert_not_called()
                assert co.data[touch]["on"] is True
                fid = (await opt.async_init(entry.entry_id))["flow_id"]
                await opt.async_configure(fid, {"next_step_id": "lan"})
                await opt.async_configure(fid, {"device": touch, "mode": "cloud"})
                await hass.async_block_till_done()
                assert "lan" not in entry.options and "state_source" not in co.data[touch]
                print("Mock LAN pairing, read, confirmed write and unpair OK")
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await hass.async_stop(force=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(directory), loop_factory=create_event_loop)
