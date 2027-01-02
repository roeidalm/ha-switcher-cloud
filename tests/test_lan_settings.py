"""Offline local settings tests. All device, socket and account adapters are mocks."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from aioswitcher.api.messages import SwitcherBaseResponse
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan, lan_api, settings
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator

ROW = {
    "did_int": 42,
    "device_type": "01A8",
    "family": "plug",
    "device_pwd": "placeholder",
    "owner": True,
    "online": True,
    "boiler": False,
    "line_no": 0,
    "line_type": 0,
    "dmac": "02:11:22:33:44:55",
    "name": "Office",
    "autoclosing": 7200,
    "control_mode": "local",
}
CFG = {
    "model": ROW["device_type"],
    "dmac": ROW["dmac"],
    "mode": "local",
    "host": "192.168.1.12",
    "device_id": "a121b3",
    "device_key": "0f",
    "token": None,
}


@pytest.fixture
def paired(hass, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"account": "example@example.test", "password": "unused"},
        options={"lan": {"42": CFG.copy()}},
    )
    entry.add_to_hass(hass)
    co = SwitcherCloudCoordinator(hass, entry)
    entry.runtime_data = co
    co.client = Mock(uid=4, login_rejected=False, auth_error=False)
    co.data = {"42": ROW.copy()}
    co.lan.account = co.data
    api = AsyncMock()
    api.set_device_name.return_value = api.set_auto_shutdown.return_value = SwitcherBaseResponse(
        b"ok"
    )
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = api
    monkeypatch.setattr(lan, "SwitcherApi", factory)
    monkeypatch.setattr(lan, "VERIFY_DELAYS", (0, 0))
    monkeypatch.setattr(lan, "_observe", AsyncMock(return_value={"on": False}))
    yield co, api
    co.client.send_control.assert_not_called()
    co.client.send_control_single.assert_not_called()
    co.client.request.assert_not_called()
    co.stop_realtime()


async def rename(co, name="New name"):
    args = settings.SCHEMAS["rename_device"](
        {"config_entry_id": "test", "did": 42, "name": name, "transport": "local"}
    )
    return await settings._settings(co, "rename_device", args)


@pytest.mark.parametrize("code", ["01A1", "01A7", "01A8", "030B", "030F", "0317"])
async def test_local_rename_is_confirmed_after_refresh_without_lock_deadlock(paired, code):
    co, api = paired
    st = co.data["42"]
    st.update(device_type=code, boiler=code != "01A8")
    co.lan.bindings["42"]["model"] = code
    co.client.poll.side_effect = [{"42": st.copy()}, {"42": {**st, "name": "New name"}}]
    assert await rename(co) == {"name": "New name", "verified": True, "transport": "local"}
    api.set_device_name.assert_awaited_once_with("New name")
    assert co.client.poll.call_count == 2


@pytest.mark.parametrize("name", ["A" * 33, "א" * 17, "X\nY", " "])
async def test_local_name_encoding_rejected_before_connect(paired, name):
    co, api = paired
    from voluptuous import Invalid

    with pytest.raises((HomeAssistantError, Invalid)):
        await rename(co, name)
    lan._observe.assert_not_awaited()
    api.set_device_name.assert_not_awaited()


@pytest.mark.parametrize("issue", ["owner", "offline", "unpaired", "model", "renamed"])
async def test_local_name_requires_online_bound_owner(paired, issue):
    co, api = paired
    if issue == "owner":
        co.data["42"]["owner"] = False
    elif issue == "offline":
        co.lan.cloud_available = False
    elif issue == "unpaired":
        co.lan.bindings.clear()
    elif issue == "model":
        co.data["42"].update(device_type="0C01", family="curtain")
        co.lan.bindings["42"].update(model="0C01", device_key="00")
    else:

        async def changed(*args):
            co.data["42"]["name"] = "Other"
            return {"on": False}

        lan._observe.side_effect = changed
    with pytest.raises(HomeAssistantError):
        await rename(co)
    api.set_device_name.assert_not_awaited()


@pytest.mark.parametrize("issue", ["ack", "timeout", "stale", "lost"])
async def test_unverified_rename_is_never_replayed(paired, issue):
    co, api = paired
    co.client.poll.return_value = {"42": ROW.copy()}
    if issue == "ack":
        api.set_device_name.return_value = SwitcherBaseResponse(b"")
    elif issue == "timeout":
        api.set_device_name.side_effect = TimeoutError("private")
    elif issue == "lost":
        co.client.poll.return_value = {}
    with pytest.raises(HomeAssistantError) as exc:
        await rename(co)
    assert exc.value.translation_key == "lan_uncertain" and "private" not in str(exc.value)
    api.set_device_name.assert_awaited_once()


@pytest.mark.parametrize("minutes", [61, 1439])
async def test_plug_auto_off_local_settings_service(paired, minutes):
    co, api = paired
    lan._observe.side_effect = [{"autoclosing": 7200}, {"autoclosing": minutes * 60}]
    result = await settings._settings(
        co, "plug_auto_off", {"did": 42, "minutes": minutes, "confirm": True}
    )
    assert result == {"seconds": minutes * 60, "app_unlimited": False}
    api.set_auto_shutdown.assert_awaited_once_with(timedelta(minutes=minutes))


@pytest.mark.parametrize(
    "changes,seconds",
    [
        ({}, 0),
        ({}, 108000),
        ({}, 3600),
        ({}, 3661),
        ({}, 86400),
        ({}, True),
        ({"owner": False}, 3660),
        ({"boiler": True}, 3660),
        ({"device_type": "030B"}, 3660),
    ],
)
async def test_plug_auto_off_cannot_disable_or_change_other_devices(paired, changes, seconds):
    _, api = paired
    with pytest.raises(ValueError):
        await lan_api.write(api, {**ROW, **changes}, "plug_auto_off", {"seconds": seconds})
    api.set_auto_shutdown.assert_not_awaited()


@pytest.mark.parametrize("name", ["A", "מנורה", "זוית", "Xé", "א" * 16])
async def test_byte_padded_local_name_is_exactly_32_bytes(paired, name):
    co, api = paired
    api._login.return_value = ("00000000", SimpleNamespace(session_id="01020304", successful=True))
    api._send_packet.return_value = b"ack"
    co.client.poll.return_value = {"42": {**ROW, "name": name}}
    assert await rename(co, name) == {"name": name, "verified": True, "transport": "local"}
    api.set_device_name.assert_not_awaited()
    api._send_packet.assert_awaited_once()
    frame = bytes.fromhex(api._send_packet.await_args.args[1])
    assert len(frame) == 112 and frame[80:] == name.encode().ljust(32, b"\0")


@pytest.mark.parametrize("direction", [1, 2, 3, 4])
async def test_owner_v4_local_orientation(paired, direction):
    co, api = paired
    old = 4 if direction == 1 else 1
    co.data["42"].update(device_type="0317", mounting_direction=old, boiler=True)
    co.lan.bindings["42"]["model"] = "0317"
    api._login.return_value = ("00000000", SimpleNamespace(session_id="01020304", successful=True))
    api._send_packet.return_value = b"ack"
    lan._observe.side_effect = [{"mounting_direction": old}, {"mounting_direction": direction}]
    saved = await settings._settings(
        co, "mounting_direction", {"did": 42, "direction": direction, "confirm": True}
    )
    assert saved == {"direction": direction}
    api._send_packet.assert_awaited_once()
    data = bytes.fromhex(api._send_packet.await_args.args[1])
    assert data[80:] == bytes((5, 1, 0, direction))
    assert len(data) == 84 and int.from_bytes(data[2:4], "little") == 88
    api.set_auto_shutdown.assert_not_awaited()


@pytest.mark.parametrize("reading", [{}, {"mounting_direction": 2}])
async def test_no_orientation_with_stale_or_missing_data(paired, reading):
    co, api = paired
    co.data["42"].update(device_type="0317", mounting_direction=1, boiler=True)
    co.lan.bindings["42"]["model"] = "0317"
    lan._observe.return_value = reading
    with pytest.raises(HomeAssistantError):
        await settings._settings(
            co, "mounting_direction", {"did": 42, "direction": 3, "confirm": True}
        )
    api._send_packet.assert_not_called()


BEFORE = {"on": False, "remaining": 0, "secs_on": 0, "autoclosing": 7200, "isdelay": 0}
RUNNING = dict(BEFORE, on=True, remaining=599, secs_on=1, isdelay=1)


@pytest.fixture
def panel(paired):
    co, api = paired
    co.data = {"42_L2": dict(
        ROW, device_type="0F05", family="mix", line_type=3, line_no=2, timed=True,
    )}
    co.lan.account = co.data
    co.lan.bindings["42"].update(model="0F05", device_key="00", token="A" * 22 + "==")
    co.client.pwd_block.return_value = bytes(32)
    api._login.return_value = ("00000000", SimpleNamespace(successful=True))
    api._device_id, api._token = CFG["device_id"], "11223344"
    api._send_packet.return_value = b"ack"
    yield co, api
    api.set_light.assert_not_awaited()
    api.control_device.assert_not_awaited()


async def test_local_lighting_timer_checks_the_new_countdown(panel):
    co, api = panel
    lan._observe.side_effect = [BEFORE, RUNNING]
    await co.async_set_switch("42_L2", True, run_seconds=600)
    api._send_packet.assert_awaited_once()
    assert co.run_hint["42_L2"][0] == 599
    assert co.data["42_L2"]["remaining"] == 599


@pytest.mark.parametrize("minutes", [0, 61, 1439])
async def test_local_lighting_limit_verifies_without_toggling(panel, minutes):
    co, api = panel
    lan._observe.side_effect = [BEFORE, dict(BEFORE, autoclosing=minutes * 60)]
    result = await settings._settings(
        co, "light_auto_off",
        {"did": 42, "line_no": 2, "minutes": minutes, "confirm_disable": not minutes},
    )
    assert result == {"minutes": minutes}
    api._send_packet.assert_awaited_once()
    assert co.data["42_L2"]["on"] is False


@pytest.mark.parametrize("problem", ["short", "changed", "guest", "revoked", "template"])
async def test_local_lighting_limit_rejects_invalid_preflight(panel, problem, monkeypatch):
    co, api = panel
    lan._observe.return_value = BEFORE
    if problem == "short":
        lan._observe.return_value = {"on": False}
    elif problem == "changed":
        lan._observe.return_value = dict(BEFORE, autoclosing=3660)
    elif problem == "guest":
        co.data["42_L2"]["owner"] = False
    elif problem == "template":
        monkeypatch.setattr(lan_api.packets, "SET_LIGHT_PRECOMMAND", "3709")
    else:
        async def revoked():
            co.data["42_L2"]["owner"] = False
            return "00000000", SimpleNamespace(successful=True)
        api._login.side_effect = revoked
    with pytest.raises(HomeAssistantError):
        await settings._settings(co, "light_auto_off", {"did": 42, "line_no": 2, "minutes": 90})
    api._send_packet.assert_not_awaited()


@pytest.mark.parametrize("after", [
    {"on": True}, dict(RUNNING, isdelay=0), dict(RUNNING, remaining=1), None,
])
async def test_uncertain_local_lighting_never_replays_over_cloud(panel, after):
    co, api = panel
    co.lan.bindings["42"]["mode"] = "prefer_local"
    co.data["42_L2"]["control_mode"] = "prefer_local"
    lan._observe.side_effect = [BEFORE, after, after]
    if after is None:
        api._send_packet.side_effect = TimeoutError
    with pytest.raises(HomeAssistantError) as exc:
        await co.async_set_switch("42_L2", True, run_seconds=600)
    assert exc.value.translation_key == "lan_uncertain"
    api._send_packet.assert_awaited_once()
