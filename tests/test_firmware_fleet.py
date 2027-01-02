"""Explicit public metadata lookup only, with simulated devices and server."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.switcher_cloud import firmware_fleet as fleet
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS


@pytest.fixture
def controller(monkeypatch):
    data = {}
    for i, code in enumerate(PRODUCTS, start=1):
        for line in range(len(PANEL_LINES.get(code, [None]))):
            data[f"{i}-{line}"] = {
                "did_int": i, "device_type": code, "dmac": f"private-address-{i}",
                "online": True, "owner": i % 2 == 0, "device_pwd": "private",
                "firmware": "0110", "control_mode": "cloud",
            }
    co = SimpleNamespace(
        client=SimpleNamespace(uid=22), lan=SimpleNamespace(cloud_available=True),
        last_update_success=True, data=data, firmware_catalog={}, async_update_listeners=Mock(),
    )
    monkeypatch.setattr(fleet, "coordinator_for", lambda _hass, _entry: co)
    monkeypatch.setattr(fleet.webapi, "get_catalog", AsyncMock(return_value={
        "version": "02.01", "hashValue": "advisory", "authCode": "private",
    }))
    return co


async def test_every_model_and_duplicate_lines(controller):
    result = await fleet.review(None, "entry", False)
    assert len(result["devices"]) == 19
    assert {r["device_type"] for r in result["devices"]} == set(PRODUCTS)
    assert result["catalog_requests"] == 0
    assert not result["installation_supported"]
    fleet.webapi.get_catalog.assert_not_awaited()
    result = await fleet.review(None, "entry", True)
    assert result["catalog_requests"] == fleet.webapi.get_catalog.await_count == 7
    assert sum(r["review"] == "newer_listed" for r in result["devices"]) == 4
    assert sum(r["image_slots"] == 2 for r in result["devices"]) == 3
    assert "private" not in str(result)
    controller.async_update_listeners.assert_called_once()
    cached = await fleet.review(None, "entry", False)
    assert cached["devices"] == result["devices"]
    assert fleet.webapi.get_catalog.await_count == 7


@pytest.mark.parametrize("change", ["version", "removed", "guest", "uid", "offline"])
async def test_late_change_aborts_entire_review(controller, change):
    async def drift(*args):
        row = next(iter(controller.data.values()))
        if change == "removed":
            controller.data.clear()
        elif change == "uid":
            controller.client.uid = 9
        elif change == "guest":
            row["owner"] = not row["owner"]
        elif change == "offline":
            controller.lan.cloud_available = False
        else:
            row["firmware"] = "0211"
        return {"version": "2.01", "hashValue": "not-saved"}

    fleet.webapi.get_catalog.side_effect = drift
    with pytest.raises(ServiceValidationError):
        await fleet.review(None, "entry", True)
    assert not controller.firmware_catalog
    controller.async_update_listeners.assert_not_called()


@pytest.mark.parametrize("secondary,expected", [
    ("3.01", "versions_differ"), (OSError(), "incomplete"), ("1.16", "no_newer_listed")
])
async def test_dual_slot_refresh_cannot_reuse_failed_image(controller, secondary, expected):
    controller.data = {
        key: v for key, v in controller.data.items() if v["device_type"] == "030B"
    }
    await fleet.review(None, "entry", True)
    fleet.webapi.get_catalog.side_effect = [
        {"version": "1.16", "hashValue": "a"},
        secondary if isinstance(secondary, OSError) else {"version": secondary, "hashValue": "b"},
    ]
    result = await fleet.review(None, "entry", True)
    assert result["devices"][0]["review"] == expected
    assert ("030B:2" in controller.firmware_catalog) == (expected != "incomplete")


async def test_advisory_size_is_slot_specific(controller):
    async def metadata(_co, _key, slot):
        return {"version": "2.01", "hashValue": "test", "size": 100 + slot}

    fleet.webapi.get_catalog.side_effect = metadata
    devices = (await fleet.review(None, "entry", True))["devices"]
    for device in devices:
        if device["image_slots"] == 2:
            assert device["primary_size_raw"] == 101 and device["secondary_size_raw"] == 102
        elif device["image_slots"] == 1:
            assert device["primary_size_raw"] == 100 and device["secondary_size_raw"] is None
        else:
            assert device["primary_size_raw"] is device["secondary_size_raw"] is None
