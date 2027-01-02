"""Only a recent owner check can authorize opt-in power after an offline restart."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import climate, cover, lan, light, switch
from custom_components.switcher_cloud.api import SwitcherClient, SwitcherConnectionError
from custom_components.switcher_cloud.breeze import get_remote
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator
from custom_components.switcher_cloud.devices import PANEL_LINES, classify, is_water_heater
from custom_components.switcher_cloud.lan_cache import lan_store
from custom_components.switcher_cloud.lan_config import MODELS

ROW = {
    "did": "42",
    "did_int": 42,
    "device_type": "030B",
    "family": "plug",
    "device_pwd": "private",
    "owner": True,
    "online": True,
    "boiler": True,
    "line_no": 0,
    "line_type": 0,
    "dmac": "02:11:22:33:44:55",
    "name": "Private location",
}
CFG = {
    "model": ROW["device_type"],
    "dmac": ROW["dmac"],
    "mode": "local",
    "host": "192.168.1.12",
    "device_id": "a121b3",
    "device_key": "ef",
    "token": None,
    "restart_id": "c" * 32,
}


@pytest.fixture
def owner(hass, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_4",
        data={"account": "example@example.test", "password": "unused"},
        options={"lan": {"42": CFG.copy()}},
    )
    entry.add_to_hass(hass)
    monkeypatch.setattr(lan, "SwitcherApi", MagicMock())
    monkeypatch.setattr(lan, "VERIFY_DELAYS", (0,))
    monkeypatch.setattr(lan, "_observe", AsyncMock(return_value={"on": False}))
    monkeypatch.setattr(lan.lan_api, "write", AsyncMock())
    instances = []

    def new(*, offline=False):
        co = SwitcherCloudCoordinator(hass, entry)
        entry.runtime_data = co
        co.client = Mock(uid=0 if offline else 4, login_rejected=None, auth_error=None)
        co.client.session_ready.return_value = not offline
        if offline:
            co.client.poll.side_effect = SwitcherConnectionError("offline")
        else:
            co.client.poll.return_value = {"42": ROW.copy()}
        instances.append(co)
        return co

    yield new, lan_store(hass, entry.entry_id)
    for co in instances:
        co.client.pwd_block.assert_not_called()
        co.client.send_control.assert_not_called()
        co.client.send_control_single.assert_not_called()
        co.stop_realtime()


async def test_fresh_private_owner_restart_and_power_only(owner):
    new, store = owner
    co = new()
    await co.async_refresh()
    data = await store.async_load()
    assert set(data) == {"checked", "revision", "owners"}
    assert data["owners"] == {"42": CFG["restart_id"]}
    assert co.lan.restart_expiry("42") == data["checked"] + 3600
    assert co.lan.restart_expiry("43") is None
    assert all(x not in str(data) for x in ("private", ROW["name"], CFG["host"], CFG["device_id"]))

    restored = new(offline=True)
    await restored.async_refresh()
    assert restored.last_update_success and not restored.lan.cloud_available
    st = restored.data["42"]
    assert st["online"] and st["state_source"] == "lan"
    assert "device_pwd" not in st and "name" not in st
    with pytest.raises(HomeAssistantError):
        restored.require_device("42")
    with pytest.raises(HomeAssistantError):
        await restored.async_set_auto_shutdown("42", 3600)
    lan._observe.side_effect = [{"on": False}, {"on": True}]
    await restored.async_set_switch("42", True)
    lan.lan_api.write.assert_awaited_once()
    assert restored.data["42"]["on"] is True
    assert await store.async_load() == data


async def test_real_entry_starts_and_unloads_during_outage(hass, owner, enable_custom_integrations):
    new, _ = owner
    online = new()
    await online.async_refresh()
    online.stop_realtime()
    entry = online.config_entry
    with (
        patch.object(SwitcherClient, "poll", side_effect=SwitcherConnectionError("offline")),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request") as request,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.data["42"]["state_source"] == "lan"
        assert "device_pwd" not in entry.runtime_data.data["42"]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        request.assert_not_called()


@pytest.mark.parametrize("case", ["disabled", "prefer", "guest", "token", "session", "wrong_user"])
async def test_ineligible_owner_cache_is_never_created(owner, case):
    new, store = owner
    co = new()
    cfg = co.lan.bindings["42"]
    if case == "disabled":
        cfg.pop("restart_id")
    elif case == "prefer":
        cfg["mode"] = "prefer_local"
    elif case == "guest":
        co.client.poll.return_value["42"]["owner"] = False
    elif case == "token":
        cfg.update(model="0F04", device_key="00", token="A" * 22 + "==")
    elif case == "session":
        co.client.session_ready.return_value = False
    elif case == "wrong_user":
        co.client.uid = 6
    await co.async_refresh()
    assert not await store.async_load()
    lan._observe.reset_mock()
    with pytest.raises(UpdateFailed):
        await new(offline=True)._async_update_data()
    lan._observe.assert_not_awaited()


@pytest.mark.parametrize(
    "case", ["revoked", "guest", "rejected", "expired", "future", "options", "id", "invalid"]
)
async def test_revoke_or_expire_refuses_restart_without_contacting_lan(owner, hass, case):
    new, store = owner
    co = new()
    await co.async_refresh()
    cached = await store.async_load()
    if case == "revoked":
        co.client.poll.return_value = {}
        await co.async_refresh()
    elif case == "guest":
        co.client.poll.return_value["42"]["owner"] = False
        await co.async_refresh()
    elif case == "options":
        hass.config_entries.async_update_entry(
            co.config_entry, options={"lan": {"42": {**CFG, "host": "10.0.0.5"}}}
        )
    elif case == "id":
        co.lan.bindings["42"]["restart_id"] = "a" * 32
    elif case == "invalid":
        await store.async_save({"owners": [42]})
    elif case in ("expired", "future"):
        checked = int(time.time()) + (-3700 if case == "expired" else 10)
        await store.async_save({**cached, "checked": checked})
    lan._observe.reset_mock()
    cold = new(offline=True)
    if case == "rejected":
        cold.client.login_rejected = (5, 0)
    with pytest.raises(UpdateFailed):
        await cold._async_update_data()
    lan._observe.assert_not_awaited()


@pytest.mark.parametrize("reason", ["expired", "rejected", "changed"])
async def test_expiry_or_auth_rejection_during_preflight_prevents_write(owner, reason):
    new, _ = owner
    await new().async_refresh()
    co = new(offline=True)
    await co.async_refresh()

    async def revoke(*args):
        if reason == "expired":
            co.lan._owners.snapshot["checked"] -= 3601
        elif reason == "changed":
            co.lan.bindings["42"]["host"] = "10.0.0.44"
        else:
            co.client.auth_error = RuntimeError()
        return {"on": False}

    lan._observe.side_effect = revoke
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("42", True)
    lan.lan_api.write.assert_not_awaited()


def configure_owner(co, code, line=0):
    model = MODELS[code]
    co.lan.bindings["42"].update(
        model=code, token="A" * 22 + "==" if model.token_needed else None,
        device_key="ef" if model.protocol_type == 1 else "00",
    )
    key = f"42_L{line}" if line else "42"
    row = {
        **ROW, "device_type": code, "family": classify(code)[0].value,
        "line_no": line, "line_type": PANEL_LINES[code][line - 1] if line else 0,
        "boiler": is_water_heater(code),
    }
    if code == "0E01":
        row["remote_id"] = "ELEC7022"
    co.client.poll.return_value = {key: row}
    return key


@pytest.mark.parametrize(
    ("code", "line"),
    [(code, n) for code in sorted(MODELS) for n in (
        range(1, len(PANEL_LINES[code]) + 1) if code in PANEL_LINES else (0,)
    ) if code != "0321"],
)
async def test_only_exact_owner_lines_reappear_without_cloud_credentials(owner, code, line):
    new, store = owner
    online = new()
    key = configure_owner(online, code, line)
    await online.async_refresh()
    cache = await store.async_load()
    assert set(cache["owners"]) == {key}
    assert "device_pwd" not in str(cache) and CFG["host"] not in str(cache)
    co = new(offline=True)
    await co.async_refresh()
    assert co.last_update_success and set(co.data) == {key}
    st = co.require_device(key, allow_restored=True)
    assert st["online"] and st["owner"] and "device_pwd" not in st
    assert st["device_type"] == code and st["line_no"] == line
    with pytest.raises(HomeAssistantError):
        co.require_device(key)
    lan.lan_api.write.assert_not_awaited()


@pytest.mark.parametrize("reason", ["guest", "other", "line", "duplicate", "password"])
async def test_ambiguous_panel_rejects_entire_restart_enrollment(owner, reason):
    new, store = owner
    co = new()
    key = configure_owner(co, "0F01", 3)
    other = {**co.client.poll.return_value[key], "line_no": 1, "line_type": 3}
    other.update({
        "guest": {"owner": False}, "other": {"dmac": "02:11:22:33:44:99"},
        "line": {"line_type": 12}, "duplicate": {"line_no": 2}, "password": {"device_pwd": ""},
    }[reason])
    co.client.poll.return_value["42_L1"] = other
    await co.async_refresh()
    assert not await store.async_load()


@pytest.mark.parametrize("op", ["power", "position", "lock", "stop"])
async def test_panel_outage_commands_only_use_original_line(owner, op):
    new, _ = owner
    online = new()
    key = configure_owner(online, "0F02", 1 if op == "power" else 3)
    await online.async_refresh()
    co = new(offline=True)
    await co.async_refresh()
    before = {"position": 0, "on": False, "locked": False, "moving_up": op == "stop"}
    lan._observe.side_effect = [before, {
        **before, "position": 100, "on": True, "locked": True, "moving_up": False,
    }]
    if op == "power":
        await light.SwitcherCloudMixLight(co, key).async_turn_on()
    elif op == "lock":
        await switch.SwitcherCloudChildLock(co, key).async_turn_on()
    elif op == "stop":
        await cover.SwitcherCloudCover(co, key).async_stop_cover()
    else:
        await cover.SwitcherCloudCover(co, key).async_open_cover()
    lan.lan_api.write.assert_awaited_once()
    _, row, operation, _ = lan.lan_api.write.await_args.args
    assert operation == op and row["line_no"] == (1 if op == "power" else 3)
    assert "device_pwd" not in row
    with pytest.raises(HomeAssistantError):
        await co.async_control(key, b"cloud", lambda _: True)


async def test_breeze_offline_only_existing_remote_and_basic_climate(owner, hass):
    new, _ = owner
    online = new()
    key = configure_owner(online, "0E01")
    await online.async_refresh()
    co = new(offline=True)
    state = {
        "on": True, "mode": 4, "fan": 1, "target_temp": 26, "temperature": 27.5,
        "swing": False, "remote_id": "ELEC7022",
    }
    lan._observe.return_value = state
    await co.async_refresh()
    remote = await hass.async_add_executor_job(get_remote, state["remote_id"])
    entity = climate.BreezeClimate(co, key, {remote.remote_id: remote})
    assert entity.available
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on_with_timer(10)
    with pytest.raises(HomeAssistantError):
        await entity.async_assume_state(False)
    lan.lan_api.write.assert_not_awaited()
    lan._observe.side_effect = [state, {**state, "on": False}]
    await entity.async_turn_off()
    lan.lan_api.write.assert_awaited_once()
    assert lan.lan_api.write.await_args.args[2] == "breeze"
    co.data[key]["remote_id"] = "OTHER"
    assert not entity.available and not co.lan.restored(key, co.data[key])


@pytest.mark.parametrize("case", ["restore", "permission", "mapping"])
async def test_outage_command_queued_across_recovery_never_changes_targets(owner, case):
    new, _ = owner
    online = new()
    await online.async_refresh()
    co = new(offline=True)
    await co.async_refresh()
    async with co._command_locks.setdefault("42", asyncio.Lock()):
        task = asyncio.create_task(co.async_set_switch("42", True))
        await asyncio.sleep(0)
        if case == "restore":
            co.client.poll.side_effect = None
            co.client.poll.return_value = {"42": ROW.copy()}
            co.client.uid = 4
            co.client.session_ready.return_value = True
            await co.async_refresh()
        elif case == "permission":
            co.data["42"]["owner"] = False
        else:
            co.lan.bindings["42"]["device_id"] = "000def"
    with pytest.raises(HomeAssistantError):
        await task
    lan.lan_api.write.assert_not_awaited()
