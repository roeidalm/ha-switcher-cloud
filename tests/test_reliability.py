"""Exercise cloud coordination with synthetic account data, never real devices."""
from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import coordinator as module
from custom_components.switcher_cloud import entity
from custom_components.switcher_cloud.const import CONF_ACCOUNT, CONF_PASSWORD, DOMAIN
from custom_components.switcher_cloud.cover import SwitcherCloudCover
from custom_components.switcher_cloud.number import SwitcherCloudRunTimer
from custom_components.switcher_cloud.switch import SwitcherCloudChildLock, SwitcherCloudSwitch
from custom_components.switcher_cloud.water_heater import SwitcherCloudWaterHeater


@pytest.fixture
def coord(hass, monkeypatch):
    """A single shared device and a fully mocked transport."""
    monkeypatch.setattr(module, "CONFIRM_INTERVAL", 0.005)
    monkeypatch.setattr(module, "CONFIRM_TIMEOUT", 0.15)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ACCOUNT: "a@b.c", CONF_PASSWORD: "x"})
    entry.add_to_hass(hass)
    coordinator = module.SwitcherCloudCoordinator(hass, entry)
    coordinator.async_set_updated_data({"1": {
        "family": "on_wall", "did_int": 1, "did": 1, "device_pwd": "p",
        "online": True, "on": False, "boiler": True, "timed": True,
    }})
    coordinator.client = Mock(uid=12, login_rejected=None)
    coordinator.client.pwd_block.return_value = bytes(32)
    coordinator.client.poll.side_effect = lambda: coordinator.data
    yield coordinator
    coordinator.stop_realtime()


@pytest.mark.parametrize("change", [
    {"online": False}, {"device_pwd": None}, {"family": "unknown"}, None,
])
async def test_unavailable_device_rejects_writes(coord, change):
    if change is None:
        coord.async_set_updated_data({})
    else:
        coord.data["1"].update(change)
    for operation in (
        coord.async_set_switch("1", True),
        coord.async_set_auto_shutdown("1", 7200),
        coord.async_control("1", b"command"),
    ):
        with pytest.raises(HomeAssistantError) as exc:
            await operation
        assert exc.value.translation_key == "device_unavailable"
    assert coord.pending == {}
    assert not coord.client.method_calls


async def test_cover_and_lock_reject_removed_device(coord):
    coord.data["1"]["family"] = "curtain"
    cover = SwitcherCloudCover(coord, "1")
    lock = SwitcherCloudChildLock(coord, "1")
    coord.async_set_updated_data({})
    for operation in (cover.async_open_cover, cover.async_stop_cover, lock.async_turn_on):
        with pytest.raises(HomeAssistantError) as exc:
            await operation()
        assert exc.value.translation_key == "device_unavailable"
    assert not coord.client.method_calls


async def test_queued_control_rechecks_access(coord, hass):
    lock = coord._command_locks["1"] = asyncio.Lock()
    async with lock:
        task = hass.async_create_task(coord.async_control("1", b"queued"))
        await asyncio.sleep(0)
        coord.async_set_updated_data({})
    with pytest.raises(HomeAssistantError) as exc:
        await task
    assert exc.value.translation_key == "device_unavailable"
    coord.client.send_control.assert_not_called()


async def test_unconfirmed_command_fails_and_clears_pending_timer(coord):
    with pytest.raises(HomeAssistantError) as exc:
        await coord.async_set_switch("1", True, run_seconds=600)
    assert exc.value.translation_key == "command_failed"
    assert not coord.pending and not coord.run_hint and not coord._push_events
    coord.client.send_control.assert_called_once()


async def test_confirm_observes_revocation_without_retry(coord):
    coord.client.poll.side_effect = dict
    with pytest.raises(HomeAssistantError) as exc:
        await coord.async_set_switch("1", True, run_seconds=60)
    assert exc.value.translation_key == "device_unavailable"
    assert not coord.data and not coord.run_hint
    coord.client.poll.assert_called_once()


@pytest.mark.parametrize("initial", [True, False])
async def test_failed_control_never_changes_reported_switch_state(coord, initial):
    coord.data["1"]["on"] = initial
    switch = SwitcherCloudSwitch(coord, "1")
    seen = []
    coord.async_add_listener(
        lambda: seen.append((switch.is_on, switch.extra_state_attributes["pending_target"]))
    )
    coord.client.send_control.side_effect = module.SwitcherApiError("refused")
    with pytest.raises(HomeAssistantError):
        await coord.async_set_switch("1", not initial, context=Context())
    assert seen == [(initial, not initial), (initial, None)]
    assert not coord.command_context


async def test_confirmation_skips_an_inflight_pre_send_snapshot(coord, hass):
    old = coord._poll_future = hass.loop.create_future()
    stale = {"1": {**coord.data["1"], "on": True, "power_raw": 100}}
    fresh = {"1": {**coord.data["1"], "on": True, "power_raw": 2000}}
    hass.loop.call_later(0.02, old.set_result, stale)
    coord.client.poll.side_effect = lambda: fresh
    await coord.async_set_switch("1", True)
    coord.client.poll.assert_called_once()
    assert coord.data == fresh


async def test_newer_off_status_invalidates_zero_watt_confirmation(coord, monkeypatch):
    monkeypatch.setattr(module, "POWER_WAIT", 0.05)
    readings = iter([True])
    coord.client.poll.side_effect = lambda: {
        "1": {**coord.data["1"], "on": next(readings, False), "power_raw": 0}
    }
    with pytest.raises(HomeAssistantError) as exc:
        await coord.async_set_switch("1", True)
    assert exc.value.translation_key == "command_failed"
    assert coord.data["1"]["on"] is False
    coord.client.send_control.assert_called_once()


