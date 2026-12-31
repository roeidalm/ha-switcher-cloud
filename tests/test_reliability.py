"""Exercise cloud coordination with synthetic account data, never real devices."""
from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import coordinator as module
from custom_components.switcher_cloud.const import CONF_ACCOUNT, CONF_PASSWORD, DOMAIN
from custom_components.switcher_cloud.cover import SwitcherCloudCover
from custom_components.switcher_cloud.switch import SwitcherCloudChildLock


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
