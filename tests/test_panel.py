"""Offline checks for the admin overview and its local Recorder reports."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
import voluptuous as vol
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.switcher_cloud import local_reports, panel
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import CONF_TARIFF, DOMAIN

ROW = {
    "did_int": 42,
    "did": "42",
    "device_type": "030B",
    "family": "plug",
    "boiler": True,
    "owner": False,
    "name": "Shared boiler",
    "online": True,
    "on": False,
    "power_raw": 1900,
    "firmware": "0309",
    "dmac": "02:00:00:00:00:42",
    "device_pwd": "private",
    "workstatus_hex": "private",
}


@pytest.fixture
async def account(hass, enable_custom_integrations):
    """Load an empty integration, then provide simulated state without a listener."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="switcher_42",
        data={"account": "private@example.test", "password": "private"},
    )
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}) as poll,
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "request") as request,
        patch.object(SwitcherClient, "get_devices") as devices,
        patch("custom_components.switcher_cloud.lan.SwitcherApi") as lan,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        poll.reset_mock()
        entry.runtime_data.data = {"42": ROW.copy()}
        yield entry
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        poll.assert_not_called()
        request.assert_not_called()
        devices.assert_not_called()
        lan.assert_not_called()


def register_entity(hass, entry, domain):
    return (
        er.async_get(hass)
        .async_get_or_create(
            domain, DOMAIN, f"{DOMAIN}_42_power", suggested_object_id="renamed", config_entry=entry
        )
        .entity_id
    )


@pytest.mark.parametrize("command", [panel.overview_command, panel.activity_command, panel.label_command])
async def test_commands_reject_non_admins_before_reading(hass, hass_read_only_user, command):
    with patch.object(panel, "snapshot") as snapshot, patch.object(panel, "report") as report:
        for user in (None, hass_read_only_user):
            connection = Mock(user=user)
            with pytest.raises(Unauthorized):
                command(hass, connection, {"id": 1})
            connection.send_result.assert_not_called()
        snapshot.assert_not_called()
        report.assert_not_awaited()


async def test_overview_exposes_only_display_fields(hass, account, hass_admin_user):
    MockConfigEntry(domain=DOMAIN, unique_id="unloaded").add_to_hass(hass)
    co = account.runtime_data
    co.firmware_catalog["030B"] = ("3.10", time.monotonic())
    co.data["42"].update(state_source="lan", control_mode="prefer_local")
    connection = Mock(user=hass_admin_user)
    inbox = {"armed": True, "saved_count": 1, "captures": {"body": "private"}}
    with patch.object(co.inbox, "status", return_value=inbox):
        panel.overview_command(hass, connection, {"id": 3})
    connection.send_result.assert_called_once()
    request_id, accounts = connection.send_result.call_args.args
    assert request_id == 3
    assert len(accounts) == 1
    snapshot = accounts[0]
    assert snapshot == {
        "entry": account.entry_id,
        "tariff": None,
        "watching": True,
        "saved": 1,
        "devices": [
            {
                "key": "42",
                "name": "Shared boiler",
                "model": "Touch",
                "family": "plug",
                "line": 0,
                "boiler": True,
                "owner": False,
                "online": True,
                "source": "lan",
                "control_mode": "prefer_local",
                "on": False,
                "power": 0,
                "position": None,
                "temperature": None,
                "firmware": "3.09",
                "catalog": "3.10",
            }
        ],
    }
    assert "private" not in str(accounts) and ROW["dmac"] not in str(accounts)


@pytest.mark.parametrize("coordinator_failed", [True, False])
async def test_overview_suppresses_stale_readings(hass, account, coordinator_failed):
    co = account.runtime_data
    co.last_update_success = not coordinator_failed
    co.data["42"].update(
        online=coordinator_failed,
        on=True,
        temperature=35,
        position=80,
        name="x" * 120,
        firmware="private",
    )
    item = panel.snapshot(hass)[0]["devices"][0]
    assert item["name"] == "x" * 96 and item["online"] is False
    for field in ("source", "on", "power", "temperature", "position", "firmware"):
        assert item[field] is None


