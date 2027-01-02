"""Switcher settings, exercised through the HA service registry with a fake account."""

import json
import struct
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.switcher_cloud import settings
from custom_components.switcher_cloud.api import SwitcherAuthError, SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator
from custom_components.switcher_cloud.devices import (
    PANEL_LINES,
    PRODUCTS,
    classify_line,
    parse_curtain,
)

PANEL = {"did": 100, "line_no": 2}
PAIR = {**PANEL, "linked_did": 200, "linked_line_no": 1}
ONE_LINK = struct.pack("<HIIB32sIB32s", 1, 47, 100, 2, "סלון".encode(), 200, 1, b"Hall")
SOURCE = struct.pack("<HIBBB32sH32s", 1, 100, 2, 15, 1, "סלון".encode(), 8, b"Home")
TARGET = struct.pack("<HIBBB32sH32s", 1, 200, 1, 15, 4, b"Hall", 8, b"Home")


def device(did, model, line=0):
    line_type = PANEL_LINES[model][line - 1] if line else 0
    return {
        "did_int": did,
        "device_type": model,
        "line_no": line,
        "line_type": line_type,
        "family": classify_line(model, line, line_type)[0].value,
        "owner": True,
        "online": True,
        "name": "Before",
        "device_pwd": "fake",
    }


@pytest.fixture
def co(hass, monkeypatch):
    obj = Mock(hass=hass, async_refresh=AsyncMock(), last_update_success=True, _stopped=False)
    obj.data = {
        "100_L2": device(100, "0F01", 2),
        "200_L1": device(200, "0F04", 1),
        "100_L3": device(100, "0F01", 3),
        "300": device(300, "031F"),
        "400": device(400, "0321"),
        "500": device(500, "0C02"),
    }
    obj.require_device = lambda key: SwitcherCloudCoordinator.require_device(obj, key)
    obj.client.uid = 31
    obj.client.session = 77
    obj.client.pwd_block.return_value = b"*" * 32
    obj.client.request.return_value = {"cmd": 0x0202, "body": b"", "errcode": 0}
    monkeypatch.setattr(settings, "VERIFY_DELAYS", (0, 0))
    monkeypatch.setattr(settings, "coordinator_for", lambda *_: obj)
    settings.register_settings(hass)
    return obj


async def call(hass, service, *, context=None, **data):
    return await hass.services.async_call(
        DOMAIN,
        service,
        {"config_entry_id": "test", **data},
        blocking=True,
        return_response=True,
        context=context,
    )


@pytest.mark.parametrize("model", sorted(PRODUCTS))
async def test_rename_each_known_model(hass, co, model):
    line = len(PANEL_LINES.get(model, ()))
    st = device(601, model, line)
    co.data[f"601_L{line}" if line else "601"] = st
    name = "חדר שינה"
    command = 0x1309 if line else 0x0202

    def reply(cmd, raw, **kwargs):
        assert cmd == command
        if line:
            assert json.loads(raw) == {"DID": 601, "lineNo": line, "deviceName": name}
            assert kwargs == {"encrypted": False, "relation_id": bytes(6)}
        else:
            single = model in {"01A1", "01A7", "01A8", "030B", "030F", "0317"}
            assert kwargs["relation_id"] == struct.pack("<I2x", 601)
            assert kwargs["encrypted"] is single
            if single:
                assert kwargs["control"] == 0x0100 and kwargs["version"] == b"\x02\x32"
            assert raw == struct.pack(
                "<II32s32s", 601, 31, b"fake" if single else b"*" * 32, name.encode()
            )
        st["name"] = name
        return {"cmd": cmd, "errcode": 0, "body": b""}

    co.client.request.side_effect = reply
    result = await call(hass, "rename_device", did="601", line_no=line, name=name)
    assert result == {"name": name, "verified": True}
    co.client.request.assert_called_once()
    assert co.async_refresh.await_count == 2


@pytest.mark.parametrize("name", [" ", "a\x00b", "א" * 17])
def test_do_not_truncate_names(name):
    with pytest.raises(vol.Invalid):
        settings.SCHEMAS["rename_device"]({"config_entry_id": "test", "did": 100, "name": name})


async def test_rename_requires_readback_and_never_repeats_write(hass, co):
    await call(hass, "rename_device", did=400, name="Before")
    co.client.request.assert_not_called()
    with pytest.raises(HomeAssistantError):
        await call(hass, "rename_device", did=400, name="After")
    co.client.request.assert_called_once()


