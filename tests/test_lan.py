"""Route synthetic account data and control requests between two mocked transports."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan
from custom_components.switcher_cloud.api import SwitcherAuthError, SwitcherConnectionError
from custom_components.switcher_cloud.const import CONF_ACCOUNT, CONF_PASSWORD, DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator
from custom_components.switcher_cloud.diagnostics import async_get_config_entry_diagnostics
from custom_components.switcher_cloud.switch import SwitcherCloudSwitch

ROW = {
    "family": "plug", "device_type": "030B", "did_int": 18, "did": 18, "dmac": "02000000000f",
    "device_pwd": "fake password", "online": True, "timed": True, "boiler": True, "owner": False,
    "on": False, "power_raw": 0, "remaining": 0, "secs_on": 0,
}
CFG = {
    "mode": "prefer_local", "host": "192.168.99.40", "device_id": "fabcbc", "device_key": "03",
    "token": None, "model": ROW["device_type"], "dmac": ROW["dmac"],
}
OFF = {"on": False, "power_raw": 0, "remaining": 0, "secs_on": 0}
ON = {"on": True, "power_raw": 1550, "remaining": 600, "secs_on": 1}


@pytest.fixture
def pair(hass, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_ACCOUNT: "sample@example.invalid", CONF_PASSWORD: "fake"},
        options={"lan": {"18": CFG.copy()}},
    )
    entry.add_to_hass(hass)
    co = SwitcherCloudCoordinator(hass, entry)
    entry.runtime_data = co
    co.client = Mock(uid=5, login_rejected=None, auth_error=None, stats={})
    co.client.pwd_block.return_value = bytes(32)
    co.client.poll.return_value = {"18": dict(ROW)}
    co.client.get_devices.return_value = [
        {"DID": 18, "DMAC": ROW["dmac"], "DeviceType": "030B", "UserType": 2}
    ]
    co._send_and_confirm = AsyncMock()
    conn, read, write = MagicMock(), AsyncMock(return_value=OFF), AsyncMock()
    monkeypatch.setattr(lan, "SwitcherApi", conn)
    monkeypatch.setattr(lan.lan_api, "read", read)
    monkeypatch.setattr(lan.lan_api, "write", write)
    monkeypatch.setattr(lan, "VERIFY_DELAYS", (0, 0))
    yield co, read, write, conn
    co.stop_realtime()


async def test_lan_first_uses_reported_state_and_confirms_timer(hass, pair):
    co, read, write, conn = pair
    co.client.poll.return_value["18"]["online"] = False
    await co.async_refresh()
    entity = SwitcherCloudSwitch(co, "18")
    assert entity.available and entity.is_on is False
    assert entity.extra_state_attributes["state_source"] == "lan"
    assert co.data["18"]["cloud_online"] is False
    assert conn.call_args.args[1:4] == (CFG["host"], CFG["device_id"], CFG["device_key"])
    read.side_effect = [OFF, OFF, ON]
    await co.async_set_switch("18", True, run_seconds=600)
    assert entity.is_on and co.run_hint["18"][0] == 600
    write.assert_awaited_once()
    assert write.await_args.args[-2:] == ("power", {"on": True, "seconds": 600})
    assert not co.pending
    co._send_and_confirm.assert_not_called()
    await co.inbox.async_load()
    redacted = str(await async_get_config_entry_diagnostics(hass, co.config_entry))
    assert all(k not in redacted for k in (CFG["host"], CFG["device_id"], ROW["device_pwd"]))


async def test_local_shutdown_needs_observed_limit(pair):
    co, read, write, _ = pair
    await co.async_refresh()
    read.side_effect = [OFF, {**OFF, "auto_shutdown_s": 3600}]
    await co.async_set_auto_shutdown("18", 3600)
    assert write.await_args.args[-2:] == ("shutdown", {"seconds": 3600})
    co.client.send_control_single.assert_not_called()


async def test_fresh_preflight_limit_overrides_older_timer_permission(pair):
    co, read, write, _ = pair
    read.return_value = {**OFF, "auto_shutdown_s": 7200}
    await co.async_refresh()
    read.return_value = {**OFF, "auto_shutdown_s": 3600}
    with pytest.raises(HomeAssistantError) as exc:
        await co.async_set_switch("18", True, run_seconds=5400)
    assert exc.value.translation_key == "timer_limit"
    assert exc.value.translation_placeholders == {"seconds": "3600"}
    assert co.data["18"]["auto_shutdown_s"] == 3600
    write.assert_not_awaited()
    co._send_and_confirm.assert_not_called()


@pytest.mark.parametrize("mode", ["local", "prefer_local"])
async def test_connection_loss_before_send_only(pair, mode):
    co, read, write, _ = pair
    co.config_entry.options["lan"]["18"]["mode"] = mode
    await co.async_refresh()
    read.side_effect = TimeoutError
    if mode == "prefer_local":
        await co.async_set_switch("18", True)
        co._send_and_confirm.assert_awaited_once()
    else:
        with pytest.raises(HomeAssistantError):
            await co.async_set_switch("18", True)
        co._send_and_confirm.assert_not_called()
    write.assert_not_called()
    await co.async_refresh()
    assert co.data["18"]["online"] == (mode == "prefer_local")
    assert co.data["18"]["state_source"] == ("cloud" if mode == "prefer_local" else "unavailable")


@pytest.mark.parametrize("failure", ["write", "ack", "nochange", "timeout", "stale_timer"])
async def test_command_never_replayed_after_any_possible_write(pair, failure):
    co, read, write, _ = pair
    await co.async_refresh()
    if failure == "write":
        write.side_effect = ConnectionError("private data")
    elif failure == "ack":
        write.side_effect = RuntimeError("private data")
    elif failure == "timeout":
        read.side_effect = [OFF, TimeoutError, TimeoutError]
    elif failure == "stale_timer":
        read.return_value = ON
    with pytest.raises(HomeAssistantError) as exc:
        await co.async_set_switch("18", True, run_seconds=600)
    assert exc.value.translation_key == "lan_uncertain"
    assert "private data" not in str(exc.value)
    assert not co.pending and not co.run_hint
    write.assert_awaited_once()
    co._send_and_confirm.assert_not_called()


async def test_remove_during_preflight_blocks_both_writes(pair):
    co, read, write, _ = pair
    await co.async_refresh()

    async def revoke(*args):
        co.lan.account = {}
        return OFF

    read.side_effect = revoke
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("18", True)
    write.assert_not_called()
    co._send_and_confirm.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("dmac", "0200000000ff"), ("model", "0317"), ("host", "127.0.0.1"), ("mode", "other"),
])
async def test_mismatch_prevents_all_local_connections(pair, field, value):
    co, _, write, conn = pair
    co.config_entry.options["lan"]["18"][field] = value
    await co.async_refresh()
    assert not co.data["18"]["online"]
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("18", True)
    conn.assert_not_called()
    write.assert_not_called()
    co._send_and_confirm.assert_not_called()


async def test_cloud_only_never_opens_lan(pair):
    co, _, _, conn = pair
    co.config_entry.options["lan"].clear()
    await co.async_refresh()
    await co.async_set_switch("18", True)
    co._send_and_confirm.assert_awaited_once()
    conn.assert_not_called()


async def test_owner_can_keep_local_control_during_network_outage(pair):
    co, read, write, _ = pair
    co.client.poll.return_value["18"]["owner"] = True
    co.client.poll.return_value["19"] = {**ROW, "did_int": 19, "did": 19}
    await co.async_refresh()
    co.client.poll.side_effect = SwitcherConnectionError()
    await co.async_refresh()
    assert co.last_update_success and not co.lan.cloud_available
    assert co.data["18"]["online"] and not co.data["19"]["online"]
    read.side_effect = [OFF, ON, OSError]
    await co.async_set_switch("18", True)
    write.assert_awaited_once()
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("18", False)
    co._send_and_confirm.assert_not_called()
    co.client.poll.side_effect = None
    co.client.poll.return_value = {}
    await co.async_refresh()
    assert co.lan.cloud_available and not co.data


@pytest.mark.parametrize("problem", ["auth", "removed", "outage", "rejected"])
async def test_guests_require_current_access(pair, problem):
    co, read, write, conn = pair
    await co.async_refresh()
    read.reset_mock()
    conn.reset_mock()
    if problem == "removed":
        co.client.poll.return_value = {}
        await co.async_refresh()
        assert not co.data
    elif problem == "auth":
        co.client.poll.side_effect = SwitcherAuthError("expired")
        with pytest.raises(ConfigEntryAuthFailed):
            await co._async_update_data()
    else:
        if problem == "rejected":
            co.client.login_rejected = (5, 0)
        co.client.poll.side_effect = ConnectionError
        with pytest.raises(UpdateFailed):
            await co._async_update_data()
    conn.assert_not_called()
    read.assert_not_called()
    write.assert_not_called()
    co._send_and_confirm.assert_not_called()


async def test_newer_read_merges_without_restoring_revoked_devices(pair, monkeypatch):
    co, _, _, _ = pair
    co.client.poll.return_value["27"] = {**ROW, "did_int": 27, "did": 27}
    await co.async_refresh()
    assert "27" in co.data
    real_gather = lan.asyncio.gather

    async def write_during_refresh(*pending):
        await real_gather(*pending)
        co.lan._publish("18", {**co.data["18"], **ON}, ON)

    monkeypatch.setattr(lan.asyncio, "gather", write_during_refresh)
    result = await co.lan.refresh({"18": {**ROW, "name": "After", "online": False}})
    assert result.keys() == {"18"} and co.data.keys() == {"18"}
    assert result["18"]["on"] and result["18"]["name"] == "After"
    assert result["18"]["cloud_online"] is False


@pytest.mark.parametrize(("position", "up", "down", "target", "expected"), [
    (50, True, False, 0, False),
    (50, False, True, 100, False),
    (50, False, True, 0, True),
    (50, True, False, 100, True),
    (50, False, False, 50, True),
    (50, True, True, 100, False),
])
def test_cover_direction(position, up, down, target, expected):
    from custom_components.switcher_cloud.cover import _toward

    assert _toward({"position": position, "moving_up": up, "moving_down": down}, target) is expected


@pytest.mark.parametrize("failure", ["missing", "other_line", "lost_session", "network", "no_role"])
async def test_guest_fresh_cloud_check_prevents_stale_local_access(pair, failure):
    co, read, write, _ = pair
    await co.async_refresh()
    read.reset_mock()
    if failure == "lost_session":
        co.client.session_ready.return_value = False
    if failure == "missing":
        co.client.get_devices.return_value = []
    if failure == "other_line":
        co.client.get_devices.return_value[0]["LineNo"] = 1
    if failure == "no_role":
        co.client.get_devices.return_value[0].pop("UserType")
    if failure == "network":
        co.client.get_devices.side_effect = ConnectionError
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("18", True)
    read.assert_not_called()
    write.assert_not_called()
    co._send_and_confirm.assert_not_called()


@pytest.mark.parametrize("change", ["host", "owner"])
async def test_in_place_route_or_permission_change_cancels_command(pair, change):
    co, read, write, _ = pair
    await co.async_refresh()

    async def altered(*args):
        if change == "host":
            co.lan.bindings["18"]["host"] = "10.0.0.10"
        else:
            co.data["18"]["owner"] = True
            co.lan.account["18"]["owner"] = True
        return OFF

    read.side_effect = altered
    with pytest.raises(HomeAssistantError):
        await co.async_set_switch("18", True)
    write.assert_not_awaited()
    co._send_and_confirm.assert_not_called()


@pytest.mark.parametrize("fresh", [{"on": True}, {"on": False}])
def test_missing_local_telemetry_not_reused_during_outage(fresh):
    stale = dict(ROW, remaining=120, power_raw=900, energy_kwh=12, cloud_online=False)
    merged = lan._observed(stale, fresh)
    assert merged["power_raw"] is merged["remaining"] is merged["energy_kwh"] is None