async def test_activity_without_recorder_and_unknown_target(hass, account, hass_admin_user):
    for domain in ("sensor", "switch"):
        register_entity(hass, account, domain)
    assert "recorder" not in hass.config.components
    connection = Mock(user=hass_admin_user)
    msg = {"id": 4, "entry": account.entry_id, "key": "42", "days": 7}
    panel.activity_command(hass, connection, msg)
    await hass.async_block_till_done(wait_background_tasks=True)
    connection.send_result.assert_called_once_with(4, {"records": None, "usage": None})
    panel.activity_command(hass, connection, {**msg, "id": 5, "key": "42_L2"})
    await hass.async_block_till_done(wait_background_tasks=True)
    connection.send_error.assert_called_once_with(5, "not_found", "Device unavailable")
    connection.async_handle_exception.assert_not_called()


async def test_activity_rejects_stale_or_out_of_scope_history(hass, account):
    other = MockConfigEntry(domain=DOMAIN, unique_id="unloaded")
    other.add_to_hass(hass)
    with patch.object(panel, "local_report") as read:
        for entry, key, span in (
            ("missing", "42", 1),
            (other.entry_id, "42", 1),
            (account.entry_id, "switch.any_entity", 1),
            (account.entry_id, "42", 31),
            (account.entry_id, "42", True),
            (account.entry_id, "42", 7.0),
        ):
            with pytest.raises(ValueError):
                await panel.report(hass, entry, key, span)
        read.assert_not_awaited()

        async def lost_access(*args, **kwargs):
            account.runtime_data.data = {}
            raise HomeAssistantError

        read.side_effect = lost_access
        with pytest.raises(ValueError):
            await panel.report(hass, account.entry_id, "42", 7)


@pytest.mark.parametrize(
    "change",
    [
        {"did_int": 43},
        {"device_type": "0317"},
        {"dmac": "02:00:00:00:00:43"},
        {"owner": True},
        {"line_no": 1},
        {"line_type": 3},
    ],
)
async def test_report_refuses_identity_change_during_read(hass, account, change):
    async def read(*args, **kwargs):
        if kwargs.get("daily"):
            raise HomeAssistantError
        # Mutate in place to exercise the snapshot before the first await.
        account.runtime_data.data["42"].update(change)
        return {"records": [{"state": "on"}]}

    with patch.object(panel, "local_report", side_effect=read), pytest.raises(ValueError):
        await panel.report(hass, account.entry_id, "42", 7)


@pytest.mark.parametrize("rate,cost", [(None, None), (0, 0), (0.6, 0.9)])
async def test_report_from_in_memory_recorder(recorder_mock, hass, account, rate, cost):
    if rate is not None:
        hass.config_entries.async_update_entry(account, options={CONF_TARIFF: rate})
    relay = register_entity(hass, account, "switch")
    meter = register_entity(hass, account, "sensor")
    # Two complete hours, far from local midnight and DST transitions.
    now = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = now.date() - timedelta(days=1)
    start = dt_util.start_of_local_day(yesterday) + timedelta(hours=12)
    for offset, state, watts in [(0, "off", "0"), (1, "on", "1500"), (2, "off", "0")]:
        timestamp = start.timestamp() + offset * 3600
        hass.states.async_set(relay, state, {"unrelated": "private"}, timestamp=timestamp)
        hass.states.async_set(meter, watts, {"unit_of_measurement": "W"}, timestamp=timestamp)
    await async_wait_recording_done(hass)
    with patch.object(panel.dt_util, "now", return_value=now):
        result = await panel.report(hass, account.entry_id, "42", 7)
    assert [item["state"] for item in result["records"]] == ["off", "on", "off"]
    assert "private" not in str(result)
    assert result["activity"]["count"] == 1
    assert result["activity"]["runs"][0]["seconds"] == 3600
    assert result["activity"]["on_seconds"] == 3600
    usage = result["usage"]
    assert usage["days"][-2]["drawing_seconds"] == 3600
    assert usage["estimated_kwh"] == 1.5
    assert usage["estimated_cost_ils"] == cost
    assert usage["drawing_seconds"] == 3600
    assert usage["missing_seconds"] > 0 and usage["observed_seconds"] >= 7200
    assert len(usage["days"]) == 7
    assert usage["days"][-2]["date"] == yesterday.isoformat()
    assert [day["kwh"] for day in usage["days"]] == [None] * 5 + [1.5, 0.0]


