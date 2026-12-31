"""Offline discovery tests. The UDP bridge is always replaced before use."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("aioswitcher")

from aioswitcher.device import DeviceState, DeviceType, SwitcherBase

from custom_components.switcher_cloud import lan_discovery

STATE = {"dmac": "AABbCC112233", "device_type": "030f", "did_int": 12345}
DEVICE = SwitcherBase(
    DeviceType.MINI,
    DeviceState.OFF,
    "0012AB",
    "cD",
    "192.168.10.20",
    "AA:BB:CC:11:22:33",
    "Private name",
    False,
)
ENDPOINT = {"host": DEVICE.ip_address, "device_id": "0012ab", "device_key": "cd"}


@pytest.fixture
def instance():
    return SimpleNamespace(is_stopping=False)


@pytest.fixture(autouse=True)
def bridge(monkeypatch):
    monkeypatch.setattr(lan_discovery, "_LISTEN_SECONDS", 0)
    with patch.object(lan_discovery, "SwitcherBridge", autospec=True) as factory:
        yield factory


def broadcasts(bridge, *devices):
    """Schedule callbacks on the loop as the bridge would while listening."""

    async def start():
        receive = bridge.call_args.args[0]
        for device in devices:
            asyncio.get_running_loop().call_soon(receive, device)

    bridge.return_value.start.side_effect = start


@pytest.mark.parametrize(
    "updates",
    [
        {"dmac": None},
        {"dmac": 123456789012},
        {"dmac": "aa:bb:cc:11:22"},
        {"dmac": "aa:bb-cc:11-22:33"},
        {"dmac": "aa:bb:cc:11:22:3g"},
        {"dmac": "000000000000"},
        {"dmac": "ffffffffffff"},
        {"dmac": "01005e000001"},
        {"device_type": None},
        {"device_type": "030"},
        {"device_type": "ffff"},
    ],
)
async def test_unusable_identity_never_listens(instance, bridge, updates):
    assert await lan_discovery.discover(instance, STATE | updates) is None
    bridge.assert_not_called()


@pytest.mark.parametrize(
    "mac", ["AABBCC112233", "aa:bb:cc:11:22:33", "AA-Bb-cc-11-22-33", "aabb.cc11.2233"]
)
async def test_exact_match_ignores_other_devices_and_repeats(instance, bridge, mac, caplog):
    broadcasts(
        bridge,
        replace(DEVICE, device_type=DeviceType.TOUCH),
        replace(DEVICE, mac_address="AA:BB:CC:11:22:34"),
        DEVICE,
        replace(DEVICE, device_id="0012ab", device_key="CD"),
    )
    result = await lan_discovery.discover(instance, STATE | {"dmac": mac, "token": "secret"})
    assert result == ENDPOINT
    bridge.return_value.start.assert_awaited_once()
    bridge.return_value.stop.assert_awaited_once()
    assert "secret" not in caplog.text and DEVICE.name not in caplog.text


async def test_token_model_returns_only_observed_lan_fields(instance, bridge):
    model = DeviceType.RUNNER_S11
    broadcasts(bridge, replace(DEVICE, device_type=model, token_needed=True, device_key="00"))
    result = await lan_discovery.discover(instance, STATE | {"device_type": "0F01"})
    assert result == ENDPOINT | {"device_key": "00"}


@pytest.mark.parametrize(
    "changes",
    [
        {"mac_address": "AA:BB:CC:11:22:34"},
        {"device_type": DeviceType.TOUCH},
        {"ip_address": "8.8.8.8"},
        {"ip_address": "127.0.0.1"},
        {"ip_address": "169.254.1.1"},
        {"ip_address": "100.64.10.5"},
        {"ip_address": "192.168.1.255"},
        {"ip_address": "10.0.0.0"},
        {"ip_address": "switcher.local"},
        {"device_id": "0012AB00"},
        {"device_id": "0012AG"},
        {"device_id": None},
        {"device_key": "1"},
        {"device_key": "0G"},
        {"device_key": None},
    ],
)
async def test_discard_unusable_broadcasts(instance, bridge, changes):
    broadcasts(bridge, replace(DEVICE, **changes))
    assert await lan_discovery.discover(instance, STATE) is None
    bridge.return_value.stop.assert_awaited_once()


@pytest.mark.parametrize(
    "changes", [{"device_id": "0012AC"}, {"device_key": "02"}, {"ip_address": "172.16.1.4"}]
)
async def test_conflicting_broadcasts_remain_ambiguous(instance, bridge, changes):
    broadcasts(bridge, DEVICE, replace(DEVICE, **changes), DEVICE)
    assert await lan_discovery.discover(instance, STATE) is None
    bridge.return_value.stop.assert_awaited_once()


@pytest.mark.parametrize("error", [OSError("port busy"), TimeoutError()])
async def test_stop_after_partial_start(instance, bridge, error):
    bridge.return_value.start.side_effect = error
    assert await lan_discovery.discover(instance, STATE) is None
    bridge.return_value.stop.assert_awaited_once()


async def test_cancel_stops_listener_and_propagates(instance, bridge, monkeypatch):
    monkeypatch.setattr(lan_discovery, "_LISTEN_SECONDS", 6)
    started = asyncio.Event()
    bridge.return_value.start.side_effect = started.set
    task = asyncio.create_task(lan_discovery.discover(instance, STATE))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    bridge.return_value.stop.assert_awaited_once()


async def test_no_listener_during_shutdown(instance, bridge):
    instance.is_stopping = True
    assert await lan_discovery.discover(instance, STATE) is None
    bridge.assert_not_called()


def light_broadcast():
    """Synthetic SL04 advertised by the same hardware as the account row."""
    raw = bytearray(207)
    raw[:4] = b"\xfe\xf0\xcf\x00"
    raw[18:21] = bytes.fromhex(ENDPOINT["device_id"])
    raw[40] = int(ENDPOINT["device_key"], 16)
    raw[74:76] = bytes.fromhex("0f09")
    raw[81:87] = bytes.fromhex(STATE["dmac"])
    return bytes(raw)


@pytest.mark.parametrize(
    "issue", ["valid", "ambiguous", "mac", "model", "foreign", "truncated", "busy", "public"]
)
async def test_sl04_compatibility_uses_only_synthetic_broadcasts(
    instance, bridge, monkeypatch, issue
):
    """Exercise the 6.8 path even when testing under 6.9."""
    monkeypatch.setitem(lan_discovery.MODELS, "0F09", lan_discovery.SL04)
    sockets = [MagicMock(), MagicMock()]
    transports = []
    if issue == "busy":
        sockets[1].bind.side_effect = OSError
    monkeypatch.setattr(lan_discovery, "socket", MagicMock(side_effect=sockets))
    data = bytearray(light_broadcast())
    if issue == "mac":
        data[86] ^= 1
    elif issue == "model":
        data[75] = 4
    elif issue == "foreign":
        data[0] = 0
    elif issue == "truncated":
        del data[-1]

    async def endpoint(factory, *, sock):
        assert sock in sockets
        protocol = factory()
        host = "192.0.2.2" if issue == "public" else ENDPOINT["host"]
        protocol.datagram_received(bytes(data), (host, 10003))
        if issue == "ambiguous":
            protocol.datagram_received(bytes(data), ("192.168.10.21", 10003))
        transport = MagicMock()
        transports.append(transport)
        return transport, protocol

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", endpoint)
    result = await lan_discovery.discover(instance, {**STATE, "device_type": "0F09"})
    assert result == (ENDPOINT if issue == "valid" else None)
    assert len(transports) == (1 if issue == "busy" else 2)
    for transport in transports:
        transport.close.assert_called_once_with()
        transport.sendto.assert_not_called()
    for sock in sockets:
        sock.sendto.assert_not_called()
    if issue == "busy":
        sockets[1].close.assert_called_once_with()
    bridge.assert_not_called()
