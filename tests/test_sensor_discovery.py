"""Late and intermittent cloud readings with an isolated HA registry and Recorder."""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.switcher_cloud import sensor
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

ROW = {
    "name": "Kitchen",
    "did": "42",
    "did_int": 42,
    "device_type": "0321",
    "family": "on_wall",
    "timed": True,
    "on": False,
    "online": True,
    "remaining": 0,
}


@pytest.fixture
async def account(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_7",
        data={"account": "guest@example.test", "password": "unused"},
    )
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={"42": ROW}),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request") as request,
        patch.object(SwitcherClient, "get_devices") as get_devices,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        request.assert_not_called()
        get_devices.assert_not_called()


def sensors(hass, account):
    return {
        item.unique_id.removeprefix(f"{DOMAIN}_"): item.entity_id
        for item in er.async_entries_for_config_entry(er.async_get(hass), account.entry_id)
        if item.domain == "sensor"
    }


async def test_late_readings_registered_once_and_used_by_recorder(recorder_mock, hass, account):
    """A timer is known at setup. Metering and elapsed time arrive on later polls."""
    co = account.runtime_data
    assert set(sensors(hass, account)) == {"42_time_remaining"}
    reading = {**ROW, "power_raw": 0, "secs_on": 0}
    with (
        patch.object(sensor, "SwitcherCloudSensor", wraps=sensor.SwitcherCloudSensor) as meter,
        patch.object(sensor, "SwitcherCloudTicker", wraps=sensor.SwitcherCloudTicker) as timer,
    ):
        # Two updates before async_add_entities completes must enqueue one set.
        co.async_set_updated_data({"42": reading})
        co.async_set_updated_data({"42": reading})
        await hass.async_block_till_done()
        ids = sensors(hass, account)
        assert set(ids) == {"42_time_remaining", "42_time_on", "42_power", "42_current"}
        assert float(hass.states.get(ids["42_power"]).state) == 0
        co.async_set_updated_data({"42": ROW})
        await hass.async_block_till_done()
        assert hass.states.get(ids["42_power"]).state == "unknown"
        complete = {**reading, "on": True, "power_raw": 2200, "energy_kwh": 1.25}
        co.async_set_updated_data({"42": complete})
        await hass.async_block_till_done()
        co.async_set_updated_data({"42": complete})
        await hass.async_block_till_done()
        assert meter.call_count == 3
        assert timer.call_count == 1
    assert set(sensors(hass, account)) == set(ids) | {"42_energy"}
    assert float(hass.states.get(ids["42_power"]).state) == 2200
    assert float(hass.states.get(ids["42_current"]).state) == 10
    await async_wait_recording_done(hass)
    params = {"config_entry_id": account.entry_id, "did": "42", "source": "home_assistant"}
    cost = await hass.services.async_call(
        DOMAIN,
        "get_cost_report",
        {**params, "tariff_ils_per_kwh": 0.6},
        blocking=True,
        return_response=True,
    )
    assert cost["entity_id"] == ids["42_power"]
    assert cost["estimated_kwh"] is not None
    history = await hass.services.async_call(
        DOMAIN, "get_history", params, blocking=True, return_response=True
    )
    assert [record["state"] for record in history["records"]][:2] == ["on", "off"]


async def test_device_added_without_readings_is_rechecked(hass, account):
    co = account.runtime_data
    breeze = {"did": "5", "did_int": 5, "family": "aircon", "device_type": "0E01"}
    unknown = {"did": "6", "did_int": 6, "family": "unknown", "device_type": "FFFF"}
    data = {"42": ROW, "5": breeze, "6": unknown}
    with patch.object(
        sensor, "SwitcherCloudUnsupportedModel", wraps=sensor.SwitcherCloudUnsupportedModel
    ) as diagnostic:
        co.async_set_updated_data(data)
        await hass.async_block_till_done()
        assert set(sensors(hass, account)) == {"42_time_remaining", "6_unsupported_model"}
        co.async_set_updated_data({**data, "5": {**breeze, "temperature": 21.5}})
        await hass.async_block_till_done()
        temp = sensors(hass, account)["5_temperature"]
        co.async_set_updated_data({})
        await hass.async_block_till_done()
        assert hass.states.get(temp).state == "unavailable"
        co.async_set_updated_data({**data, "5": {**breeze, "temperature": 22.5}})
        await hass.async_block_till_done()
        assert float(hass.states.get(temp).state) == 22.5
        assert diagnostic.call_count == 1