@pytest.mark.parametrize(
    ("target", "pid"),
    [
        (PANEL, 0x0C09),
        ({"did": 100, "line_no": 3}, 0x0C09),
        ({"did": 300}, 0x0C17),
        ({"did": 500}, 0x0C15),
    ],
)
async def test_panel_indicator_read_and_verified_partial_update(hass, co, target, pid):
    prefix = struct.pack("<II32sHH", target["did"], 31, b"*" * 32, 1, pid)
    old = {pid: b"\x01\0\0\0"}
    co.client.read_params.side_effect = [old, old, old, {pid: b"\x01\x01\0\0"}]
    assert await call(hass, "device_indicators", **target) == {
        "wifi_led": True,
        "night_backlight": False,
    }
    co.client.send_write_params.assert_not_called()
    co.client.read_params.assert_called_once_with(prefix, relation_did=target["did"])
    assert await call(hass, "device_indicators", **target, night_backlight=True) == {
        "wifi_led": True,
        "night_backlight": True,
    }
    co.client.send_write_params.assert_called_once_with(prefix + b"\4\0\1\1\0\0", target["did"])


def test_read_params_routes_to_selected_device():
    client = Mock()
    client._read_push.return_value = bytes.fromhex("0100 090c 0400 00010000")
    assert SwitcherClient.read_params(client, b"test", relation_did=100) == {0x0C09: b"\0\1\0\0"}
    client._read_push.assert_called_once_with(
        0x0E02, b"test", 10, relation_id=struct.pack("<I2x", 100)
    )


@pytest.mark.parametrize("bad", [b"", b"\0", b"\0\0\0\0\0", b"\0\2\0\0", b"\0\0\1\0"])
async def test_unknown_indicator_values_block_writes(hass, co, bad):
    co.client.read_params.return_value = {0x0C09: bad}
    with pytest.raises(HomeAssistantError):
        await call(hass, "device_indicators", **PANEL, wifi_led=True)
    co.client.send_write_params.assert_not_called()


async def test_unsupported_device_and_guest(hass, co):
    co.data["100_L2"]["owner"] = False
    for svc, fields in [
        ("device_indicators", {"did": 400}),
        ("device_indicators", PANEL),
        ("heater_default_timer", {"did": 400}),
        ("rename_device", {**PANEL, "name": "New"}),
        ("rename_device", {"did": 100, "name": "Line missing"}),
    ]:
        with pytest.raises(HomeAssistantError):
            await call(hass, svc, **fields)
    assert not co.client.method_calls


async def test_lost_access_before_write(hass, co):
    def lose_access(*args, **kwargs):
        co.data["100_L2"]["owner"] = False
        return {0x0C09: bytes(4)}

    co.client.read_params.side_effect = lose_access
    with pytest.raises(ServiceValidationError):
        await call(hass, "device_indicators", **PANEL, wifi_led=True)
    co.client.send_write_params.assert_not_called()


@pytest.mark.parametrize("minutes", [10, 20, 30, 60])
async def test_heater_default_is_a_parameter_only(hass, co, minutes):
    raw = struct.pack("<I", minutes * 60)
    old = {0x0C18: struct.pack("<I", 600)}
    co.client.read_params.side_effect = [old, old, {0x0C18: raw}]
    assert await call(hass, "heater_default_timer", did=300) == {"minutes": 10}
    co.client.send_write_params.assert_not_called()
    with pytest.raises(ServiceValidationError):
        await call(hass, "heater_default_timer", did=300, minutes=minutes)
    result = await call(hass, "heater_default_timer", did=300, minutes=str(minutes), confirm=True)
    assert result == {"minutes": minutes}
    if minutes == 10:
        co.client.send_write_params.assert_not_called()
    else:
        co.client.send_write_params.assert_called_once_with(
            struct.pack("<II32sHHH", 300, 31, b"*" * 32, 1, 0x0C18, 4) + raw, 300
        )
    co.client.send_control.assert_not_called()


