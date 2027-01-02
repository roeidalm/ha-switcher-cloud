"""SL04 parity against native aioswitcher over synthetic, in-memory streams."""

from __future__ import annotations

import struct
from asyncio import StreamReader
from base64 import b64encode
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("aioswitcher")
pytest.importorskip("homeassistant")

from aioswitcher import api as native
from aioswitcher.device import DeviceState, DeviceType

from custom_components.switcher_cloud import lan, lan_api, lan_config, lan_sl04
from custom_components.switcher_cloud.devices import PANEL_LINES

NATIVE = next((m for m in DeviceType if m.hex_rep == "0f09"), None)
CFG = {
    "model": "0F09", "mode": "local", "dmac": "0200000000ff",
    "host": "192.168.77.222", "device_id": "aabbcc", "device_key": "00",
    "token": b64encode(bytes(16)).decode(),
}


def row(line):
    return {
        "device_type": "0f09", "dmac": CFG["dmac"], "family": "mix",
        "line_no": line, "line_type": 3, "did_int": 12,
    }


def frame(length=48):
    data = bytearray(length)
    data[:4] = b"\xfe\xf0" + length.to_bytes(2, "little")
    data[8:12] = b"test"
    return data


@pytest.fixture
def streams(monkeypatch):
    """Replace only I/O and external inputs, not model dispatch or packet builders."""
    connections = []

    def prepare(*responses):
        reader = StreamReader()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        remaining = iter(responses)

        def send(_data):
            reply = next(remaining)
            reader.feed_data(reply)
            if len(reply) < 4 or len(reply) < int.from_bytes(reply[2:4], "little"):
                reader.feed_eof()

        writer.write.side_effect = send
        connections.append((reader, writer))
        return writer

    async def connect(*, host, port, family):
        assert host == CFG["host"] and port == 10000
        return connections.pop(0)

    for module in (native, lan_sl04):
        monkeypatch.setattr(module, "open_connection", connect)
        monkeypatch.setattr(module, "convert_token_to_packet", lambda _: "11223344")
        monkeypatch.setattr(module, "current_timestamp_to_hexadecimal", lambda: "01020304")
    return prepare


def client():
    return lan_sl04.SL04Client(CFG["host"], CFG["device_id"], CFG["token"])


@pytest.mark.parametrize("line", range(1, 5))
def test_binding_preserves_native_model_when_available(line, streams):
    st = row(line)
    model = lan_api.model_for(st)
    assert model is (NATIVE or lan_config.SL04)
    assert model.token_needed and model.protocol_type == 2 and model.hex_rep == "0f09"
    assert lan._bound(st, CFG)
    assert isinstance(lan._connection(st, CFG), native.SwitcherApi if NATIVE else lan_sl04.SL04Client)
    for change in ({"token": None}, {"device_key": "12"}, {"dmac": ""}, {"model": "0F06"}):
        assert not lan._bound(st, CFG | change)
    assert not lan_api.can_write(st, "power", {"on": True, "seconds": 60})


@pytest.mark.parametrize("line", range(1, 5))
@pytest.mark.parametrize("target", [None, False, True])
async def test_all_four_circuits_match_native_request_bytes(streams, line, target):
    st = row(line)
    state = frame(144)
    state[76 + (line - 1) * 16] = 1

    async def run(api):
        writer = streams(frame(), frame(), state if target is None else frame())
        async with api as connected:
            if target is None:
                assert (await lan_api.read(connected, st))["on"] is True
            else:
                await lan_api.write(connected, st, "power", {"on": target, "seconds": 0})
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        packets = [call.args[0] for call in writer.write.call_args_list]
        assert len(packets) == 3
        assert all(int.from_bytes(p[2:4], "little") == len(p) for p in packets)
        if target is None:
            assert packets[-1][8:12] == b"test"
        else:
            assert packets[-1][-10:-8] == bytes([line, int(target)])
        return packets

    compatibility = await run(client())
    if NATIVE is not None:
        # Native 6.9 and the 6.8 adapter must match, including both logins.
        assert compatibility == await run(lan._connection(st, CFG))