@pytest.mark.parametrize("domain", ["switch", "sensor"])
async def test_independent_history_and_energy_availability(recorder_mock, hass, account, domain):
    register_entity(hass, account, domain)
    result = await panel.report(hass, account.entry_id, "42", 1)
    if domain == "switch":
        assert result == {"records": [], "usage": None}
    else:
        assert result["records"] is None
        assert result["usage"]["estimated_kwh"] is None
        assert result["usage"]["days"][0]["kwh"] is None


def reading(when, value):
    return State("sensor.meter", value, {"unit_of_measurement": "W"}, last_updated=when)


@pytest.mark.parametrize("day,hours", [(date(2024, 3, 29), 23), (date(2024, 10, 27), 25)])
async def test_daily_energy_follows_israeli_clock_change(hass, day, hours):
    await hass.config.async_set_time_zone("Asia/Jerusalem")
    start = dt_util.start_of_local_day(day).astimezone(UTC)
    stop = dt_util.start_of_local_day(day + timedelta(days=1)).astimezone(UTC)
    assert local_reports._days([reading(start, "1000")], start, stop) == [
        {"date": day.isoformat(), "kwh": hours, "missing_seconds": 0}
    ]


async def test_partial_days_carry_missing_state_and_midnight_changes(hass):
    await hass.config.async_set_time_zone("UTC")
    start = datetime(2025, 12, 30, 22, tzinfo=UTC)
    stop = datetime(2026, 1, 2, 2, tzinfo=UTC)
    samples = [
        reading(start - timedelta(hours=1), "2000"),
        reading(start + timedelta(hours=1), "unavailable"),
        reading(datetime(2026, 1, 1, tzinfo=UTC), "1000"),
        reading(stop - timedelta(minutes=30), "0"),
        reading(stop, "5000"),
    ]
    assert local_reports._days(samples, start, stop) == [
        {"date": "2025-12-30", "kwh": 2.0, "missing_seconds": 3600},
        {"date": "2025-12-31", "kwh": None, "missing_seconds": 86400},
        {"date": "2026-01-01", "kwh": 24.0, "missing_seconds": 0},
        {"date": "2026-01-02", "kwh": 1.5, "missing_seconds": 0},
    ]
    assert not local_reports._days([], stop, stop)


async def test_admin_panel_is_registered_once_until_last_account_unloads(hass, monkeypatch):
    paths = AsyncMock()
    monkeypatch.setattr(hass, "http", SimpleNamespace(async_register_static_paths=paths))
    hass.config.components.add("frontend")
    with (
        patch.object(panel.frontend, "async_register_built_in_panel") as register,
        patch.object(panel.frontend, "async_remove_panel") as remove,
    ):
        await panel.setup_panel(hass)
        paths.assert_awaited_once()
        (path,) = paths.await_args.args[0]
        assert Path(path.path) == Path(panel.__file__).with_name("panel.js")
        assert not path.cache_headers
        commands = hass.data["websocket_api"]
        assert commands[f"{DOMAIN}/overview"][0] is panel.overview_command
        handler, schema = commands[f"{DOMAIN}/activity"]
        assert handler is panel.activity_command
        msg = {"id": 1, "type": f"{DOMAIN}/activity", "entry": "a", "key": "42", "days": 30}
        assert schema(msg) == msg
        for changes in ({"days": 365}, {"key": 4}, {"command": "power_on"}):
            with pytest.raises(vol.Invalid):
                schema({**msg, **changes})
        await panel.add_panel(hass, "a")
        await panel.add_panel(hass, "b")
        register.assert_called_once()
        kwargs = register.call_args.kwargs
        assert kwargs["require_admin"] is True
        assert kwargs["config"]["_panel_custom"]["module_url"] == path.url_path
        panel.remove_panel(hass, "a")
        remove.assert_not_called()
        panel.remove_panel(hass, "b")
        panel.remove_panel(hass, "b")
        remove.assert_called_once_with(hass, kwargs["frontend_url_path"])
        await panel.add_panel(hass, "a")
        assert register.call_count == 2
        panel.remove_panel(hass, "a")


