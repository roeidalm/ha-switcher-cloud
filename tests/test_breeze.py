"""Offline Breeze tests using the real remote database and a stub cloud connection."""

from __future__ import annotations

import asyncio
import struct
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("aioswitcher")
pytest.importorskip("homeassistant")

from aioswitcher.device import DeviceState, ThermostatFanLevel, ThermostatMode, ThermostatSwing
from homeassistant.components.climate import FAN_HIGH, FAN_LOW, SWING_VERTICAL, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError

from custom_components.switcher_cloud import climate
from custom_components.switcher_cloud.breeze import build_command, get_remote
from custom_components.switcher_cloud.devices import parse_aircon


@pytest.fixture(scope="module")
def remote():
    return get_remote("ELEC7022")


@pytest.fixture
def state():
    raw = bytes.fromhex("02 1301 01 04 1a 10 00 00") + b"ELEC7022" + bytes(15)
    return {
        **parse_aircon(raw).as_dict(),
        "family": "aircon",
        "did_int": 1234,
        "device_pwd": "test",
        "device_type": "0E01",
        "online": True,
    }


@pytest.fixture
def coordinator(state):
    return SimpleNamespace(
        data={"1234": state},
        last_update_success=True,
        client=SimpleNamespace(uid=5678, pwd_block=Mock(return_value=b"p" * 32)),
        async_control=AsyncMock(),
    )


def test_ir_layout_preserves_duration_once(remote, state):
    command = build_command(remote, state, temperature=23)
    body = command.body(1234, 5678, b"p" * 32)
    assert struct.unpack_from("<II32sBH", body) == (1234, 5678, b"p" * 32, 1, len(body) - 43)
    assert body[43:47] == bytes(4)
    assert body[47:].decode("utf-8").startswith("NECX|")
    assert body[43:] == bytes.fromhex(
        remote.build_command(
            DeviceState.ON,
            ThermostatMode.COOL,
            23,
            ThermostatFanLevel.LOW,
            ThermostatSwing.OFF,
            DeviceState.ON,
        ).command
    )
    assert not command.confirmed(state)
    assert command.confirmed({**state, "target_temp": 23})
    assert not command.confirmed({**state, "target_temp": 23, "online": False})


def test_swing_uses_dedicated_remote_command(remote, state):
    assert remote.separated_swing_command
    command = build_command(remote, state, swing=True)
    assert command.payload == bytes.fromhex(remote.build_swing_command(ThermostatSwing.ON).command)
    assert command.confirmed({**state, "swing": True})


def test_redundant_power_is_not_replayed(remote, state):
    assert build_command(remote, state, power=True) is None
    assert build_command(remote, {**state, "on": False}, power=False) is None
    assert build_command(remote, state, power=False).confirmed({**state, "on": False})


@pytest.mark.parametrize(
    "changes,request_args",
    [
        ({"on": None}, {"power": True}),
        ({"remote_id": "MISMATCH"}, {"power": True}),
        ({"on": False}, {"fan": ThermostatFanLevel.LOW}),
        ({"mode": 2}, {"temperature": 20}),
        ({}, {"temperature": 22.5}),
        ({}, {"temperature": 50}),
        ({"mode": 255}, {"power": False}),
    ],
)
def test_unavailable_controls_never_emit_ir(remote, state, changes, request_args):
    with pytest.raises(ValueError):
        build_command(remote, {**state, **changes}, **request_args)


async def test_climate_uses_device_relation_and_remote_features(remote, state, coordinator):
    entity = climate.BreezeClimate(coordinator, "1234", {remote.remote_id: remote})
    assert entity.available and entity.hvac_mode == HVACMode.COOL
    assert entity.fan_mode == FAN_LOW
    assert (entity.min_temp, entity.max_temp) == (17, 30)
    if climate.NATIVE_TEMPERATURE:
        assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
        assert entity.native_current_temperature == 27.5
        assert entity.native_target_temperature == 26
    else:
        assert entity.temperature_unit == UnitOfTemperature.CELSIUS
        assert entity.current_temperature == 27.5
        assert entity.target_temperature == 26
    await entity.async_set_temperature(temperature=22.0, hvac_mode=HVACMode.HEAT)
    call = coordinator.async_control.await_args
    assert call.kwargs["relation_did"] == 1234
    did, body, confirmed = call.args
    assert did == "1234" and body[40] == 1
    assert confirmed({**state, "mode": 5, "target_temp": 22})
    assert not confirmed({**state, "target_temp": 22})
    await entity.async_set_swing_mode(SWING_VERTICAL)
    assert coordinator.async_control.await_args.args[2]({**state, "swing": True})
    await entity.async_set_fan_mode(FAN_HIGH)
    assert coordinator.async_control.await_args.args[2]({**state, "fan": 3})
    await entity.async_set_hvac_mode(HVACMode.OFF)
    assert coordinator.async_control.await_args.args[2]({**state, "on": False})
    state.update(on=False)
    await entity.async_turn_on()
    assert coordinator.async_control.await_args.args[2]({**state, "on": True})
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(temperature=21)
    state.update(online=False)
    assert not entity.available
    with pytest.raises(ServiceValidationError):
        await entity.async_turn_on()
    assert coordinator.async_control.await_count == 5


