"""Firmware metadata only. All device and catalog replies are synthetic."""

from __future__ import annotations

import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.components.update import UpdateDeviceClass, UpdateEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.switcher_cloud import firmware as fw
from custom_components.switcher_cloud import update, webapi
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS

BASE = {"config_entry_id": "test", "did": "12"}
BOTH = {**BASE, "check_latest": True, "check_secondary": True}


def _row(code="01A7"):
    device = {
        "DeviceType": code,
        "DID": 12,
        "FirmwareVersion": "0110",
        "OnlineStatus": 1,
        "UserType": 2,
    }
    if code in PANEL_LINES:
        device.update(LineNo=len(PANEL_LINES[code]), LineType=PANEL_LINES[code][-1])
    st = SwitcherClient.device_state(device)
    st["device_pwd"] = "private"
    return st


@pytest.fixture
def coordinator(hass):
    co = SimpleNamespace(
        hass=hass,
        data={"12": _row()},
        _stopped=False,
        last_update_success=True,
        firmware_catalog={},
        async_update_listeners=Mock(),
        async_add_listener=Mock(),
        client=Mock(uid=42),
    )
    co.require_device = lambda key: SwitcherCloudCoordinator.require_device(co, key)
    return co


@pytest.fixture
def catalog(monkeypatch):
    get = AsyncMock(return_value={"version": "01.20", "hashValue": "test", "authCode": "sensitive"})
    monkeypatch.setattr(webapi, "get_catalog", get)
    return get


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0101", "1.01"),
        ("012A", "1.42"),
        ("0b64", "11.100"),
        ("12.05", "12.05"),
        ("1.02.03", "1.02.03"),
        ("0000", None),
        ("ffff", None),
        (" 0100 ", None),
        ("1.00\0", None),
        ("abcd.example", None),
        (None, None),
        ([], None),
        (1234, None),
    ],
)
def test_version(raw, expected):
    assert fw.display_version(raw) == expected


@pytest.mark.parametrize("code", PRODUCTS)
async def test_all_models_and_shared_lines(coordinator, catalog, code):
    st = _row(code)
    key = f"12_L{st['line_no']}" if st["line_no"] else "12"
    coordinator.data = {key: st}
    result = await fw._inspect(coordinator, fw.SCHEMA(BASE))
    assert result["device_type"] == code
    assert result["installed_version"] == "1.16"
    assert result["update_available"] is None
    assert result["cloud_install_supported"] is False
    assert result["publication_date_status"] == "not_requested"
    assert result["secondary_version"] is result["catalog_consistent"] is None
    assert result["secondary_status"] == (
        "not_requested" if code in ("01A7", "01A8", "030B") else "unsupported"
    )
    if code not in fw.CATALOG:
        result = await fw._inspect(coordinator, fw.SCHEMA(BOTH))
        assert result["catalog_status"] == result["secondary_status"] == "unsupported"
    assert "private" not in repr(result)
    assert not coordinator.client.mock_calls
    catalog.assert_not_called()


@pytest.mark.parametrize(
    ("code", "firm_key", "firm_type"),
    [
        ("01A1", "S201_2.5", 0),
        ("01A7", "S202_2.5", 1),
        ("01A8", "S203_2.5", 1),
        ("030B", "S204_2.5", 1),
    ],
)
async def test_update_platform(coordinator, catalog, code, firm_key, firm_type):
    coordinator.data["12"] = _row(code)
    coordinator.data["13"] = {**_row("0321"), "did_int": 13}
    entry = Mock(runtime_data=coordinator)
    add = Mock()
    await update.async_setup_entry(coordinator.hass, entry, add)
    (entity,) = add.call_args.args[0]
    assert entity.device_class == UpdateDeviceClass.FIRMWARE
    assert not entity.supported_features & UpdateEntityFeature.INSTALL
    assert entity.state is None and entity.installed_version == "1.16"
    assert entity.device_info["sw_version"] == "1.16"
    assert entity.available
    catalog.assert_not_called()
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "check_latest": True}))
    assert result["catalog_status"] == "checked" and result["update_available"]
    assert result["catalog_authenticated"] is False
    assert "sensitive" not in repr(result)
    assert "sensitive" not in repr(coordinator.firmware_catalog)
    catalog.assert_awaited_once_with(coordinator, firm_key, firm_type)
    assert entity.state == "on" and entity.latest_version == "1.20"
    assert entity.version_is_newer("1.100", "1.20")
    assert not entity.version_is_newer("1.02", "1.2")
    coordinator.data["12"]["firmware"] = "0114"
    assert entity.state == "off"
    result = await fw._inspect(coordinator, fw.SCHEMA(BASE))
    assert result["catalog_status"] == "cached" and result["update_available"] is False
    catalog.assert_awaited_once()
    coordinator.firmware_catalog[code] = ("1.20", time.monotonic() - fw.CATALOG_TTL)
    assert entity.state is None and entity.latest_version is None
    coordinator.data.clear()
    assert not entity.available