@pytest.fixture
def links(co):
    co.payloads = {0x1551: b"\0\0", 0x1552: SOURCE, 0x1553: TARGET}
    co.writes = []
    co.update = True

    def request(cmd, body, **kwargs):
        assert kwargs == {"encrypted": False, "relation_id": struct.pack("<I2x", 77)}
        assert body[:4] == struct.pack("<I", 31)
        if cmd in (0x1554, 0x1555):
            co.writes.append((cmd, body[4:]))
            if co.update:
                co.payloads[0x1551] = ONE_LINK if cmd == 0x1554 else b"\0\0"
        else:
            assert body[4:] == (struct.pack("<IB", 100, 2) if cmd == 0x1553 else b"")
        return {"cmd": cmd, "errcode": 0, "body": co.payloads.get(cmd, b"")}

    co.client.request.side_effect = request
    return co


async def test_link_lifecycle(hass, links):
    available = await call(hass, "linked_lights", action="available")
    assert available["devices"] == [
        {**PANEL, "name": "סלון", "device_type": "0F01", "group_id": 8, "group_name": "Home"}
    ]
    targets = await call(hass, "linked_lights", action="targets", **PANEL)
    assert targets["devices"][0]["name"] == "Hall"
    assert not links.writes
    for action, kwargs in [("link", PAIR), ("unlink", {"link_id": "47"})]:
        result = await call(hass, "linked_lights", action=action, confirm=True, **kwargs)
        assert result == {"verified": True, "link_id": 47}
        rows = (await call(hass, "linked_lights", action="list"))["links"]
        if action == "link":
            assert rows == [{**PAIR, "link_id": 47, "name": "סלון", "linked_name": "Hall"}]
        else:
            assert not rows
    assert links.writes == [
        (0x1554, struct.pack("<IBIB", 100, 2, 200, 1)),
        (0x1555, struct.pack("<I", 47)),
    ]


@pytest.mark.parametrize(
    "condition",
    ["guest", "curtain", "same", "missing", "other_model", "existing", "bad_count", "bad_size"],
)
async def test_disallowed_links_never_write(hass, links, condition):
    args = dict(PAIR)
    if condition == "guest":
        links.data["200_L1"]["owner"] = False
    elif condition == "curtain":
        links.payloads[0x1553] = struct.pack("<HIBBB32sH32s", 1, 100, 3, 15, 1, b"Shutter", 0, b"")
        args.update(linked_did=100, linked_line_no=3)
    elif condition == "same":
        links.payloads[0x1553] = SOURCE
        args.update(linked_did=100, linked_line_no=2)
    elif condition == "missing":
        links.payloads[0x1553] = b"\0\0"
    elif condition == "other_model":
        links.data["200_L1"]["device_type"] = "0F05"
    elif condition == "existing":
        links.payloads[0x1551] = ONE_LINK
    elif condition == "bad_count":
        links.payloads[0x1552] = b"\2" + SOURCE[1:]
    else:
        links.payloads[0x1551] = ONE_LINK[:-1]
    with pytest.raises(HomeAssistantError):
        await call(hass, "linked_lights", action="link", confirm=True, **args)
    assert not links.writes


async def test_unconfirmed_links_and_expired_ids(hass, links):
    for action, args in [
        ("link", PAIR),
        ("unlink", {"link_id": 47}),
        ("unlink", {"link_id": 47, "confirm": True}),
        ("targets", PAIR),
    ]:
        with pytest.raises(ServiceValidationError):
            await call(hass, "linked_lights", action=action, **args)
    assert not links.writes
    links.update = False
    with pytest.raises(HomeAssistantError):
        await call(hass, "linked_lights", action="link", confirm=True, **PAIR)
    assert len(links.writes) == 1


@pytest.mark.parametrize(
    ("service", "args"),
    [
        ("linked_lights", {"action": "list"}),
        ("monthly_report_email", {}),
        ("light_auto_off", PANEL),
        ("breeze_display_unit", {"did": 600}),
        ("rename_device", {"did": 400, "name": "Changed"}),
        ("device_indicators", PANEL),
        ("heater_default_timer", {"did": 300}),
    ],
)
async def test_admin_required(hass, co, service, args):
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await call(hass, service, context=Context(user_id=user.id), **args)
    assert not co.client.method_calls


async def test_auth_failure(hass, co):
    co.client.request.side_effect = SwitcherAuthError()
    with pytest.raises(HomeAssistantError):
        await call(hass, "linked_lights", action="list")
    co.config_entry.async_start_reauth.assert_called_once_with(hass)