@pytest.mark.parametrize(("model", "line"), [
    (model, n) for model, types in PANEL_LINES.items()
    for n, kind in enumerate(types, 1) if kind == 3
])
@pytest.mark.parametrize("op,seconds", [("power", 600), ("light_auto_off", 0), ("light_auto_off", 86340)])
async def test_timers_only_change_the_selected_light_line(streams, model, line, op, seconds):
    st = dict(row(line), timed=True, owner=True, device_type=model)
    cfg = dict(CFG, model=model)
    state = frame(144)
    struct.pack_into("<BiiiB", state, 76 + (line - 1) * 16, 1, 595, 5, 3660, 1)
    streams(frame(), frame(), state)
    async with lan._connection(st, cfg) as api:
        assert await lan_api.read(api, st) == {
            "on": True, "remaining": 595, "lasttime": 595,
            "secs_on": 5, "autoclosing": 3660, "auto_shutdown_s": 3660, "isdelay": 1,
        }
    args = {"seconds": seconds}
    if op == "power":
        args["on"] = True
    suffix = bytes([0x37, 10, 6, 0, line, 1] if op == "power" else [0x37, 11, 5, 0, line])
    suffix += struct.pack("<I", seconds)
    writer = streams(frame(), frame(), frame())
    check = Mock()
    async with lan._connection(st, cfg) as api:
        await lan_api.set_light_timer(api, st, op, args, check)
    check.assert_called_once()
    assert writer.write.call_count == 3
    sent = writer.write.call_args.args[0]
    assert sent[:-4].endswith(suffix) and int.from_bytes(sent[2:4], "little") == len(sent)


@pytest.mark.parametrize("index", [True, -1, 4, 1.0, "3"])
async def test_invalid_index_cannot_start_login(streams, index):
    writer = streams()
    async with client() as api:
        with pytest.raises(ValueError):
            await api.get_light_state(index)
        with pytest.raises(ValueError):
            await api.set_light(DeviceState.ON, index)
    writer.write.assert_not_called()


@pytest.mark.parametrize("change", [
    {"line_no": 0}, {"line_no": 5}, {"line_type": 12}, {"device_type": "0F06"},
    {"family": "plug", "device_type": "030B", "line_no": 0, "line_type": 0},
])
async def test_client_cannot_target_another_model_or_line(streams, change):
    writer = streams()
    expected = TypeError if "device_type" in change else ValueError
    async with client() as api:
        with pytest.raises(expected):
            await lan_api.write(api, row(1) | change, "power", {"on": True, "seconds": 0})
        with pytest.raises(expected):
            await lan_api.read(api, row(1) | change)
    writer.write.assert_not_called()


@pytest.mark.parametrize("bad", [b"", b"bad!", bytes(frame(15)), bytes(frame())[:-1], bytes(frame(1025))])
async def test_incomplete_login_never_reaches_control(streams, bad):
    writer = streams(frame(), bad)
    async with client() as api:
        with pytest.raises(ValueError):
            await lan_api.write(api, row(4), "power", {"on": True, "seconds": 0})
    assert writer.write.call_count == 2
    writer.close.assert_called_once()


@pytest.mark.parametrize("fault", ["short", "invalid", "eof"])
async def test_fourth_line_requires_a_real_state_byte(streams, fault):
    state = frame(124 if fault == "short" else 144)
    if fault == "invalid":
        state[124] = 255
    elif fault == "eof":
        state = state[:125]
    writer = streams(frame(), frame(), state)
    async with client() as api:
        with pytest.raises(ValueError):
            await lan_api.read(api, row(4))
    assert writer.write.call_count == 3


async def test_unacknowledged_write_is_never_replayed(streams):
    writer = streams(frame(), frame(), b"")
    async with client() as api:
        with pytest.raises(ValueError):
            await lan_api.write(api, row(4), "power", {"on": False, "seconds": 0})
    assert writer.write.call_count == 3
