"""A shortcut only forwards a deliberate HA button press to a verified target."""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS, is_timed
from custom_components.switcher_cloud.shortcuts import SHORTCUTS, choices, invocation, ready


def sample(code, did=42):
    rows = {}
    for line, kind in enumerate(PANEL_LINES.get(code, [0]), start=int(code in PANEL_LINES)):
        key = f"{did}_L{line}" if line else str(did)
        row = SwitcherClient.device_state({
            "DID": did, "DeviceType": code, "LineNo": line, "LineType": kind,
            "OnlineStatus": 1, "UserType": 1, "DMAC": "021122334455",
        })
        rows[key] = {**row, "on": False, "device_pwd": "synthetic", "remote_id": "1"}
    return rows


@pytest.fixture
async def account(hass, enable_custom_integrations):
    entry = MockConfigEntry(domain=DOMAIN, data={"account": "test@example.invalid", "password": "fake"})
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value=sample("030B")) as poll,
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request", side_effect=AssertionError("unexpected request")),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not hass.states.async_entity_ids("button")
        poll.reset_mock()
        yield entry
        poll.assert_not_called()
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def submitter(hass, entry):
    flow = hass.config_entries.options
    fid = (await flow.async_init(entry.entry_id))["flow_id"]

    async def submit(**data):
        return await flow.async_configure(fid, data)

    assert (await submit(next_step_id="shortcuts"))["step_id"] == "shortcuts"
    return submit


async def create(hass, entry):
    submit = await submitter(hass, entry)
    assert (await submit(device="42"))["step_id"] == "shortcut_add"
    result = await submit(command="run_15", confirm=True)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    uid, = entry.options[SHORTCUTS]
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, uid)
    assert button and hass.states.get(button).state != "unavailable"
    return uid, button


async def test_create_press_remove_and_repeated_press(hass, account):
    co = account.runtime_data
    with patch.object(co, "async_set_switch") as dispatch:
        uid, button = await create(hass, account)
        assert "synthetic" not in str(account.options)
        dispatch.assert_not_awaited()
        ctx = Context()
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True, context=ctx)
        dispatch.assert_awaited_once_with("42", True, run_seconds=900, context=ctx)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        co.data.clear()
        submit = await submitter(hass, account)
        assert (await submit(device=uid))["step_id"] == "shortcut_remove"
        assert (await submit(confirm=True))["type"] == "create_entry"
        await hass.async_block_till_done()
        assert not account.options[SHORTCUTS]
        assert not hass.states.get(button)
        assert er.async_get(hass).async_get(button) is None
        assert dispatch.await_count == 1


@pytest.mark.parametrize("reason", ["cancel", "changed", "duplicate"])
async def test_add_requires_unique_confirmed_choice(hass, account, reason):
    if reason == "duplicate":
        await create(hass, account)
    submit = await submitter(hass, account)
    await submit(device="42")
    if reason == "changed":
        account.runtime_data.data["42"]["owner"] = False
    result = await submit(command="run_15", confirm=reason != "cancel")
    assert result["reason"] == {"duplicate": "shortcut_exists", "cancel": "cancelled", "changed": "stale"}[reason]


@pytest.mark.parametrize("change", [
    {"owner": False}, {"device_type": "0317"}, {"dmac": "021122334456"}, {"online": False},
    {"device_pwd": None}, {"line_no": 2}, {"line_type": 12}, {"auto_shutdown_s": 600},
])
async def test_reject_drift_even_before_state_notification(hass, account, change):
    co = account.runtime_data
    _, button = await create(hass, account)
    co.data["42"].update(change)
    spec, = account.options[SHORTCUTS].values()
    assert not ready(hass, account, spec)
    # The HA entity service skips unavailable buttons before invoking them.
    with patch.object(co, "async_set_switch") as dispatch:
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    dispatch.assert_not_awaited()


async def test_local_owner_only_and_exact_registry_binding(hass, account):
    co = account.runtime_data
    spec = choices(hass, account, "42")["turn_off"]
    assert ready(hass, account, spec)
    co.lan.cloud_available = False
    assert not ready(hass, account, spec)
    co.data["42"]["state_source"] = "lan"
    assert ready(hass, account, spec)
    co.data["42"]["owner"] = False
    assert not ready(hass, account, choices(hass, account, "42")["turn_off"])
    co.data["42"]["owner"] = True
    er.async_get(hass).async_update_entity(spec["entity"], new_entity_id="switch.reassigned")
    assert not ready(hass, account, spec)


@pytest.mark.parametrize("code", sorted(PRODUCTS))
async def test_only_model_specific_services_on_every_circuit(hass, account, code):
    co = account.runtime_data
    co.data = sample(code, 99)
    if code == "0E01":
        co.data["99"]["autoclosing"] = 3600
    registry = er.async_get(hass)
    for key, row in co.data.items():
        kind = row["line_type"]
        if code in ("0C01", "0C02") or kind == 12:
            domain = "cover"
        elif kind == 3:
            domain = "light"
        elif code == "0E01":
            domain = "climate"
        else:
            domain = "switch"
        suffix = "power" if domain == "switch" else domain
        target = registry.async_get_or_create(
            domain, DOMAIN, f"{DOMAIN}_{key}_{suffix}", config_entry=account,
        ).entity_id
        if domain == "light":
            timer = registry.async_get_or_create(
                "number", DOMAIN, f"{DOMAIN}_{key}_run_timer", config_entry=account,
            ).entity_id
        available = choices(hass, account, key)
        if domain == "cover":
            assert set(available) == {"open_cover", "stop_cover", "close_cover", "half_open"}
            assert invocation(available["half_open"]) == (
                "cover", "set_cover_position", {"entity_id": target, "position": 50},
            )
        else:
            assert invocation(available["turn_off"]) == (domain, "turn_off", {"entity_id": target})
            assert ("turn_on" in available) != is_timed(code)
            if domain == "light":
                assert invocation(available["run_30"]) == ("number", "set_value", {"entity_id": timer, "value": 30})
            elif code == "01A8":
                assert set(available) == {"turn_on", "turn_off"}
            else:
                expected = "breeze_turn_on_with_timer" if domain == "climate" else "turn_on_with_timer"
                assert invocation(available["run_10"]) == (DOMAIN, expected, {"entity_id": target, "timer_minutes": 10})

                if domain == "climate":
                    row["control_mode"] = "local"
                    assert set(choices(hass, account, key)) == {"turn_on", "turn_off"}


async def test_offline_reload_and_voice_review_do_not_dispatch(hass, account):
    uid, button = await create(hass, account)
    from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator

    with (
        patch.object(SwitcherClient, "poll", return_value=sample("030B")),
        patch.object(SwitcherCloudCoordinator, "async_set_switch") as dispatch,
    ):
        assert await hass.config_entries.async_reload(account.entry_id)
        await hass.async_block_till_done()
        assert hass.states.async_entity_ids("button") == [button]
        assert hass.states.get(button).state != "unavailable"
        flow = hass.config_entries.options
        fid = (await flow.async_init(account.entry_id))["flow_id"]
        await flow.async_configure(fid, {"next_step_id": "assistants"})
        result = await flow.async_configure(fid, {"device": f"42:{uid}", "assistant": "conversation"})
        assert result["description_placeholders"]["entity"] == button
        await flow.async_configure(fid, {"expose": True, "confirm": False})
        dispatch.assert_not_awaited()