async def test_monthly_report_email_verifies_and_only_updates_event_403(hass, co):
    sent = []
    value = False

    def request(cmd, body, **kwargs):
        nonlocal value
        assert kwargs == {"encrypted": False, "relation_id": bytes(6)}
        if cmd == 0x1407:
            assert body == struct.pack("<I", 31)
            result = struct.pack("<BHBHB", 2, 401, 1, 403, value)
        else:
            assert cmd == 0x1408
            sent.append(body)
            value = bool(body[-1])
            result = b""
        return {"cmd": cmd, "errcode": 0, "body": result}

    co.client.request.side_effect = request
    assert await call(hass, "monthly_report_email") == {"enabled": False}
    with pytest.raises(ServiceValidationError):
        await call(hass, "monthly_report_email", enabled=True)
    assert not sent
    for enabled in (True, True, False):
        assert await call(hass, "monthly_report_email", enabled=enabled, confirm=True) == {
            "enabled": enabled
        }
    assert sent == [struct.pack("<IBHB", 31, 1, 403, value) for value in (1, 0)]
    co.async_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "body", [b"", b"\0", b"\1\x91\1\1", b"\2\x93\1\1", b"\1\x93\1\2", b"\2\x93\1\0\x93\1\1"]
)
async def test_missing_or_invalid_email_setting_never_writes(hass, co, body):
    co.client.request.return_value = {"cmd": 0x1407, "errcode": 0, "body": body}
    with pytest.raises(HomeAssistantError):
        await call(hass, "monthly_report_email", enabled=True, confirm=True)
    co.client.request.assert_called_once_with(
        0x1407, struct.pack("<I", 31), encrypted=False, relation_id=bytes(6)
    )


@pytest.mark.parametrize("minutes", [0, 61, 1439])
@pytest.mark.parametrize("model", sorted(PANEL_LINES))
async def test_panel_auto_off_targets_the_selected_light_only(hass, co, minutes, model):
    line = max(i for i, v in enumerate(PANEL_LINES[model], 1) if v == 3)
    key = f"600_L{line}"
    st = co.data[key] = device(600, model, line)
    st["autoclosing"] = 5400
    co.async_control = AsyncMock()
    target = {"did": 600, "line_no": line}
    assert await call(hass, "light_auto_off", **target) == {"minutes": 90}
    assert await call(hass, "light_auto_off", **target, minutes=90) == {"minutes": 90}
    co.async_control.assert_not_awaited()

    async def command(did, body, done, *, relation_did, local):
        assert did == key and relation_did == 600
        assert local == ("light_auto_off", {"seconds": minutes * 60})
        assert body == struct.pack("<II32sBHBI", 600, 31, b"*" * 32, 11, 5, line, minutes * 60)
        assert not done(st)
        st["autoclosing"] = minutes * 60
        assert done(st)

    co.async_control.side_effect = command
    assert await call(
        hass, "light_auto_off", **target, minutes=minutes, confirm_disable=not minutes
    ) == {"minutes": minutes}
    co.async_control.assert_awaited_once()
    co.client.send_write_params.assert_not_called()


@pytest.mark.parametrize("value", [1, 60, -1, 1440, 61.9, False])
def test_unsupported_light_timer(value):
    with pytest.raises(vol.Invalid):
        settings.SCHEMAS["light_auto_off"]({"config_entry_id": "test", **PANEL, "minutes": value})


async def test_no_auto_off_writes_to_shutter_or_without_confirmation(hass, co):
    co.data["100_L2"]["autoclosing"] = 5400
    co.async_control = AsyncMock()
    for target in ({"did": 100, "line_no": 3, "minutes": 100}, {**PANEL, "minutes": 0}):
        with pytest.raises(ServiceValidationError):
            await call(hass, "light_auto_off", **target)
    co.data["100_L2"]["autoclosing"] = None
    with pytest.raises(HomeAssistantError):
        await call(hass, "light_auto_off", **PANEL, minutes=90)
    co.async_control.assert_not_awaited()


