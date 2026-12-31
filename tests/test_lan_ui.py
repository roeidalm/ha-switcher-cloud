"""Exercise LAN settings with simulated inventory, credentials and discovery."""

from __future__ import annotations

import base64
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
import voluptuous_serialize
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_validation as cv
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.lan_config import valid_config, valid_host

GUEST = {
    "did_int": 12,
    "name": "Guest",
    "device_type": "030b",
    "family": "plug",
    "owner": False,
    "dmac": "02:11:22:33:44:55",
}
PANEL = {
    "did_int": 13,
    "name": "Panel",
    "device_type": "0F05",
    "family": "mix",
    "line_no": 1,
    "line_type": 3,
    "owner": True,
    "dmac": "02:11:22:33:44:66",
}
FOUND = {"host": "192.168.12.56", "device_id": "1b2c3d", "device_key": "fa"}
TOKEN = base64.b64encode(bytes(32)).decode()
BINDING = {
    **FOUND,
    "model": "030B",
    "dmac": GUEST["dmac"],
    "mode": "prefer_local",
    "token": None,
}


@pytest.fixture
async def account(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_9",
        data={"account": "guest@example.test", "password": "unused"},
        options={"allow_http_reports": False},
    )
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request") as request,
        patch("custom_components.switcher_cloud.lan.SwitcherApi") as lan,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data.data = {
            "12": GUEST,
            "13_L1": PANEL,
            "13_L2": {**PANEL, "line_no": 2},
            "14": {"did_int": 14, "device_type": "FFFF", "family": "unknown"},
        }
        yield entry
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
        request.assert_not_called()
        lan.assert_not_called()


@pytest.fixture
def discover():
    with patch("custom_components.switcher_cloud.lan_ui.discover", return_value=FOUND) as mock:
        yield mock


async def start(hass, account):
    flow = hass.config_entries.options
    menu = await flow.async_init(account.entry_id)
    assert "lan" in menu["menu_options"]
    return await flow.async_configure(menu["flow_id"], {"next_step_id": "lan"})


def fields(step):
    schema = voluptuous_serialize.convert(
        step["data_schema"], custom_serializer=cv.custom_serializer
    )
    return {field["name"]: field for field in schema}


@pytest.mark.parametrize(
    "host",
    [
        None,
        0,
        "",
        "http://10.1.1.2",
        "192.168.1.2:10000",
        "host.local",
        "10.01.02.03",
        "127.0.0.1",
        "169.254.169.254",
        "172.15.255.1",
        "172.32.0.1",
        "192.0.2.3",
        "224.0.0.1",
        "100.64.0.1",
        "192.168.1.0",
        "10.0.0.255",
        "::1",
        "::ffff:10.1.2.3",
    ],
)
def test_invalid_destinations_cannot_be_loaded(host):
    assert not valid_host(host)
    assert not valid_config({**BINDING, "host": host})


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": "ffff"},
        {"device_id": "123"},
        {"device_key": 0},
        {"mode": "cloud"},
        {"model": "0F05", "device_key": "00"},
        {"token": TOKEN},
        {"dmac": None},
    ],
)
def test_invalid_saved_binding(overrides):
    assert not valid_config({**BINDING, **overrides})


