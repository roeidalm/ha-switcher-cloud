"""Use aioswitcher's real parsers on synthetic frames. No sockets or HA instance."""

import struct
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("aioswitcher")
pytest.importorskip("homeassistant")

from aioswitcher.api import Command, SwitcherApi
from aioswitcher.api.messages import (
    SwitcherBaseResponse,
    SwitcherHeaterStateResponse,
    SwitcherLightStateResponse,
    SwitcherShutterStateResponse,
    SwitcherStateResponse,
    SwitcherThermostatStateResponse,
)
from aioswitcher.device import (
    DeviceState,
    DeviceType,
    ShutterChildLock,
    ThermostatFanLevel,
    ThermostatMode,
    ThermostatSwing,
)

from custom_components.switcher_cloud import lan_api
from custom_components.switcher_cloud.breeze import get_remote
from custom_components.switcher_cloud.devices import (
    PANEL_LINES,
    PRODUCTS,
    classify,
    is_timed,
    is_water_heater,
)
from custom_components.switcher_cloud.lan_config import SL04

MODELS = {t.hex_rep.upper(): t for t in DeviceType}
ACK = SwitcherBaseResponse(b"ack")
PLUGS = ("030B", "030F", "0317", "01A1", "01A7", "01A8")


def row(code, line=0):
    return {
        "device_type": code, "family": classify(code)[0].value,
        "line_no": line, "line_type": PANEL_LINES[code][line - 1] if line else 0,
        "timed": is_timed(code), "boiler": is_water_heater(code),
        "online": False, "device_pwd": "synthetic", "on": False,
    }


def frame(length):
    data = bytearray(length)
    data[:4] = b"\xfe\xf0" + length.to_bytes(2, "little")
    return data


@pytest.fixture
def api():
    return Mock(spec=SwitcherApi)


@pytest.mark.parametrize("code", PRODUCTS)
def test_models_must_exist_in_both_libraries(code):
    # 6.8 has a separate 0F09 adapter. 0321 is cloud-only in both versions.
    for line in range(1, len(PANEL_LINES[code]) + 1) if code in PANEL_LINES else (0,):
        st = row(code, line)
        model = MODELS.get(code, SL04 if code == "0F09" else None)
        if code != "0321":
            assert model is not None
        assert lan_api.model_for(st) is model
        assert lan_api.model_for(dict(st, device_type=code.lower())) is model
        assert lan_api.model_for(dict(st, family="unknown")) is None


@pytest.mark.parametrize("changes", [
    {"line_no": 0}, {"line_no": True}, {"line_no": "1"}, {"line_no": -1},
    {"line_no": 4}, {"line_type": 12}, {"line_type": 3.0}, {"family": "curtain"},
    {"device_type": "0F01\n"}, {"device_type": None}, {"device_type": "FF00"},
    {"device_type": "030B", "family": "plug"},
])
async def test_ambiguous_model_or_line_makes_no_requests(api, changes):
    st = row("0F01", 1) | changes
    assert lan_api.model_for(st) is None
    with pytest.raises(ValueError):
        await lan_api.read(api, st)
    with pytest.raises(ValueError):
        await lan_api.write(api, st, "power", {"on": False, "seconds": 0})
    assert not api.mock_calls


def plug_frame():
    data = frame(107)
    data[75] = 1
    data[77:81] = (2111).to_bytes(4, "little")
    data[89:93] = (599).to_bytes(4, "little")
    data[93:97] = (1).to_bytes(4, "little")
    data[97:101] = (3600).to_bytes(4, "little")
    return data