@pytest.mark.parametrize(
    ("code", "key"), [("01A7", "S202_2.5"), ("01A8", "S203_2.5"), ("030B", "S204_2.5")]
)
async def test_secondary_opt_in_and_independent_cache(coordinator, catalog, code, key):
    coordinator.data["12"] = _row(code)
    assert fw.SCHEMA(BASE)["check_secondary"] is False
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "check_secondary": True}))
    assert result["catalog_status"] == result["secondary_status"] == "not_requested"
    catalog.assert_not_called()
    catalog.side_effect = [
        {"version": "01.20", "hashValue": "discard"},
        {"version": "1.020", "hashValue": "discard", "authCode": "discard"},
        {"version": "1.16", "hashValue": "discard"},
    ]
    result = await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    assert catalog.await_args_list == [call(coordinator, key, 1), call(coordinator, key, 2)]
    assert result["catalog_status"] == result["secondary_status"] == "checked"
    assert result["latest_version"] == "1.20" and result["secondary_version"] == "1.020"
    assert result["catalog_consistent"] is True and result["update_available"] is True
    assert "discard" not in repr(result) + repr(coordinator.firmware_catalog)
    coordinator.async_update_listeners.assert_called_once()
    cached = await fw._inspect(coordinator, fw.SCHEMA(BASE))
    assert cached["catalog_status"] == cached["secondary_status"] == "cached"
    assert cached["catalog_consistent"] is True and catalog.await_count == 2
    primary = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "check_latest": True}))
    assert catalog.await_count == 3
    catalog.assert_awaited_with(coordinator, key, 1)
    assert primary["catalog_status"] == "checked" and primary["secondary_status"] == "cached"
    assert primary["catalog_consistent"] is False and primary["update_available"] is False
    coordinator.firmware_catalog[f"{code}:2"] = ("1.020", time.monotonic() - fw.CATALOG_TTL)
    expired = await fw._inspect(coordinator, fw.SCHEMA(BASE))
    assert expired["catalog_status"] == "cached" and expired["secondary_status"] == "not_requested"
    assert expired["secondary_version"] is expired["catalog_consistent"] is None
    assert not coordinator.client.mock_calls and catalog.await_count == 3


async def test_single_image_never_requests_secondary(coordinator, catalog):
    coordinator.data["12"] = _row("01A1")
    result = await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    catalog.assert_awaited_once_with(coordinator, "S201_2.5", 0)
    assert result["secondary_status"] == "unsupported"
    assert result["secondary_version"] is result["catalog_consistent"] is None


@pytest.mark.parametrize("failed", [0, 1])
@pytest.mark.parametrize("error", [OSError(), {"version": "1.2"}, {"hashValue": "private"}])
async def test_catalog_errors_are_independent(coordinator, catalog, failed, error):
    await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    records = [{"version": "1.11", "hashValue": "discard"}] * 2
    records[failed] = error
    catalog.side_effect = records
    result = await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    assert result["catalog_status"] == ("failed" if failed == 0 else "checked")
    assert result["secondary_status"] == ("failed" if failed == 1 else "checked")
    assert result["catalog_consistent"] is None and result["catalog_authenticated"] is False
    assert result["update_available"] is (None if failed == 0 else False)
    assert result["latest_version"] == (None if failed == 0 else "1.11")
    assert result["secondary_version"] == (None if failed == 1 else "1.11")
    assert len(coordinator.firmware_catalog) == 1
    assert "1.20" not in repr(coordinator.firmware_catalog)


