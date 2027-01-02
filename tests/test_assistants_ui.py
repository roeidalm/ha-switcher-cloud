"""Voice exposure uses HA's registry only, with one explicit target per change."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.components.homeassistant import exposed_entities as exposure
from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

ASSISTANTS = ("conversation", "cloud.google_assistant", "cloud.alexa")


@pytest.fixture
async def voice(hass, enable_custom_integrations):
    """Create a real HA options flow, backed entirely by synthetic registry rows."""
    if DATA_EXPOSED_ENTITIES not in hass.data:
        manager = exposure.ExposedEntities(hass)
        hass.data[DATA_EXPOSED_ENTITIES] = manager
        await manager.async_initialize()
    entry = MockConfigEntry(domain=DOMAIN, data={"account": "test@example.invalid", "password": "fake"})
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request", side_effect=AssertionError("vendor call")) as request,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        co = entry.runtime_data
        registry = er.async_get(hass)

        def add(did, code, domain, suffix, line=0, kind=0):
            st = SwitcherClient.device_state({
                "DID": did, "DeviceType": code, "LineNo": line, "LineType": kind,
                "UserType": 1, "OnlineStatus": 1, "DMAC": f"unit{did}",
            })
            key = f"{did}_L{line}" if line else str(did)
            co.data[key] = st
            uid = f"{DOMAIN}_{key}_{suffix}"
            item = registry.async_get_or_create(domain, DOMAIN, uid, config_entry=entry)
            hass.states.async_set(item.entity_id, "off")
            return item.entity_id

        target = add(42, "01A8", "switch", "power")
        other = add(43, "0F01", "cover", "cover", 3, 12)
        flow = hass.config_entries.options
        fid = (await flow.async_init(entry.entry_id))["flow_id"]

        async def submit(**data):
            return await flow.async_configure(fid, data)

        async def review(assistant="cloud.alexa"):
            first = await submit(next_step_id="assistants")
            assert first["step_id"] == "assistants"
            result = await submit(device="42", assistant=assistant)
            assert result["step_id"] == "assistant_review"
            assert result["description_placeholders"]["entity"] == target
            return result

        yield SimpleNamespace(
            co=co, item=target, other=other, submit=submit, review=review,
            entry=entry, registry=registry, add=add, fid=fid
        )
        if any(step["flow_id"] == fid for step in flow.async_progress()):
            flow.async_abort(fid)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        request.assert_not_called()


async def test_review_does_not_save_exposure_defaults(hass, voice):
    before = {e: exposure.async_get_entity_settings(hass, e) for e in (voice.item, voice.other)}
    await voice.review()
    assert {e: exposure.async_get_entity_settings(hass, e) for e in before} == before
    result = await voice.submit(expose=True, confirm=False)
    assert result["reason"] == "cancelled"
    assert {e: exposure.async_get_entity_settings(hass, e) for e in before} == before


@pytest.mark.parametrize("assistant", ASSISTANTS)
@pytest.mark.parametrize("desired", [False, True])
async def test_exact_target_only(hass, voice, assistant, desired):
    for entity in (voice.item, voice.other):
        for kind in ASSISTANTS:
            exposure.async_expose_entity(hass, kind, entity, not desired)
    await voice.review(assistant)
    result = await voice.submit(expose=desired, confirm=True)
    assert result["reason"] == "assistant_saved"
    for entity in (voice.item, voice.other):
        for kind in ASSISTANTS:
            expected = desired if (entity, kind) == (voice.item, assistant) else not desired
            assert exposure.async_should_expose(hass, kind, entity) is expected


@pytest.mark.parametrize("case", ["changed_role", "changed_mac", "changed_entity", "renamed",
                                  "disabled", "circuit", "changed_exposure", "different_model"])
async def test_recheck_after_review(hass, voice, case):
    await voice.review()
    st = voice.co.data["42"]
    if case == "changed_role":
        st["owner"] = False
    elif case == "changed_mac":
        st["dmac"] = "different"
    elif case == "changed_entity":
        voice.registry.async_remove(voice.item)
        voice.add(42, "01A8", "switch", "power")
    elif case == "renamed":
        voice.registry.async_update_entity(voice.item, new_entity_id="switch.other")
    elif case == "disabled":
        voice.registry.async_update_entity(voice.item, disabled_by=er.RegistryEntryDisabler.USER)
    elif case == "circuit":
        st["line_no"] = 4
    elif case == "changed_exposure":
        exposure.async_expose_entity(hass, "cloud.alexa", voice.item, True)
    elif case == "different_model":
        st["device_type"] = "01A7"
    with patch.object(exposure, "async_expose_entity") as write:
        result = await voice.submit(expose=True, confirm=True)
        assert result["reason"] == "stale"
        write.assert_not_called()


@pytest.mark.parametrize("case", ["offline", "failed_refresh", "cloud_outage"])
@pytest.mark.parametrize("desired", [True, False])
async def test_unavailable_can_still_hide(hass, voice, case, desired):
    exposure.async_expose_entity(hass, "cloud.alexa", voice.item, not desired)
    await voice.review()
    if case == "offline":
        voice.co.data["42"]["online"] = False
    elif case == "failed_refresh":
        voice.co.last_update_success = False
    else:
        voice.co.lan.cloud_available = False
    result = await voice.submit(expose=desired, confirm=True)
    assert result["reason"] == ("unavailable" if desired else "assistant_saved")
    assert not exposure.async_should_expose(hass, "cloud.alexa", voice.item)


async def test_no_update_requested(hass, voice):
    exposure.async_expose_entity(hass, "cloud.alexa", voice.item, False)
    await voice.review()
    with patch.object(exposure, "async_expose_entity") as write:
        result = await voice.submit(expose=False, confirm=True)
        assert result["reason"] == "cancelled"
        write.assert_not_called()


async def test_voice_readback_mismatch(hass, voice):
    exposure.async_expose_entity(hass, "cloud.alexa", voice.item, False)
    await voice.review()
    with patch.object(exposure, "async_expose_entity") as write:
        result = await voice.submit(expose=True, confirm=True)
        assert result["reason"] == "assistant_check"
        write.assert_called_once_with(hass, "cloud.alexa", voice.item, True)


async def test_invalid_targets_excluded(hass, voice):
    voice.co.data["42"]["family"] = "unknown"
    voice.co.data["43_L3"]["line_type"] = 3
    result = await voice.submit(next_step_id="assistants")
    assert result["reason"] == "assistant_none"


@pytest.mark.parametrize("selected", ["44", "44:heater"])
async def test_water_heater_and_switch_are_independent(hass, voice, selected):
    primary = voice.add(44, "030B", "switch", "power")
    heater = voice.add(44, "030B", "water_heater", "heater")
    await voice.submit(next_step_id="assistants")
    review = await voice.submit(device=selected, assistant="conversation")
    target, other = (primary, heater) if selected == "44" else (heater, primary)
    assert review["description_placeholders"]["entity"] == target
    result = await voice.submit(expose=True, confirm=True)
    assert result["reason"] == "assistant_saved"
    assert exposure.async_get_entity_settings(hass, target)["conversation"]["should_expose"]
    assert "conversation" not in exposure.async_get_entity_settings(hass, other)


async def test_conversation_explicit_hide_overrides_inherited_default(hass, voice):
    await voice.review("conversation")
    result = await voice.submit(expose=False, confirm=True)
    assert result["reason"] == "assistant_saved"
    assert exposure.async_get_entity_settings(hass, voice.item)["conversation"]["should_expose"] is False


async def test_different_account_rejected(hass, voice):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    voice.registry.async_remove(voice.item)
    voice.registry.async_get_or_create("switch", DOMAIN, f"{DOMAIN}_42_power", config_entry=entry)
    voice.co.data.pop("43_L3")
    result = await voice.submit(next_step_id="assistants")
    assert result["reason"] == "assistant_none"


@pytest.mark.parametrize("code,domain,suffix,line,kind", [
    ("0F09", "light", "light", 4, 3), ("0F01", "cover", "cover", 3, 12),
    ("0E01", "climate", "climate", 0, 0), ("0C02", "cover", "cover", 0, 0),
    ("031F", "switch", "power", 0, 0),
])
async def test_carplay_primary_entities(hass, voice, code, domain, suffix, line, kind):
    entity = voice.add(51, code, domain, suffix, line, kind)
    await voice.submit(next_step_id="assistants")
    key = f"51_L{line}" if line else "51"
    selected = await voice.submit(device=key, assistant="cloud.google_assistant")
    assert selected["description_placeholders"]["entity"] == entity
    result = await voice.submit(expose=True, confirm=True)
    assert result["reason"] == "assistant_saved"
    assert exposure.async_get_entity_settings(hass, entity)["cloud.google_assistant"]["should_expose"]


async def test_no_false_success_for_inherited_assist_default(hass, voice):
    await voice.review("conversation")
    with patch.object(exposure, "async_expose_entity") as silent_noop:
        result = await voice.submit(expose=True, confirm=True)
        assert result["reason"] == "assistant_check"
        silent_noop.assert_called_once_with(hass, "conversation", voice.item, True)
    assert "conversation" not in exposure.async_get_entity_settings(hass, voice.item)
