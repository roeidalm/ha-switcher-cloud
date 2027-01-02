"""Check opt-in inventory observations using synthetic HA registry devices."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.switcher_cloud import firmware_journal as journal
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS


@pytest.fixture
async def env(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_42",
        state=ConfigEntryState.LOADED,
    )
    entry.add_to_hass(hass)
    data, ids, listeners, events = {}, {}, [], []
    for did, code in enumerate(PRODUCTS, 1):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, str(did))},
        )
        ids[code] = device.id
        for line in range(len(PANEL_LINES.get(code, [None]))):
            data[f"{did}-{line}"] = {
                "device_type": code,
                "did_int": did,
                "dmac": f"private-mac-{did}",
                "firmware": "0110",
                "owner": did % 2 == 0,
                "online": did % 3 == 0,
                "name": "private-device-name",
                "device_pwd": "private-field",
            }

    @callback
    def subscribe(fn):
        listeners.append(fn)
        return lambda: listeners.remove(fn)

    @callback
    def capture(event):
        events.append(dict(event.data))

    hass.bus.async_listen(f"{DOMAIN}_firmware_changed", capture)
    co = entry.runtime_data = SimpleNamespace(
        hass=hass,
        config_entry=entry,
        data=data,
        _stopped=False,
        last_update_success=True,
        lan=SimpleNamespace(cloud_available=True),
        client=Mock(uid=42, auth_error=None),
        async_add_listener=subscribe,
    )
    journal.register_journal(hass)
    await journal.async_setup_journal(hass, entry)

    async def call(action="list", *, context=None, **extra):
        return await hass.services.async_call(
            DOMAIN,
            "firmware_history",
            {"config_entry_id": entry.entry_id, "action": action, **extra},
            context=context,
            blocking=True,
            return_response=True,
        )

    async def update():
        for fn in listeners:
            fn()
        await hass.async_block_till_done()

    return SimpleNamespace(
        co=co,
        entry=entry,
        data=data,
        events=events,
        ids=ids,
        listeners=listeners,
        call=call,
        update=update,
        store=journal.journal_store(hass, entry.entry_id),
    )


async def test_admin_only_and_disabled_by_default(hass, env):
    assert await env.call() == {"enabled": False, "devices": [], "changes": []}
    assert not env.listeners and not env.events
    assert await env.store.async_load() is None
    for action in ("start", "stop"):
        with pytest.raises(ServiceValidationError):
            await env.call(action)
    user = MockUser().add_to_hass(hass)
    for action in ("list", "start", "stop"):
        with pytest.raises(Unauthorized):
            await env.call(action, confirm=True, context=Context(user_id=user.id))
    assert env.co.client.mock_calls == []


async def test_all_models_shared_lines_dedupe_and_stop(env):
    initial = await env.call("start", confirm=True)
    assert len(initial["devices"]) == len(PRODUCTS)
    assert all(device["version"] == "1.16" for device in initial["devices"])
    assert not initial["changes"] and not env.events
    for row in env.data.values():
        row["firmware"] = "0111"
    await env.update()
    await env.update()
    history = await env.call()
    assert len(history["changes"]) == len(env.events) == len(PRODUCTS)
    assert {event["device_id"] for event in env.events} == set(env.ids.values())
    for event in env.events:
        assert event["previous"] == "1.16" and event["current"] == "1.17"
        assert event["config_entry_id"] == env.entry.entry_id
        assert event["direction"] == "higher" and event["observed_at"] > 0
    assert "private" not in repr([history, env.events, await env.store.async_load()])
    assert "identity" not in repr([history, env.events])
    assert await env.call("start", confirm=True) == history
    assert len(env.listeners) == 1
    assert not (await env.call("stop", confirm=True))["enabled"]
    assert not env.listeners
    assert await journal.journal_store(env.co.hass, env.entry.entry_id).async_load() is None
    assert env.co.client.mock_calls == []


async def test_silent_restart_and_untrusted_fields(hass, env):
    await env.call("start", confirm=True)
    env.co.firmware_journal.close()
    for row in env.data.values():
        row["firmware"] = "0101"
    await journal.async_setup_journal(hass, env.entry)
    assert not env.events
    change = (await env.call(limit=1))["changes"]
    assert len(change) == 1 and change[0]["direction"] == "lower"
    env.co.firmware_journal.close()
    saved = await journal.journal_store(hass, env.entry.entry_id).async_load()
    saved["changes"].extend([{"device_id": ["private"]}, None, dict(change[0], current="private")])
    await env.store.async_save(saved)
    await journal.async_setup_journal(hass, env.entry)
    assert "private" not in repr(await env.call())
    assert not env.events
    assert env.co.client.mock_calls == []


async def test_stale_cloud_missing_versions_and_identity_loss(env):
    row = next(iter(env.data.values()))
    env.data.clear()
    env.data["only"] = row
    await env.call("start", confirm=True)
    env.co.lan.cloud_available = False
    row["firmware"] = "0111"
    await env.update()
    with pytest.raises(ServiceValidationError):
        await env.call()
    env.co.lan.cloud_available = True
    env.co.client.uid += 1
    with pytest.raises(ServiceValidationError):
        await env.call()
    env.co.client.uid -= 1
    for invalid in [None, "ffff", "private-string", "01.16"]:
        row["firmware"] = invalid
        await env.update()
    assert not env.events
    row["firmware"] = "0111"
    await env.update()
    assert len(env.events) == 1
    row.update(firmware="0112", dmac="replacement")
    await env.update()
    assert not (await env.call())["changes"]
    assert len(env.events) == 1
    env.data.clear()
    await env.update()
    assert await env.call() == {"enabled": True, "changes": [], "devices": []}


async def test_only_committed_changes_notify(env, monkeypatch):
    await env.call("start", confirm=True)
    for row in env.data.values():
        row["firmware"] = "0111"
    with monkeypatch.context() as patch:
        patch.setattr(env.co.firmware_journal, "store", SimpleNamespace(async_save=AsyncMock()))
        await env.update()
        with pytest.raises(HomeAssistantError):
            await env.call()
    assert not env.events
    await env.update()
    assert len(env.events) == len(PRODUCTS)


def test_retention_is_bounded():
    saved = {}
    for n in range(1, 110):
        saved, _ = journal._reconcile(saved, {"dev": ("fingerprint", "030B", f"1.{n}")}, "account")
    assert len(saved["changes"]) == 100
    assert saved["changes"][-1]["current"] == "1.109"


async def test_unavailable_on_restore_silently_catches_up(hass, env):
    await env.call("start", confirm=True)
    env.co.firmware_journal.close()
    env.co.lan.cloud_available = False
    for row in env.data.values():
        row["firmware"] = "0112"
    await journal.async_setup_journal(hass, env.entry)
    env.co.lan.cloud_available = True
    await env.update()
    assert not env.events
    assert len((await env.call())["changes"]) == len(PRODUCTS)


async def test_snapshot_changes_during_write(env, monkeypatch):
    await env.call("start", confirm=True)
    store = env.co.firmware_journal.store
    for row in env.data.values():
        row["firmware"] = "0111"

    async def revert(payload):
        await store.async_save(payload)
        for row in env.data.values():
            row["firmware"] = "0110"

    with monkeypatch.context() as patch:
        patch.setattr(env.co.firmware_journal, "store", SimpleNamespace(async_save=revert))
        await env.update()
    assert not env.events
    assert all(row["version"] == "1.16" for row in (await env.call())["devices"])


async def test_simulated_ha_lifecycle(hass, enable_custom_integrations, monkeypatch):
    from custom_components.switcher_cloud import webapi
    from custom_components.switcher_cloud.api import SwitcherClient

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_42",
        data={"account": "synthetic@invalid.test", "password": "unused"},
    )
    entry.add_to_hass(hass)
    polls, events = [], []
    devices = {}
    for did, code in enumerate(PRODUCTS, 1):
        for line_no, kind in enumerate(PANEL_LINES.get(code, (0,)), 1):
            row = SwitcherClient.device_state(
                {
                    "DeviceType": code,
                    "DID": did,
                    "FirmwareVersion": "0110",
                    "OnlineStatus": 1,
                    "UserType": 2,
                    "WorkStatus": base64.b64encode(bytes(32)).decode() if code == "0E01" else "",
                    "LineNo": line_no if kind else 0,
                    "LineType": kind,
                }
            )
            row["device_pwd"] = "unused"
            devices[f"{did}_L{line_no}" if kind else str(did)] = row
    inventory = next(row for row in devices.values() if row["device_type"] == "030B")

    def snapshot():
        return {k: dict(v) for k, v in devices.items()}

    def poll(client):
        client.uid = 42
        polls.append(True)
        return snapshot()

    @callback
    def capture(event):
        events.append(event)

    async def history(**kw):
        return await hass.services.async_call(
            DOMAIN,
            "firmware_history",
            {"config_entry_id": entry.entry_id, **kw},
            blocking=True,
            return_response=True,
        )

    hass.bus.async_listen(f"{DOMAIN}_firmware_changed", capture)
    monkeypatch.setattr(SwitcherClient, "poll", poll)
    monkeypatch.setattr(SwitcherClient, "start_listener", Mock())
    monkeypatch.setattr(SwitcherClient, "read_params", Mock(side_effect=AssertionError))
    monkeypatch.setattr(webapi, "get_catalog", AsyncMock(side_effect=AssertionError))
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await hass.async_block_till_done()
        assert not (await history())["enabled"]
        started = await history(action="start", confirm=True)
        assert {row["device_type"] for row in started["devices"]} == set(PRODUCTS)
        assert len(started["devices"]) == len(PRODUCTS) and not started["changes"]
        inventory["firmware"] = "0111"
        entry.runtime_data.async_set_updated_data(snapshot())
        await hass.async_block_till_done()
        assert len(events) == 1
        inventory["firmware"] = "0112"
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        restored = await history()
        assert len(restored["changes"]) == 2
        touch = next(row for row in restored["devices"] if row["device_type"] == "030B")
        assert touch["version"] == "1.18"
        assert len(events) == 1
        assert len(polls) == 2
        webapi.get_catalog.assert_not_awaited()
        SwitcherClient.read_params.assert_not_called()
    finally:
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert await journal.journal_store(hass, entry.entry_id).async_load() is None