async def test_concurrent_changes_use_confirmed_settings(remote, state, coordinator):
    entity = climate.BreezeClimate(coordinator, "1234", {remote.remote_id: remote})
    sent = []

    async def control(did, body, done, *, relation_did, local):
        assert local[0] == "breeze"
        sent.append(body)
        await asyncio.sleep(0)
        state.update(target_temp=22)

    coordinator.async_control.side_effect = control
    await asyncio.gather(
        entity.async_set_temperature(temperature=22), entity.async_set_fan_mode(FAN_HIGH)
    )
    assert len(sent) == 2
    assert sent[1][43:] == build_command(remote, state, fan=ThermostatFanLevel.HIGH).payload


async def test_dynamic_discovery_unknown_then_paired(state, coordinator, monkeypatch):
    platform = Mock()
    monkeypatch.setattr(climate.entity_platform, "async_get_current_platform", lambda: platform)
    coordinator.async_add_listener = Mock(side_effect=lambda cb: cb)
    tasks = []

    def schedule(_, coroutine, name):
        tasks.append(asyncio.create_task(coroutine, name=name))

    entry = SimpleNamespace(
        runtime_data=coordinator,
        async_on_unload=Mock(),
        async_create_task=schedule,
    )
    hass = SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=asyncio.to_thread))
    added = []
    state.update(remote_id="UNKNOWN")
    await climate.async_setup_entry(hass, entry, added.extend)
    assert {call.args[0] for call in platform.async_register_entity_service.call_args_list} == {
        "breeze_assume_state",
        "breeze_turn_on_with_timer",
        "breeze_set_auto_off",
    }
    coordinator.async_update_listeners = coordinator.async_add_listener.call_args.args[0]
    await asyncio.gather(*tasks)
    coordinator.async_update_listeners()
    assert len(tasks) == 1 and not added
    state.update(remote_id="ELEC7022")
    coordinator.async_update_listeners()
    await asyncio.gather(*tasks)
    assert len(added) == 1 and added[0].available
    coordinator.async_update_listeners()
    assert len(added) == 1
    state.update(remote_id="UNKNOWN")
    assert not added[0].available


async def test_active_timer_does_not_resend_power(remote, state, coordinator):
    entity = climate.BreezeClimate(coordinator, "1234", {remote.remote_id: remote})
    state.update(autoclosing=3600)
    await entity.async_turn_on_with_timer(30)
    _, body, done = coordinator.async_control.await_args.args
    assert body[40:] == struct.pack("<BHI", 1, 4, 1800)
    assert not done(state)
    assert done({**state, "isdelay": 1, "remaining": 1799})
    assert not done({**state, "isdelay": 1, "remaining": 100})
    with pytest.raises(ServiceValidationError):
        await entity.async_turn_on_with_timer(61)
    coordinator.async_control.assert_awaited_once()
    state.update(on=False)
    await entity.async_turn_on_with_timer(10)
    _, body, done = coordinator.async_control.await_args.args
    assert body[43:47] == struct.pack("<I", 600)
    assert body[47:].startswith(b"NECX|")
    assert not done({**state, "isdelay": 1, "remaining": 599})


async def test_state_sync_and_auto_off_settings(remote, state, coordinator):
    coordinator.async_write_breeze_params = AsyncMock()
    entity = climate.BreezeClimate(coordinator, "1234", {remote.remote_id: remote})
    state.update(swing=True)
    await entity.async_assume_state(False)
    did, body = coordinator.async_write_breeze_params.await_args.args
    assert did == "1234"
    assert body[40:] == struct.pack("<HHH4B", 1, 0x0B03, 4, 0, 4, 26, 0x11)
    await entity.async_set_auto_off(75)
    _, body = coordinator.async_write_breeze_params.await_args.args
    assert body[40:] == struct.pack("<HHHI", 1, 0x0B09, 4, 4500)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_auto_off(0)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_auto_off(15)
    await entity.async_set_auto_off(0, confirm_disable=True)
    _, body = coordinator.async_write_breeze_params.await_args.args
    assert body[40:] == struct.pack("<HHHI", 1, 0x0B09, 4, 0)
    assert coordinator.async_write_breeze_params.await_count == 3
    coordinator.async_control.assert_not_awaited()


@pytest.mark.skipif(
    find_spec("pytest_homeassistant_custom_component") is None,
    reason="Home Assistant test harness not installed",
)
async def test_breeze_ha_integration(hass, state, enable_custom_integrations):
    """The real entity registry and HA action target routing, including late pairing."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.switcher_cloud.api import SwitcherClient
    from custom_components.switcher_cloud.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN, data={"account": "u@example.test", "password": "unused"})
    entry.add_to_hass(hass)
    data = {}
    with (
        patch.object(SwitcherClient, "poll", side_effect=lambda: data.copy()),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "send_write_params") as write,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            await hass.async_block_till_done()
            assert not hass.states.async_entity_ids("climate")
            data["1234"] = {**state, "name": "Bedroom"}
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
            (entity_id,) = hass.states.async_entity_ids("climate")
            assert hass.states.get(entity_id).state == "cool"
            await hass.services.async_call(
                DOMAIN,
                "breeze_assume_state",
                {"entity_id": entity_id, "assume_on": False},
                blocking=True,
            )
            assert write.call_args.args[1] == 1234
            assert write.call_args.args[0][-4:] == bytes([0, 4, 26, 16])
        finally:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