@pytest.mark.parametrize("unit,code,size", [("celsius", 0, 30), ("fahrenheit", 1, 32)])
async def test_breeze_workstatus_confirms_device_display_change(hass, co, unit, code, size):
    st = co.data["600"] = device(600, "0E01")
    status = bytearray(size)
    status[7] = 1 - code
    st["workstatus_hex"] = status.hex()
    co.async_write_breeze_params = AsyncMock()
    other = "celsius" if code else "fahrenheit"
    assert await call(hass, "breeze_display_unit", did=600) == {"unit": other}
    assert await call(hass, "breeze_display_unit", did=600, unit=other) == {"unit": other}
    co.async_write_breeze_params.assert_not_awaited()

    async def change(did, body):
        assert did == "600"
        assert body == struct.pack("<II32sHHHB", 600, 31, b"*" * 32, 1, 0x0B04, 1, code)
        status[7] = code
        st["workstatus_hex"] = status.hex()

    co.async_write_breeze_params.side_effect = change
    assert await call(hass, "breeze_display_unit", did=600, unit=unit) == {"unit": unit}
    co.async_write_breeze_params.assert_awaited_once()
    co.client.send_control.assert_not_called()


async def test_breeze_unknown_workstatus_unsupported_target_and_no_readback(hass, co):
    st = co.data["600"] = device(600, "0E01")
    co.async_write_breeze_params = AsyncMock()
    for did, status in [(500, bytes(32)), (600, bytes(17)), (600, b"\2" * 32)]:
        st["workstatus_hex"] = status.hex()
        with pytest.raises(HomeAssistantError):
            await call(hass, "breeze_display_unit", did=did, unit="fahrenheit")
    co.async_write_breeze_params.assert_not_awaited()
    st["workstatus_hex"] = bytes(32).hex()
    with pytest.raises(HomeAssistantError):
        await call(hass, "breeze_display_unit", did=600, unit="fahrenheit")
    co.async_write_breeze_params.assert_awaited_once()


@pytest.mark.parametrize("minutes,seconds", [(61, 3660), (1439, 86340), (0, 108000)])
async def test_plug_auto_off_only_targets_owned_socket(hass, co, minutes, seconds):
    co.data["701"] = row = {**device(701, "01A8"), "autoclosing": 7200}
    co.data["703"] = {**device(703, "0317"), "autoclosing": 7200}

    async def send(key, state, body, field, desired):
        assert key == "701" and state["owner"] and desired == seconds
        assert body[40:] == struct.pack("<BHI", 4, 4, seconds)
        state[field] = desired

    co.async_single_setting = AsyncMock(side_effect=send)
    for did in [703, 400, 300]:
        with pytest.raises(ServiceValidationError):
            await call(hass, "plug_auto_off", did=did, minutes=minutes, confirm=True,
                       confirm_disable=True)
    with pytest.raises(ServiceValidationError):
        await call(hass, "plug_auto_off", did=701, minutes=minutes)
    if not minutes:
        with pytest.raises(ServiceValidationError):
            await call(hass, "plug_auto_off", did=701, minutes=0, confirm=True)
    co.async_single_setting.assert_not_called()
    result = await call(hass, "plug_auto_off", did=701, minutes=minutes, confirm=True,
                        confirm_disable=True)
    assert result == {"seconds": seconds, "app_unlimited": not minutes}
    assert row["autoclosing"] == seconds


async def test_mounting_v4_and_missing_onwall_parameter(hass, co):
    co.data["704"] = {**device(704, "0317"), "mounting_direction": 1}

    async def change(key, st, body, field, desired):
        assert key == "704" and body[40:] == bytes([5, 1, 0, 4])
        st[field] = desired

    co.async_single_setting = AsyncMock(side_effect=change)
    with pytest.raises(ServiceValidationError):
        await call(hass, "mounting_direction", did=400, direction=4, confirm=True)
    assert await call(hass, "mounting_direction", did=704) == {"direction": 1}
    co.async_single_setting.assert_not_called()
    assert await call(hass, "mounting_direction", did=704, direction=4, confirm=True) == {
        "direction": 4
    }


@pytest.mark.parametrize("value", range(1, 5))
async def test_onwall_direction_uses_own_parameter_with_asymmetric_width(hass, co, value):
    request = struct.pack("<II32sHH", 400, 31, b"*" * 32, 1, 0x0C19)
    initial = 1 if value != 1 else 4
    co.client.read_params.return_value = {0x0C19: bytes([initial])}
    assert await call(hass, "mounting_direction", did=400) == {"direction": initial}
    co.client.read_params.assert_called_once_with(request, relation_did=400)
    with pytest.raises(ServiceValidationError):
        await call(hass, "mounting_direction", did=400, direction=value)
    args = {"did": 400, "confirm": True}
    await call(hass, "mounting_direction", direction=initial, **args)
    co.client.send_write_params.assert_not_called()
    co.client.read_params.side_effect = [
        {0x0C19: bytes([v])} for v in (initial, initial, value)
    ]
    assert await call(hass, "mounting_direction", direction=value, **args) == {"direction": value}
    co.client.send_write_params.assert_called_once_with(request + struct.pack("<HI", 4, value), 400)
    co.async_single_setting.assert_not_called()