@pytest.mark.parametrize("change", ["uid", "client", "firmware", "dmac", "owner"])
@pytest.mark.parametrize("slot", [1, 2])
async def test_identity_change_invalidates_whole_request(coordinator, catalog, change, slot):
    async def changed(co, _key, requested):
        if requested == slot:
            if change == "uid":
                co.client.uid += 1
            elif change == "client":
                co.client = Mock(uid=co.client.uid)
            else:
                co.data["12"][change] = "changed"
        return {"version": "2.42", "hashValue": "test"}

    catalog.side_effect = changed
    with pytest.raises(ServiceValidationError):
        await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    assert catalog.await_count == slot
    assert not coordinator.firmware_catalog
    coordinator.async_update_listeners.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"version": "2.01"},
        {"version": "http://invalid.example", "hashValue": "test"},
        {"version": 2.01, "hashValue": "test"},
        {"version": "0.00", "hashValue": "test"},
        {"version": "2.01", "hashValue": ""},
        {"version": "2.01", "hashValue": []},
    ],
)
async def test_catalog_failure_clears_old_metadata(coordinator, catalog, response):
    coordinator.firmware_catalog["01A7"] = ("1.15", time.monotonic())
    catalog.return_value = response
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "check_latest": True}))
    assert result["catalog_status"] == "failed" and result["update_available"] is None
    assert not coordinator.firmware_catalog
    coordinator.async_update_listeners.assert_called_once()


async def test_date_parameter(coordinator, catalog):
    client = coordinator.client
    client.pwd_block.return_value = bytes(32)
    client.read_params.return_value = {0x0113: b"2025-03-09\x00\x00"}
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "read_publication_date": True}))
    client.pwd_block.assert_called_once_with("private")
    client.read_params.assert_called_once_with(
        struct.pack("<II32xHH", 12, 42, 1, 0x113), relation_did=12
    )
    catalog.assert_not_called()
    assert result["publication_date"] == "2025-03-09"
    assert result["publication_date_status"] == "reported"


def test_date_parameter_carries_device_relation():
    client = SwitcherClient("test", "test")
    client.pwd_block = Mock(return_value=bytes(32))
    client._read_push = Mock(return_value=struct.pack("<HHH", 1, 0x113, 8) + b"20250101")
    assert fw._publication_date(client, _row()) == "20250101"
    assert client._read_push.call_args.args[0] == 0x0E02
    assert client._read_push.call_args.kwargs == {"relation_id": struct.pack("<I2x", 12)}


@pytest.mark.parametrize(
    "bad",
    [b"\xff", b"secret", b"", b"date\0content", b"1" * 90, b"20250231", b"2026-01-01 26:00", None],
)
async def test_untrusted_date(coordinator, bad):
    coordinator.client.pwd_block.return_value = bytes(32)
    coordinator.client.read_params.return_value = {fw.PUBLICATION_DATE: bad}
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "read_publication_date": True}))
    assert result["publication_date"] is None
    assert result["publication_date_status"] == "unavailable"


async def test_missed_reply_retains_installed_version(coordinator, catalog):
    coordinator.client.pwd_block.return_value = bytes(32)
    coordinator.client.read_params.side_effect = SwitcherApiError("no reply")
    catalog.side_effect = SwitcherApiError("catalog offline")
    result = await fw._inspect(
        coordinator, fw.SCHEMA({**BASE, "read_publication_date": True, "check_latest": True})
    )
    assert result["installed_version"] == "1.16"
    assert result["catalog_status"] == result["publication_date_status"] == "failed"
    assert result["latest_version"] is None and result["update_available"] is None