@pytest.mark.parametrize("code", PLUGS)
async def test_plug_state_and_control(api, code):
    st = row(code)
    api.get_state.return_value = SwitcherStateResponse(bytes(plug_frame()))
    expected = {
        "on": True, "power_raw": 2111, "remaining": 599, "lasttime": 599, "secs_on": 1,
        "autoclosing": 3600, "isdelay": None,
    }
    if st["boiler"]:
        expected["auto_shutdown_s"] = 3600
    assert await lan_api.read(api, st) == expected
    api.get_state.assert_awaited_once_with()
    api.control_device.return_value = ACK
    seconds = 600 if st["timed"] else 0
    await lan_api.write(api, st, "power", {"on": True, "seconds": seconds})
    api.control_device.assert_awaited_once_with(Command.ON, minutes=seconds // 60)
    if st["boiler"]:
        api.set_auto_shutdown.return_value = ACK
        await lan_api.write(api, st, "shutdown", {"seconds": 86340})
        api.set_auto_shutdown.assert_awaited_once_with(timedelta(minutes=1439))


async def test_heater_uses_dedicated_state_parser(api):
    st = row("031F")
    data = frame(112)
    data[76] = 1
    data[84:88] = (1700).to_bytes(4, "little")
    data[96:100] = (4200).to_bytes(4, "little")
    data[100:104] = (19).to_bytes(4, "little")
    data[104:108] = (41).to_bytes(4, "little")
    api.get_heater_state.return_value = SwitcherHeaterStateResponse(bytes(data))
    assert await lan_api.read(api, st) == {
        "on": True, "power_raw": 1700, "remaining": 41, "lasttime": 41, "secs_on": 19,
        "autoclosing": 4200, "auto_shutdown_s": 4200, "isdelay": None,
    }
    api.control_device.return_value = ACK
    await lan_api.write(api, st, "power", {"on": False, "seconds": 0})
    api.control_device.assert_awaited_once_with(Command.OFF, minutes=0)


@pytest.mark.parametrize(("code", "line", "index"), [
    ("0C01", 0, 0), ("0C02", 0, 0), ("0F01", 3, 0), ("0F02", 2, 0), ("0F02", 3, 1),
])
async def test_shutter_uses_relative_index_even_when_other_lines_are_absent(api, code, line, index):
    st = row(code, line)
    data = frame(144)
    offset = 76 + 16 * max(0, line - 1)
    data[offset:offset + 4] = bytes([61, 1, 0, 1])
    api.get_shutter_state.return_value = SwitcherShutterStateResponse(bytes(data), MODELS[code], index)
    assert await lan_api.read(api, st) == {
        "on": True, "position": 61, "moving_up": False, "moving_down": True, "locked": True,
        "shutter_mode": "automatic", "calibrated": False,
    }
    api.get_shutter_state.assert_awaited_once_with(index=index)
    api.set_position.return_value = api.stop_shutter.return_value = ACK
    api.set_shutter_child_lock.return_value = ACK
    await lan_api.write(api, st, "position", {"position": 100})
    api.set_position.assert_awaited_once_with(100, index=index)
    await lan_api.write(api, st, "stop", {})
    api.stop_shutter.assert_awaited_once_with(index=index)
    await lan_api.write(api, st, "lock", {"locked": False})
    api.set_shutter_child_lock.assert_awaited_once_with(ShutterChildLock.OFF, index=index)


@pytest.mark.parametrize(("code", "line"), [
    (code, n) for code, kinds in PANEL_LINES.items() if code in MODELS
    for n, kind in enumerate(kinds, 1) if kind == 3
])
async def test_panel_light_for_each_supported_line(api, code, line):
    st = row(code, line)
    data = frame(144)
    data[76 + (line - 1) * 16] = 1
    api.get_light_state.return_value = SwitcherLightStateResponse(bytes(data), MODELS[code], line - 1)
    assert await lan_api.read(api, st) == {
        "on": True, "remaining": 0, "lasttime": 0, "isdelay": 0,
        "autoclosing": 0, "secs_on": 0, "auto_shutdown_s": 0,
    }
    api.get_light_state.assert_awaited_once_with(index=line - 1)
    api.set_light.return_value = ACK
    await lan_api.write(api, st, "power", {"on": False, "seconds": 0})
    api.set_light.assert_awaited_once_with(DeviceState.OFF, index=line - 1)
    assert not lan_api.can_write(st, "power", {"on": True, "seconds": 60})


def breeze_frame():
    data = frame(111)
    data[75:84] = bytes.fromhex("02 1301 01 04 1a 10 00 00")
    data[84:92] = b"ELEC7022"
    return data


@pytest.mark.parametrize("length", [109, 111])
async def test_breeze_reads_complete_timer_blocks_only(api, length):
    data = frame(length)
    data[75:92] = breeze_frame()[75:92]
    struct.pack_into("<iiiB", data, 92, 3590, 10, 7200, 1)
    st = dict(row("0E01"), remote_id="ELEC7022")
    api.get_breeze_state.return_value = SwitcherThermostatStateResponse(bytes(data))
    measured = await lan_api.read(api, st)
    assert measured["remaining"] == 3590 and measured["isdelay"] == 1
    assert measured["secs_on"] == 10 and measured["autoclosing"] == 7200
    data[104] = 2
    api.get_breeze_state.return_value = SwitcherThermostatStateResponse(bytes(data))
    assert "remaining" not in await lan_api.read(api, st)


@pytest.mark.parametrize("length,counters", [
    (144, (-1, 0, 7200, 1)), (144, (0, -1, 7200, 1)),
    (144, (0, 0, -1, 0)), (144, (0, 0, 7200, 2)),
    (144, (0, 0, 7199, 0)), (145, (0, 0, 7200, 0)),
])
async def test_unknown_light_status_cannot_authorize_or_confirm_a_timer(api, length, counters):
    data = frame(length)
    struct.pack_into("<BiiiB", data, 92, 1, *counters)
    api.get_light_state.return_value = SwitcherLightStateResponse(bytes(data), MODELS["0F05"], 1)
    assert await lan_api.read(api, row("0F05", 2)) == {"on": True}


async def test_breeze_validates_the_paired_remote_and_preserves_intent(api):
    remote = get_remote("ELEC7022")
    st = dict(row("0E01"), remote_id=remote.remote_id)
    api.get_breeze_state.return_value = SwitcherThermostatStateResponse(bytes(breeze_frame()))
    assert await lan_api.read(api, st) == {
        "on": True, "mode": 4, "fan": 1, "temperature": 27.5, "target_temp": 26,
        "swing": False, "remote_id": "ELEC7022",
        "remaining": 0, "lasttime": 0, "isdelay": 0, "autoclosing": 0, "secs_on": 0,
    }
    api.control_breeze_device.return_value = ACK
    args = {"remote": remote, "state": DeviceState.ON, "mode": ThermostatMode.COOL,
            "target_temp": 24, "fan_level": ThermostatFanLevel.LOW, "update_state": False}
    await lan_api.write(api, st, "breeze", args)
    api.control_breeze_device.assert_awaited_once_with(**args)
    assert lan_api.can_write(st, "breeze", {"remote": remote, "swing": ThermostatSwing.ON})
    for bad in ({"target_temp": 24.5}, {"target_temp": 200}, {"update_state": 1},
                {"swing": True}, {"swing": ThermostatSwing.ON}, {"fan_level": "low"},
                {"state": True}, {"mode": 4}, {"remote": object()}, {"unknown": False}):
        assert not lan_api.can_write(st, "breeze", args | bad)
    st["remote_id"] = "MISMATCH"
    with pytest.raises(ValueError):
        await lan_api.read(api, st)
    assert not lan_api.can_write(st, "breeze", args)


@pytest.mark.parametrize(("code", "line", "op", "args"), [
    ("030B", 0, "power", {"on": True, "seconds": 59}),
    ("030B", 0, "power", {"on": True, "seconds": 9060}),
    ("030B", 0, "power", {"on": True, "seconds": -60}),
    ("030B", 0, "power", {"on": True, "seconds": 60.0}),
    ("030B", 0, "power", {"on": False, "seconds": 60}),
    ("030B", 0, "power", {"on": 1, "seconds": 0}),
    ("030B", 0, "power", {"on": True}),
    ("030B", 0, "power", {"on": True, "seconds": 0, "gang": 1}),
    ("030B", 0, "shutdown", {"seconds": 3599}),
    ("030B", 0, "shutdown", {"seconds": 3601}),
    ("030B", 0, "shutdown", {"seconds": 86400}),
    ("030B", 0, "position", {"position": 10}),
    ("031F", 0, "shutdown", {"seconds": 3600}),
    ("01A8", 0, "shutdown", {"seconds": 3600}),
    ("01A8", 0, "power", {"on": True, "seconds": 60}),
    ("0C01", 0, "position", {"position": 101}),
    ("0C02", 0, "position", {"position": True}),
    ("0F01", 3, "lock", {"locked": 1}),
    ("0F01", 1, "stop", {}),
    ("0F01", 3, "stop", {"index": 0}),
    ("0F02", 2, "power", {"on": True, "seconds": 0}),
    ("0E01", 0, "breeze", {}),
    ("0E01", 0, "unknown", {}),
])
async def test_invalid_commands_do_not_reach_transport(api, code, line, op, args):
    st = row(code, line)
    assert not lan_api.can_write(st, op, args)
    with pytest.raises(ValueError):
        await lan_api.write(api, st, op, args)
    assert not api.mock_calls


async def test_empty_ack_fails_without_resend(api):
    api.control_device.return_value = SwitcherBaseResponse(b"")
    with pytest.raises(RuntimeError):
        await lan_api.write(api, row("030B"), "power", {"on": True, "seconds": 0})
    api.control_device.assert_awaited_once()


async def test_partial_or_invalid_frame_is_never_a_state(api):
    original = bytes(plug_frame())
    for raw in (b"", original[:-1], bytes(frame(104)), original + b"extra", b"XX" + original[2:]):
        api.get_state.return_value = SimpleNamespace(successful=True, unparsed_response=raw)
        with pytest.raises(ValueError):
            await lan_api.read(api, row("030B"))
    for duration in ("", "00:60:00", "25:00:-1", "1193046:28:15", None):
        reply = SwitcherStateResponse(original)
        reply.time_left = duration
        api.get_state.return_value = reply
        with pytest.raises(ValueError):
            await lan_api.read(api, row("030B"))


async def test_invalid_enum_bytes_are_not_silent_defaults(api):
    data = frame(144)
    data[76] = 255  # aioswitcher coerces any non-1 light value to OFF
    api.get_light_state.return_value = SwitcherLightStateResponse(bytes(data), MODELS["0F01"], 0)
    with pytest.raises(ValueError):
        await lan_api.read(api, row("0F01", 1))
    data = breeze_frame()
    data[79] = 255  # invalid thermostat modes otherwise become COOL
    api.get_breeze_state.return_value = SwitcherThermostatStateResponse(bytes(data))
    with pytest.raises(ValueError):
        await lan_api.read(api, dict(row("0E01"), remote_id="ELEC7022"))


@pytest.mark.parametrize("problem", ["short", "id", "op", "size", "name", "field"])
async def test_extended_packet_guard_blocks_changes_before_transport(api, monkeypatch, problem):
    from aioswitcher.api import packets

    api._login.return_value = ("00000000", SimpleNamespace(session_id="01020304", successful=True))
    payload = b"\xff\x01\x02\x01" + bytes(8)
    options = {"timer": payload}
    if problem == "short":
        options["timer"] = payload[:-1]
    elif problem == "id":
        options["timer"] = bytes(12)
    elif problem == "op":
        options["update"] = True
    elif problem == "size":
        monkeypatch.setattr(packets, "CREATE_SCHEDULE_PACKET", packets.CREATE_SCHEDULE_PACKET + "00")
    elif problem == "name":
        options = {"name": "מ" * 17}
    else:
        options["timer"] = b"\xff\x02" + payload[2:]
    with pytest.raises(ValueError):
        await lan_api.s201_extra(api, "000123", lambda: None, **options)
    api._send_packet.assert_not_called()


@pytest.mark.parametrize("code", ["0317", "030B", "01A8"])
@pytest.mark.parametrize("direction", [0, 1, 4, 5, 255])
async def test_local_direction_is_only_exposed_on_v4(api, code, direction):
    packet = plug_frame()
    packet[101] = direction
    api.get_state.return_value = SwitcherStateResponse(bytes(packet))
    state = await lan_api.read(api, row(code))
    assert state.get("mounting_direction") == (
        direction if code == "0317" and 1 <= direction <= 4 else None
    )