@pytest.mark.parametrize("frontend", [True, False])
async def test_panel_optional_when_frontend_or_static_path_missing(hass, monkeypatch, frontend):
    paths = AsyncMock(side_effect=OSError)
    monkeypatch.setattr(hass, "http", SimpleNamespace(async_register_static_paths=paths))
    if frontend:
        hass.config.components.add("frontend")
    with (
        patch.object(panel.panel_custom, "async_register_panel") as register,
        patch.object(panel.frontend, "async_remove_panel") as remove,
    ):
        await panel.setup_panel(hass)
        await panel.add_panel(hass, "a")
        panel.remove_panel(hass, "a")
        assert paths.await_count == int(frontend)
        register.assert_not_awaited()
        remove.assert_not_called()
        assert f"{DOMAIN}/activity" not in hass.data.get("websocket_api", {})


async def test_conflicting_sidebar_path_is_never_removed(hass, monkeypatch):
    monkeypatch.setattr(hass, "http", SimpleNamespace(async_register_static_paths=AsyncMock()))
    hass.config.components.add("frontend")
    with (
        patch.object(
            panel.panel_custom, "async_register_panel", side_effect=ValueError
        ) as register,
        patch.object(panel.frontend, "async_remove_panel") as remove,
    ):
        await panel.setup_panel(hass)
        await panel.add_panel(hass, "a")
        panel.remove_panel(hass, "a")
        register.assert_awaited_once()
        remove.assert_not_called()


async def test_controls_need_the_right_registered_entity_and_current_state(hass, account):
    row = account.runtime_data.data["42"]
    row.update(timed=True, auto_shutdown_s=3600, on=True)
    switch = register_entity(hass, account, "switch")

    def item():
        return panel.snapshot(hass)[0]["devices"][0]

    assert "target" not in item()
    hass.states.async_set(switch, "on")
    registry = er.async_get(hass)
    remaining = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_42_time_remaining", config_entry=account
    )
    hass.states.async_set(remaining.entity_id, "00:17", {"seconds": 1020})
    assert item()["target"] == {
        "entity": switch, "binding": registry.async_get(switch).id,
        "timer": 60, "time_remaining": 1020,
    }
    for changes in (
        {"online": False}, {"did_int": 43}, {"device_type": "0000"},
        {"device_pwd": ""}, {"family": "mix"}, {"on": None},
    ):
        with patch.dict(row, changes):
            assert "target" not in item()
    hass.states.async_set(switch, "unavailable")
    assert "target" not in item()


@pytest.mark.parametrize("params", [
    {}, {"months": 100}, {"days": 7, "months": 3}, {"start_date": "2024-01-02"},
    {"start_date": "2024-02-30", "end_date": "2024-05-01"},
    {"start_date": "2024-02-12", "end_date": "2024-01-01"},
    {"start_date": "2024-01-01", "end_date": "2025-01-01"},
    {"start_date": "2001-01-01", "end_date": "9999-12-31"},
])
async def test_reject_invalid_ranges_before_read(hass, account, params):
    with patch.object(panel, "local_report") as read, pytest.raises(ValueError):
        await panel.report(hass, account.entry_id, "42", **params)
    read.assert_not_called()


async def test_calendar_comparison_and_custom_range(recorder_mock, hass, account):
    register_entity(hass, account, "sensor")
    now = dt_util.now().replace(month=1, day=1, hour=12)
    with patch.object(panel.dt_util, "now", return_value=now):
        result = await panel.report(hass, account.entry_id, "42", months=3)
    assert [r["date"] for r in result["usage"]["days"]] == [
        f"{now.year - 1}-11", f"{now.year - 1}-12", f"{now.year}-01",
    ]
    result = await panel.report(
        hass, account.entry_id, "42", start_date="2024-02-28", end_date="2024-03-01"
    )
    assert [r["date"] for r in result["usage"]["days"]] == [
        "2024-02-28", "2024-02-29", "2024-03-01",
    ]


def test_runs_require_observed_edges_and_do_not_join_across_gaps():
    start = datetime(2024, 1, 1, tzinfo=UTC)
    samples = [
        reading(start + timedelta(minutes=i), state)
        for i, state in enumerate(["on", "off", "on", "on", "off", "on", "unknown", "on", "off", "on"])
    ]
    result = local_reports._runs(samples, start, start + timedelta(minutes=10))
    assert result["count"] == 1
    assert result["runs"][0]["seconds"] == 120
    assert result["on_seconds"] == 360
    assert result["missing_seconds"] == 60
