"""Passive On Wall telemetry using synthetic frames and simulated listeners only."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
pytest.importorskip("aioswitcher")

from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan_discovery
from custom_components.switcher_cloud import onwall_monitor as monitor
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

MAC = "021122334455"
OTHER = "021122334466"
HOST = "192.168.55.10"
HOST2 = "192.168.55.11"
SOURCE = {"host": HOST, "dmac": MAC, "owner": False, "device_id": "000abc"}
OPTIONS = {"onwall_monitor": {"42": SOURCE}}


def frame(size=170, *, on=1, watts=1315, mac=MAC, device="000abc"):
    data = bytearray(size)
    data[:2] = b"\xfe\xf0"
    data[2:4] = size.to_bytes(2, "little")
    data[18:21] = bytes.fromhex(device)
    data[38:40] = b"\xf0\xfe"
    data[74:76] = b"\x03\x21"
    data[81:87] = bytes.fromhex(mac)
    data[132:134] = (size - 138).to_bytes(2, "little")
    data[135] = on
    data[143:147] = watts.to_bytes(4, "little")
    return bytes(data)


@pytest.fixture(autouse=True)
def passive(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("attempted a socket or account request"))
    monkeypatch.setattr(lan_discovery, "socket", forbidden)
    monkeypatch.setattr(SwitcherClient, "request", forbidden)
    monkeypatch.setattr(SwitcherClient, "connect", forbidden)
    monkeypatch.setattr(SwitcherClient, "start_listener", Mock())
    listener = AsyncMock()
    monkeypatch.setattr(monitor, "listen_type2", listener)
    yield listener
    forbidden.assert_not_called()


def account():
    row = SwitcherClient.device_state(
        {
            "DeviceType": "0321",
            "DID": 42,
            "DMAC": MAC,
            "OnlineStatus": 1,
            "UserType": 2,
        }
    )
    row["device_pwd"] = "private"
    return {"42": row}


@pytest.fixture
def entry():
    return SimpleNamespace(
        options=OPTIONS,
        unique_id="switcher_44",
        runtime_data=SimpleNamespace(
            data=account(),
            last_update_success=True,
            lan=SimpleNamespace(cloud_available=True),
            client=SimpleNamespace(uid=44, auth_error=None),
            _stopped=False,
        ),
    )


@pytest.mark.parametrize(
    "change",
    [
        {"host": "127.0.0.1"},
        {"host": "example.test"},
        {"owner": 0},
        {"owner": True},
        {"device_id": "ffffff"},
        {"device_id": "xyz"},
        {"enabled": 1},
        {"dmac": OTHER},
    ],
)
def test_exact_binding(entry, change):
    assert set(monitor._targets(entry)) == {"42"}
    entry.options = {"onwall_monitor": {"42": {**SOURCE, **change}}}
    assert not monitor._targets(entry)


@pytest.mark.parametrize(
    "change",
    [
        {"online": False},
        {"cloud_online": False},
        {"owner": True},
        {"owner": 0},
        {"dmac": OTHER},
        {"device_type": "030B"},
        {"did_int": 43},
        {"_lan_restored": True},
    ],
)
def test_identity_required(entry, change):
    entry.runtime_data.data["42"].update(change)
    assert not monitor._targets(entry)


@pytest.mark.parametrize(
    "change", ["uid", "auth", "failed", "cloud", "duplicate_mac", "duplicate_id", "stopped"]
)
def test_fresh_and_unique(entry, change):
    co = entry.runtime_data
    if change == "uid":
        co.client.uid = 43
    elif change == "auth":
        co.client.auth_error = True
    elif change == "failed":
        co.last_update_success = False
    elif change == "cloud":
        co.lan.cloud_available = False
    elif change == "stopped":
        co._stopped = True
    elif change == "duplicate_mac":
        co.data["43"] = {**co.data["42"], "did_int": 43}
    else:
        co.data["42_L2"] = {**co.data["42"], "dmac": OTHER}
    assert not monitor._targets(entry)


@pytest.mark.parametrize(
    "conflict",
    [
        (frame(), HOST2),
        (frame(mac=OTHER), HOST),
        (frame(device="000def"), HOST),
        (frame(device="000def"), HOST2),
        (frame(mac=OTHER), HOST2),
    ],
)
async def test_discard_conflict_and_prior_sample(hass, entry, passive, conflict):
    m = monitor._Monitor(hass, entry, Mock())
    m.targets = monitor._targets(entry)
    m.record("42", (hass.loop.time(), True, 1500))

    async def receive(callback):
        callback(frame(), HOST)
        callback(*conflict)
        callback(frame(), HOST)

    passive.side_effect = receive
    await m.window(m.targets)
    assert not m.samples and not m.expiry


async def test_expiry_late_frames_and_changed_role(hass, entry, passive, monkeypatch):
    expired = []

    def later(_hass, delay, callback):
        assert 59 <= delay <= 60
        expired.append(callback)
        return Mock()

    monkeypatch.setattr(monitor, "async_call_later", later)
    m = monitor._Monitor(hass, entry, Mock())
    m.targets = monitor._targets(entry)

    async def receive(callback):
        callback(frame(), HOST)
        callback(frame(171, watts=971), HOST)
        callback(frame(on=9), HOST)
        callback(b"malformed", HOST)
        callback(frame(), "127.0.0.1")

    passive.side_effect = receive
    await m.window(m.targets)
    assert m.samples["42"][1:] == (True, 971)
    await m.window(m.targets)
    expired[0](None)
    assert "42" in m.samples
    expired[1](None)
    assert not m.samples
    passive.await_args.args[0](frame(), HOST)
    assert not m.samples

    async def drift(callback):
        callback(frame(), HOST)
        entry.runtime_data.data["42"]["owner"] = True

    passive.side_effect = drift
    await m.window(m.targets)
    assert not m.samples and not m.targets


async def test_ha_opt_in_live_options_and_cleanup(
    hass,
    enable_custom_integrations,
    monkeypatch,
    passive,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_44",
        data={"account": "synthetic@invalid.test", "password": "unused"},
    )
    entry.add_to_hass(hass)
    polls = []

    def poll(client):
        client.uid = 44
        polls.append(True)
        return account()

    monkeypatch.setattr(SwitcherClient, "poll", poll)
    registry = er.async_get(hass)

    def entity(suffix):
        return registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_42_onwall_lan_{suffix}")

    async def update(options):
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done()

    async def receive(callback):
        callback(frame(), HOST)

    passive.side_effect = receive
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await hass.async_block_till_done()
        assert not entity("watts") and not entity("relay")
        passive.assert_not_awaited()
        await update(OPTIONS)
        passive.assert_awaited_once()
        watts, relay = entity("watts"), entity("relay")
        assert hass.states.get(watts).state == "1315"
        assert hass.states.get(relay).state == "on"
        assert MAC not in str(hass.states.get(watts)) and HOST not in str(hass.states.get(relay))
        assert entry.runtime_data.data == account()
        entry.runtime_data.async_set_updated_data({"42": {**account()["42"], "online": False}})
        await hass.async_block_till_done()
        assert entity("watts") == watts and entity("relay") == relay
        assert hass.states.get(watts).state == hass.states.get(relay).state == "unavailable"
        registry.async_update_entity(watts, disabled_by=er.RegistryEntryDisabler.USER)
        await hass.async_block_till_done()
        await update({})
        assert not entity("watts") and not entity("relay")
        assert hass.states.get(watts) is hass.states.get(relay) is None
        assert len(polls) == 1
        assert passive.await_count == 1
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize("outcome", ["cancel", "busy", "empty"])
async def test_cancel_during_window_or_backoff(
    hass,
    enable_custom_integrations,
    monkeypatch,
    passive,
    outcome,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_44",
        options=OPTIONS,
        data={"account": "synthetic@invalid.test", "password": "unused"},
    )
    entry.add_to_hass(hass)

    def poll(client):
        client.uid = 44
        return account()

    monkeypatch.setattr(SwitcherClient, "poll", poll)
    started = asyncio.Event()
    ended = asyncio.Event()

    async def wait(callback):
        started.set()
        try:
            if outcome == "cancel":
                callback(frame(), HOST)
                await asyncio.Event().wait()
            if outcome == "busy":
                raise OSError("port in use")
        finally:
            ended.set()

    passive.side_effect = wait
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await asyncio.wait_for(started.wait(), 1)
        await hass.async_block_till_done()
        passive.assert_awaited_once()
        if outcome == "cancel":
            assert not ended.is_set()
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert ended.is_set()
    passive.assert_awaited_once()


async def test_multiple_sources_off_reports_and_duplicate_bindings(hass, entry, passive):
    entry.runtime_data.data["43"] = {**entry.runtime_data.data["42"], "did_int": 43, "dmac": OTHER}
    second = {**SOURCE, "dmac": OTHER, "host": HOST2, "device_id": "200aaa"}
    configs = {"42": SOURCE, "43": second}
    entry.options = {"onwall_monitor": configs}
    m = monitor._Monitor(hass, entry, Mock())
    m.targets = monitor._targets(entry)
    assert set(m.targets) == {"42", "43"}

    async def receive(callback):
        callback(frame(on=0, watts=1400), HOST)
        callback(frame(mac=OTHER, device="200aaa"), HOST2)
        callback(frame(mac=OTHER, device="200bbb"), HOST2)

    passive.side_effect = receive
    await m.window(m.targets)
    assert set(m.samples) == {"42"}
    assert monitor._Diagnostic(m, "42", watts=True).native_value == 0
    assert monitor._Diagnostic(m, "42", watts=False).native_value == "off"
    m.close()
    assert not m.expiry and not m.samples
    for key in ("host", "device_id"):
        configs["43"] = {**second, key: SOURCE[key]}
        assert not monitor._targets(entry)


@pytest.mark.parametrize("bad_config", [None, [], {"42": None}, {"42": {}}, {"42": SOURCE}])
async def test_shared_touch_never_eligible(hass, entry, passive, bad_config):
    entry.runtime_data.data["42"].update(device_type="030B", family="plug")
    entry.options = {"onwall_monitor": bad_config}
    entry.runtime_data.async_add_listener = Mock()
    add = Mock()
    m = monitor._Monitor(hass, entry, add)
    m.apply_options()
    await asyncio.sleep(0)
    passive.assert_not_called()
    add.assert_not_called()
    assert not m.task and not m.targets
    m.close()
