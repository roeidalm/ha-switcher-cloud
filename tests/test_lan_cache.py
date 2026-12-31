"""Only a recent owner check can authorize opt-in power after an offline restart."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan
from custom_components.switcher_cloud.api import SwitcherClient, SwitcherConnectionError
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator
from custom_components.switcher_cloud.lan_cache import lan_store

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
