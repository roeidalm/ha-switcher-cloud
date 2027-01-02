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
PANEL_BINDING = {
    "host": "10.1.2.3",
    "device_id": "ab1200",
    "device_key": "00",
    "token": TOKEN,
    "model": "0F05",
    "dmac": PANEL["dmac"],
    "mode": "local",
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


async def set_routes(hass, account, routes):
    rows = account.runtime_data.data
    hass.config_entries.async_update_entry(account, options={**account.options, "lan": routes})
    await hass.async_block_till_done()
    account.runtime_data.data = rows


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


@pytest.mark.parametrize("did,mode", [("12", "local"), ("13", "prefer_local")])
async def test_change_local_mode_with_confirmed_saved_route(hass, account, discover, did, mode):
    routes = {"12": BINDING, "13": PANEL_BINDING}
    await set_routes(hass, account, routes)
    flow = hass.config_entries.options
    picker = await start(hass, account)
    fid = picker["flow_id"]
    labels = picker["data_schema"].schema["device"].container
    assert labels["12"].startswith("◉") and labels["13"].startswith("●")
    assert fields(picker)["reuse"]["default"] is False
    assert FOUND["host"] not in str(fields(picker))
    step = await flow.async_configure(fid, {"device": did, "mode": mode, "reuse": True})
    assert step["step_id"] == "lan_reuse"
    assert set(fields(step)) == ({"mode", "confirm", "cold_start"} if did == "13" else {"mode", "confirm"})
    assert fields(step)["mode"]["default"] == mode
    assert fields(step)["confirm"]["default"] is False
    for key in ("host", "device_id"):
        assert step["description_placeholders"][key] == routes[did][key]
    assert TOKEN not in str(step) and FOUND["device_key"] not in str(
        step["description_placeholders"]
    )
    missing = await flow.async_configure(fid, {})
    assert missing["errors"] == {"confirm": "lan_permission"}
    assert TOKEN not in str(missing) and account.options["lan"] == routes
    result = await flow.async_configure(fid, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert account.options == {
        "allow_http_reports": False,
        "lan": {**routes, did: {**routes[did], "mode": mode}},
    }
    discover.assert_not_awaited()


async def test_saved_route_and_discovery_are_exclusive_but_cloud_removes(hass, account, discover):
    await set_routes(hass, account, {"12": BINDING})
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    choice = {"device": "12", "mode": "local", "reuse": True}
    result = await flow.async_configure(fid, {**choice, "discover": True})
    assert result["errors"] == {"reuse": "lan_reuse_discovery"}
    result = await flow.async_configure(fid, {**choice, "device": "13"})
    assert result["errors"] == {"reuse": "lan_cannot_reuse"}
    assert account.options["lan"] == {"12": BINDING}
    await flow.async_configure(fid, {**choice, "mode": "cloud"})
    assert "lan" not in account.options
    discover.assert_not_awaited()


@pytest.mark.parametrize(
    "mode,enabled",
    [("local", True), ("local", False), ("prefer_local", True)],
)
async def test_owner_restart_requires_saved_connection_and_explicit_local_opt_in(
    hass, account, discover, mode, enabled
):
    account.runtime_data.data["12"] = {**GUEST, "owner": True}
    await set_routes(hass, account, {"12": BINDING.copy()})
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    review = await flow.async_configure(fid, {"device": "12", "mode": mode, "reuse": True})
    assert fields(review)["cold_start"]["default"] is False
    result = await flow.async_configure(fid, {"cold_start": enabled, "confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = account.options["lan"]["12"]
    if mode == "local" and enabled:
        assert len(saved["restart_id"]) == 32
    else:
        assert "restart_id" not in saved
    discover.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"host": "127.0.0.1"},
        {"device_key": ""},
        {"model": "0317"},
        {"dmac": "02:11:22:33:44:99"},
        {"dmac": ""},
    ],
)
async def test_invalid_or_unmatched_binding_requires_new_details(hass, account, discover, change):
    if change.get("dmac") == "":
        account.runtime_data.data["12"] = {**GUEST, "dmac": ""}
    routes = {"12": {**BINDING, **change}}
    await set_routes(hass, account, routes)
    flow = hass.config_entries.options
    picker = await start(hass, account)
    assert picker["data_schema"].schema["device"].container["12"].startswith("◆")
    fid = picker["flow_id"]
    choice = {"device": "12", "mode": "local"}
    result = await flow.async_configure(fid, {**choice, "reuse": True})
    assert result["errors"] == {"reuse": "lan_cannot_reuse"}
    assert account.options["lan"] == routes
    manual = await flow.async_configure(fid, choice)
    assert manual["step_id"] == "lan_manual" and "default" not in fields(manual)["device_key"]
    discover.assert_not_awaited()
    flow.async_abort(fid)


@pytest.mark.parametrize(
    "changed",
    [
        {},
        {"12": {**GUEST, "owner": True}},
        {"12": {**GUEST, "device_type": "0317"}},
        {"12": {**GUEST, "dmac": "02:11:22:33:44:99"}},
        {"12": GUEST, "12_L1": {**GUEST, "dmac": "02:11:22:33:44:99"}},
    ],
)
async def test_reuse_rechecks_account_identity_at_confirmation(hass, account, discover, changed):
    await set_routes(hass, account, {"12": BINDING})
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    await flow.async_configure(fid, {"device": "12", "mode": "local", "reuse": True})
    account.runtime_data.data = changed
    result = await flow.async_configure(fid, {"confirm": True})
    assert result["reason"] == "lan_removed" and account.options["lan"] == {"12": BINDING}
    discover.assert_not_awaited()


@pytest.mark.parametrize("operation", ["reuse", "manual", "cloud"])
async def test_options_race_cannot_replace_or_remove_newer_route(
    hass, account, discover, operation
):
    await set_routes(hass, account, {"12": BINDING})
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    payload = {"device": "12", "mode": "cloud"}
    if operation != "cloud":
        await flow.async_configure(
            fid, {"device": "12", "mode": "local", "reuse": operation == "reuse"}
        )
        payload = {"confirm": True}
        if operation == "manual":
            payload.update(FOUND)
    changed = {"12": {**BINDING, "device_key": "f9"}}
    await set_routes(hass, account, changed)
    result = await flow.async_configure(fid, payload)
    assert result["reason"] == "stale"
    assert account.options["lan"] == changed
    discover.assert_not_awaited()


@pytest.mark.parametrize("did", ["12", "22"])
async def test_reuse_rechecks_competing_endpoint_across_accounts(hass, account, discover, did):
    await set_routes(hass, account, {"12": BINDING})
    flow = hass.config_entries.options
    fid = (await start(hass, account))["flow_id"]
    await flow.async_configure(fid, {"device": "12", "mode": "local", "reuse": True})
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_10",
        options={"lan": {did: {**PANEL_BINDING, "device_id": FOUND["device_id"].upper()}}},
    )
    other.add_to_hass(hass)
    result = await flow.async_configure(fid, {"confirm": True})
    assert result["reason"] == "lan_reuse_conflict"
    assert account.options["lan"] == {"12": BINDING}
    discover.assert_not_awaited()