async def test_stale_selection_and_auth(coordinator, catalog):
    params = fw.SCHEMA({**BASE, "check_latest": True})
    catalog.side_effect = SwitcherAuthError("expired")
    with pytest.raises(SwitcherAuthError):
        await fw._inspect(coordinator, params)

    async def changed(*_):
        coordinator.data["12"] = _row("01A1")
        return {"version": "2.42", "hashValue": "test"}

    catalog.side_effect = changed
    with pytest.raises(ServiceValidationError):
        await fw._inspect(coordinator, params)
    assert not coordinator.firmware_catalog
    coordinator.data["12"]["online"] = False
    with pytest.raises(HomeAssistantError):
        await fw._inspect(coordinator, params)
    coordinator.data.clear()
    with pytest.raises(ServiceValidationError):
        await fw._inspect(coordinator, params)
    assert catalog.await_count == 2


@pytest.mark.parametrize(
    "fields",
    [
        {"did": True},
        {"did": 0},
        {"did": 2**32},
        {"url": "example"},
        {"check_latest": "false"},
        {"check_secondary": "true"},
        {"check_secondary": 1},
        {"install": True},
    ],
)
def test_reject_unexpected_fields(fields):
    with pytest.raises(vol.Invalid):
        fw.SCHEMA({**BASE, **fields})


async def test_real_ha_entry_and_action(hass, enable_custom_integrations, catalog, monkeypatch):
    """Exercise HA setup, dynamic discovery, on-demand refresh and unload."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.switcher_cloud.const import DOMAIN

    entry = MockConfigEntry(
        domain=DOMAIN, data={"account": "example@invalid.test", "password": "unused"}
    )
    entry.add_to_hass(hass)
    monkeypatch.setattr(SwitcherClient, "poll", Mock(return_value={}))
    monkeypatch.setattr(SwitcherClient, "start_listener", Mock())
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await hass.async_block_till_done()
        assert not hass.states.async_all("update")
        entry.runtime_data.async_set_updated_data({"12": _row()})
        await hass.async_block_till_done()
        (state,) = hass.states.async_all("update")
        assert state.state == "unknown"
        assert state.attributes["installed_version"] == "1.16"
        assert not state.attributes["supported_features"] & UpdateEntityFeature.INSTALL
        result = await hass.services.async_call(
            DOMAIN,
            "firmware_info",
            {**BOTH, "config_entry_id": entry.entry_id},
            blocking=True,
            return_response=True,
        )
        await hass.async_block_till_done()
        assert result["update_available"]
        assert result["catalog_consistent"] is True and result["secondary_status"] == "checked"
        assert hass.states.get(state.entity_id).state == "on"
        assert "sensitive" not in repr(hass.states.get(state.entity_id).attributes)
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert all(s.state == "unavailable" for s in hass.states.async_all("update"))


async def test_public_catalog_only_allows_known_pairs(coordinator, monkeypatch):
    request = AsyncMock(
        return_value={"version": "03.21", "hashValue": "test", "authCode": "private"}
    )
    monkeypatch.setattr(webapi, "_request", request)
    for key, slot in [("S201_2.5", 2), ("S202_2.5", 3), ("unknown", 1), ("S202_2.5", True)]:
        with pytest.raises(SwitcherApiError):
            await webapi.get_catalog(coordinator, key, slot)
    request.assert_not_awaited()
    result = await fw._inspect(coordinator, fw.SCHEMA({**BASE, "check_latest": True}))
    assert result["latest_version"] == "3.21"
    request.assert_awaited_once_with(
        coordinator.hass,
        "GET",
        "http://appapi.switcher.co.il/Switcher/rest/getFirmwareVersion",
        16384,
        params={"version": "0", "firmKey": "S202_2.5", "firmType": "1", "Status": "1"},
    )
    assert "private" not in repr(result)
    assert "private" not in repr(request.await_args)


@pytest.mark.parametrize("value,expected", [
    ("003000", 3000), (4096, 4096), (0, None), (True, None), (1.0, None),
    (1 << 32, None), ("1e6", None), ("private", None), ("1" * 1000, None),
])
async def test_catalog_size_is_transient_and_bounded(coordinator, catalog, value, expected):
    catalog.return_value["size"] = value
    result = await fw._inspect(coordinator, fw.SCHEMA(BOTH))
    assert result["primary_size_raw"] == result["secondary_size_raw"] == expected
    cached = await fw._inspect(coordinator, fw.SCHEMA(BASE))
    assert cached["primary_size_raw"] is cached["secondary_size_raw"] is None