async def test_guest_manual_setup_requires_permission_and_cloud_reset_after_removal(
    hass, account, discover
):
    flow = hass.config_entries.options
    picker = await start(hass, account)
    fid = picker["flow_id"]
    assert set(picker["data_schema"].schema["device"].container) == {"12", "13"}
    manual = await flow.async_configure(fid, {"device": "12", "mode": "prefer_local"})
    assert manual["step_id"] == "lan_manual"
    controls = fields(manual)
    assert "token" not in controls and "default" not in controls["device_key"]
    assert controls["device_key"]["selector"]["text"]["type"] == "password"
    invalid = await flow.async_configure(
        fid, {"host": "localhost", "device_id": "0", "device_key": "x"}
    )
    assert set(invalid["errors"]) == {"host", "device_id", "device_key", "confirm"}
    missing = await flow.async_configure(fid, FOUND)
    assert missing["errors"] == {"confirm": "lan_permission"}
    assert "lan" not in account.options
    result = await flow.async_configure(fid, {**FOUND, "device_id": "1B2C3D", "confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert account.options == {"allow_http_reports": False, "lan": {"12": BINDING}}
    assert valid_config(account.options["lan"]["12"])
    await hass.async_block_till_done()
    account.runtime_data.data = {}
    picker = await start(hass, account)
    assert FOUND["device_id"] not in str(fields(picker))
    await flow.async_configure(
        picker["flow_id"], {"device": "12", "mode": "cloud", "discover": True}
    )
    assert account.options == {"allow_http_reports": False}
    discover.assert_not_awaited()


async def test_discovery_requires_consent_and_never_displays_key(hass, account, discover):
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    discover.assert_not_awaited()
    detected = await flow.async_configure(fid, {"device": "12", "mode": "local", "discover": True})
    discover.assert_awaited_once_with(hass, GUEST)
    assert detected["step_id"] == "lan_detected"
    controls = fields(detected)
    assert set(controls) == {"target", "confirm"}
    assert FOUND["host"] in str(controls["target"]) and FOUND["device_id"] in str(
        controls["target"]
    )
    assert FOUND["device_key"] not in str(controls["target"]["options"])
    assert "lan" not in account.options
    await flow.async_configure(fid, {"target": "detected", "confirm": True})
    assert account.options["lan"]["12"] == {**BINDING, "mode": "local"}


@pytest.mark.parametrize("match", [True, False])
async def test_panel_one_binding_and_masked_token_even_after_miss(hass, account, discover, match):
    flow = hass.config_entries.options
    discover.return_value = FOUND if match else None
    fid = (await start(hass, account))["flow_id"]
    step = await flow.async_configure(fid, {"device": "13", "mode": "local", "discover": True})
    if not match:
        assert step["errors"]["base"] == "lan_not_found"
    controls = fields(step)
    assert "device_key" not in controls and "default" not in controls["token"]
    assert controls["token"]["selector"]["text"]["type"] == "password"
    endpoint = {"target": "detected"} if match else {"host": "172.31.0.2", "device_id": "abcd12"}
    result = await flow.async_configure(fid, {**endpoint, "confirm": True, "token": "private!"})
    assert result["errors"] == {"token": "lan_token"}
    assert "private!" not in str(result) and "lan" not in account.options
    await flow.async_configure(fid, {**endpoint, "confirm": True, "token": TOKEN})
    assert set(account.options["lan"]) == {"13"}
    binding = account.options["lan"]["13"]
    assert binding["token"] == TOKEN and binding["device_key"] == "00" and valid_config(binding)
    await hass.async_block_till_done()
    account.runtime_data.data = {"13_L1": PANEL}
    next_form = (await start(hass, account))["flow_id"]
    edit = await flow.async_configure(next_form, {"device": "13", "mode": "prefer_local"})
    assert TOKEN not in str(fields(edit)) and "default" not in fields(edit)["token"]
    flow.async_abort(next_form)


@pytest.mark.parametrize("collision", [{"host": FOUND["host"]}, {"device_id": "1B2C3D"}])
async def test_address_and_local_id_are_unique_across_accounts(hass, account, discover, collision):
    other = MockConfigEntry(
        domain=DOMAIN, unique_id="switcher_10", options={"lan": {"22": BINDING}}
    )
    other.add_to_hass(hass)
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    await flow.async_configure(fid, {"device": "12", "mode": "local"})
    step = await flow.async_configure(
        fid,
        {
            "host": "10.0.0.5",
            "device_id": "33be01",
            "device_key": "ac",
            "confirm": True,
            **collision,
        },
    )
    assert step["errors"] == {"base": "lan_conflict"} and "lan" not in account.options
    discover.assert_not_awaited()
    flow.async_abort(fid)


async def test_change_of_physical_device_before_confirmation_aborts(hass, account, discover):
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    await flow.async_configure(fid, {"device": "12", "mode": "local"})
    account.runtime_data.data = {"12": {**GUEST, "dmac": "02:11:22:33:44:99"}}
    result = await flow.async_configure(fid, {**FOUND, "confirm": True})
    assert result["reason"] == "lan_removed" and "lan" not in account.options
    discover.assert_not_awaited()