@pytest.mark.parametrize("remaining", [None, 0, 1200, 600, 599])
async def test_existing_run_or_missing_countdown_cannot_confirm_timer(coord, remaining):
    coord.data["1"].update(family="plug", on=True, remaining=600)
    coord.client.poll.side_effect = lambda: {
        "1": {**coord.data["1"], "remaining": remaining}
    }
    with pytest.raises(HomeAssistantError) as exc:
        await coord.async_set_switch("1", True, run_seconds=600)
    assert exc.value.translation_key == "command_failed"
    assert not coord.run_hint and not coord.pending
    coord.client.send_control_single.assert_called_once()


@pytest.mark.parametrize("profile", [
    {"family": "plug"}, {"family": "on_wall"}, {"family": "bath_heater"},
    {"family": "mix", "line_type": 3, "line_no": 1, "boiler": False},
])
async def test_timer_waits_for_observed_extension_and_stays_zero_at_expiry(
    coord, profile, monkeypatch
):
    coord.data["1"].update(**profile, on=True, remaining=120)
    timer = SwitcherCloudRunTimer(coord, "1")
    timer._resync()
    coord.async_add_listener(timer._resync)
    monkeypatch.setattr(timer, "async_write_ha_state", Mock())
    observed = []

    def poll():
        observed.append(timer.native_value)
        return {"1": {**coord.data["1"], "remaining": 120 if len(observed) == 1 else 598}}

    coord.client.poll.side_effect = poll
    await timer.async_set_native_value(10)
    assert observed == [2, 2]
    assert timer._clock.value() == 598
    assert timer.native_value == 10
    clock = Mock()
    clock.monotonic.return_value = module.time.monotonic() + 600
    monkeypatch.setattr(entity, "time", clock)
    timer._resync()
    assert timer.native_value == 0
    coord.data["1"]["remaining"] = None
    timer._resync()
    assert timer.native_value is None
    coord.data["1"]["remaining"] = 598
    timer._resync()
    assert timer.native_value == 0


async def test_line_type_only_plug_cannot_encode_timer(coord):
    coord.data["1"].update(family="plug", line_no=0, line_type=3)
    with pytest.raises(ServiceValidationError) as exc:
        await coord.async_set_switch("1", True, run_seconds=600)
    assert exc.value.translation_key == "not_timed"
    coord.client.send_control.assert_not_called()
    coord.client.send_control_single.assert_not_called()


async def test_unknown_operation_cannot_switch_on_heater(coord):
    heater = SwitcherCloudWaterHeater(coord, "1")
    heater.entity_id = "water_heater.test"
    with pytest.raises(ServiceValidationError) as exc:
        await heater.async_set_operation_mode("eco")
    assert exc.value.translation_key == "not_valid_operation_mode"
    assert not coord.client.method_calls


async def test_one_account_poll_for_concurrent_waiters(coord, hass, monkeypatch):
    # HA's fixture runs executor jobs synchronously. Supply an unfinished
    # future so the four tasks observe the same outstanding network read.
    pending = hass.loop.create_future()
    executor = Mock(return_value=pending)
    monkeypatch.setattr(hass, "async_add_executor_job", executor)
    tasks = [hass.async_create_task(coord._poll()) for _ in range(4)]
    await asyncio.sleep(0)
    tasks[0].cancel()
    pending.set_result({})
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert await asyncio.gather(*tasks[1:]) == [{}, {}, {}]
    executor.assert_called_once_with(coord.client.poll)


async def test_push_bursts_deliver_one_trailing_refresh_and_stop(coord, monkeypatch):
    monkeypatch.setattr(module, "PUSH_SETTLE", 0.001)
    calls = []

    async def refresh():
        calls.append(1)
        if len(calls) == 1:
            coord._handle_push({})
            coord._handle_push({})

    monkeypatch.setattr(coord, "async_refresh", refresh)
    for _ in range(12):
        coord._handle_push({})
    await asyncio.wait_for(coord._refresh_debounce_task, timeout=1)
    assert len(calls) == 2
    coord.stop_realtime()
    coord._handle_push({})
    coord._handle_reconnect()
    assert coord._refresh_debounce_task is None


async def test_explicit_device_relation_matches_current_device(coord):
    await coord.async_control("1", b"command", relation_did=1)
    with pytest.raises(HomeAssistantError):
        await coord.async_control("1", b"other", relation_did=2)
    coord.client.send_control.assert_called_once_with(b"command", 1)


@pytest.mark.parametrize("family", ["on_wall", "plug", "bath_heater"])
async def test_immediate_timer_limit_blocks_both_transports(coord, family):
    coord.data["1"].update(family=family, auto_shutdown_s=4500, boiler=family != "bath_heater")
    coord.lan.attempt = Mock()
    with pytest.raises(ServiceValidationError) as exc:
        await coord.async_set_switch("1", True, run_seconds=5400)
    assert exc.value.translation_key == "timer_limit"
    coord.lan.attempt.assert_not_called()
    assert not coord.client.send_control.called and not coord.client.send_control_single.called
    assert not coord.pending and not coord.run_hint


async def test_calibration_rechecks_cloud_after_waiting_for_lock(coord):
    before = {
        **coord.data["1"], "device_type": "0C02", "family": "curtain", "owner": True,
        "control_mode": "prefer_local", "cloud_online": True, "position": 30,
        "locked": False, "moving_up": False, "moving_down": False,
    }
    coord.data["1"] = before
    async with coord._command_locks.setdefault("1", asyncio.Lock()):
        task = asyncio.create_task(coord.async_begin_calibration("1", before, b"test"))
        await asyncio.sleep(0)
        assert not task.done()
        coord.data["1"] = {**before, "cloud_online": False}
    with pytest.raises(ServiceValidationError):
        await task
    coord.client.send_control.assert_not_called()