@pytest.mark.parametrize("value", [None, b"", b"\0", b"\5", b"\1\0\0\0", "1"])
async def test_onwall_unknown_direction_blocks_changes(hass, co, value):
    co.client.read_params.return_value = {0x0C19: value}
    with pytest.raises(ServiceValidationError):
        await call(hass, "mounting_direction", did=400, direction=4, confirm=True)
    co.client.send_write_params.assert_not_called()


@pytest.mark.parametrize("change", [
    {"owner": False}, {"control_mode": "local"}, {"cloud_online": False}, {"dmac": "changed"},
])
async def test_onwall_change_during_read_blocks_write(hass, co, change):
    def changed(*args, **kwargs):
        co.data["400"].update(change)
        return {0x0C19: b"\1"}

    co.client.read_params.side_effect = changed
    with pytest.raises(HomeAssistantError):
        await call(hass, "mounting_direction", did=400, direction=4, confirm=True)
    co.client.send_write_params.assert_not_called()


async def test_onwall_unverified_change_never_replayed(hass, co):
    co.client.read_params.return_value = {0x0C19: b"\1"}
    with pytest.raises(HomeAssistantError):
        await call(hass, "mounting_direction", did=400, direction=4, confirm=True)
    co.client.send_write_params.assert_called_once()


@pytest.mark.parametrize("did,line", [(100, 3), (500, 0)])
async def test_shutter_setup_requires_explicit_clearance(hass, co, did, line):
    key = "100_L3" if line else "500"
    row = co.data[key]
    row.update(position=10, locked=False, moving_up=False, moving_down=False, calibrated=True,
               shutter_mode="automatic")
    co.async_begin_calibration = AsyncMock()
    co.async_control = AsyncMock()
    args = {"did": did, "line_no": line, "action": "calibrate", "confirm": True}
    with pytest.raises(ServiceValidationError):
        await call(hass, "shutter_setup", **args)
    row["locked"] = True
    with pytest.raises(ServiceValidationError):
        await call(hass, "shutter_setup", **args, present_and_clear=True)
    co.async_begin_calibration.assert_not_called()
    row["locked"] = False
    result = await call(hass, "shutter_setup", **args, present_and_clear=True)
    assert result["completion_verified"] is False
    assert co.async_begin_calibration.await_args.args[2][40:] == (
        bytes([8, 1, 0, 3]) if line else bytes([8, 0, 0])
    )
    args["action"] = "manual"

    async def change(device_key, body, *a, **kw):
        assert device_key == key
        assert body[40:] == (bytes([9, 2, 0, 3, 1]) if line else bytes([9, 1, 0, 1]))
        row["shutter_mode"] = "manual"

    co.async_control.side_effect = change
    assert (await call(hass, "shutter_setup", **args, present_and_clear=True))["shutter_mode"] == "manual"


@pytest.mark.parametrize(
    "position,lock,up,down,cloud_online",
    [
        (101, 0, 0, 0, True),
        (30, 255, 0, 0, True),
        (30, 0, 2, 0, True),
        (30, 0, 0, 2, True),
        (30, 0, 1, 1, True),
        (30, 0, 0, 0, False),
    ],
)
async def test_calibration_requires_known_rest_state_and_online_cloud(
    hass, co, position, lock, up, down, cloud_online
):
    status = parse_curtain(bytes([80, position, lock, up, down, 1, 0, 0, 0]))
    co.data["500"].update(status.as_dict(), cloud_online=cloud_online, control_mode="prefer_local")
    co.async_begin_calibration = AsyncMock()
    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "shutter_setup", did=500, action="calibrate", confirm=True,
                   present_and_clear=True)
    assert error.value.translation_key == "settings_target"
    co.async_begin_calibration.assert_not_awaited()
    co.client.send_control.assert_not_called()
