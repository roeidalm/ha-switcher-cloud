"""Offline Switcher history and cost-report service tests."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.components.recorder import history as recorder_history
from homeassistant.core import Context, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.switcher_cloud import history, local_reports, reports_ui
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherAuthError
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS

PLUG = "PlugApi/Plug/"


@pytest.fixture
def account(hass, monkeypatch):
    co = Mock(hass=hass)
    co.client.get_devices.return_value = [{"DID": "7", "DeviceType": "0321", "OnlineStatus": 0}]
    co.data = {"7": {"did_int": 7, "family": "on_wall", "line_no": 0}}
    co.post = AsyncMock(return_value={"ControlRecordList": []})
    monkeypatch.setattr(history, "coordinator_for", lambda h, entry_id: co)
    monkeypatch.setattr(history, "post", co.post)
    history.async_register_history_services(hass)
    return co


async def call(hass, service="get_history", *, context=None, **fields):
    return await hass.services.async_call(
        DOMAIN,
        service,
        {"config_entry_id": "test", "did": "7", **fields},
        blocking=True,
        return_response=True,
        context=context,
    )


@pytest.mark.parametrize("code", PRODUCTS)
async def test_routes_by_device_type_and_line(hass, account, code):
    lines = PANEL_LINES.get(code, (0,))
    for i, kind in enumerate(lines):
        line = i + 1 if kind else 0
        account.client.get_devices.return_value = [
            {"DID": 7, "DeviceType": code, "LineType": kind, "LineNo": line}
        ]
        path = {
            "0321": PLUG + "SwitchRecord",
            "031F": PLUG + "SwitchRecord",
            "0E01": "IRApi/ControlRecord",
            "0C01": "WindowCurtains/SwitchRecord",
            "0C02": "WindowCurtains/SwitchRecord",
        }.get(code, PLUG + "ILSwitchRecord")
        if kind:
            path = ("WindowCurtains/" if kind == 12 else PLUG) + "SubSwitchRecord"
        account.post.return_value = {"ControlRecordList" if path.startswith(PLUG) else "Rows": []}
        result = await call(hass, line_no=str(line), page=2)
        assert result["source"] == "switcher"
        assert result["records"] == []
        co, url, body = account.post.await_args.args
        assert (co, url) == (account, path)
        assert body["PageSize"] == 20 and body["PageNumber"] == 2
        assert body["DID"] == 7
        assert ("LineNo" in body) == bool(line)
        assert body.get("LineNo", 0) == line


async def test_history_dst_dates_and_restricted_fields(hass, account, monkeypatch):
    tz = ZoneInfo("Asia/Jerusalem")
    account.post.return_value = {
        "ControlRecordList": [
            {
                "DID": "7",
                "OpenTime": "1743152400",
                "CloseTime": 0,
                "OpenAccount": "sensitive",
                "OpenUID": 8888,
                "OpenHeadImgUrl": "sensitive",
                "Token": "sensitive",
                "Power": 1234,
                "OpenType": 3,
                "OpeningSecond": 15,
            }
        ]
    }
    with monkeypatch.context() as patch:
        patch.setattr(dt_util, "DEFAULT_TIME_ZONE", tz)
        result = await call(hass, start_date="2025-03-28", end_date="2025-03-28")
    body = account.post.await_args.args[-1]
    assert body["EndTime"] + 1 - body["StartTime"] == 23 * 3600
    assert "sensitive" not in str(result)
    assert result["records"] == [
        {
            "opened_at": datetime.fromtimestamp(1743152400, tz).isoformat(),
            "open_type": 3,
            "opening_seconds": 15,
            "power_raw": 1234,
        }
    ]


async def test_breeze_decodes_control_bytes(hass, account):
    account.client.get_devices.return_value = [{"DID": 7, "DeviceType": "0E01"}]
    account.post.return_value = {
        "Rows": [
            {
                "OperationTime": 1700000000,
                "OperationContent": "01021831",
                "OperationNick": "private",
            }
        ]
    }
    result = await call(hass)
    record = result["records"][0]
    assert record.pop("operated_at")
    assert record == {
        "switch_state": 1,
        "run_mode": 2,
        "temperature": 24,
        "air_volume": 3,
        "air_direction": 1,
    }


async def test_range_cost_uses_app_dates_and_device_scope(hass, account):
    account.post.return_value = {"OpeningSecond": 7200, "TotalCost": "2.75"}
    result = await call(hass, "get_cost_report", end_date="2025-01-02")
    account.post.assert_awaited_once_with(
        account,
        PLUG + "PowerStatisByDate",
        {
            "DID": 7,
            "StartTime": "2024-12-27",
            "EndTime": "2025-01-02",
        },
    )
    assert result["scope"] == "device"
    assert result["opening_seconds"] == 7200
    assert result["cost_ils"] == 2.75


async def test_monthly_across_year_boundary_preserves_missing_month(hass, account):
    account.post.return_value = [
        {"StatisMonth": "2025-01-01T00:00:00", "TodayPrice": 13.27},
        {"StatisMonth": "2024/11/1", "TodayPrice": 0},
    ]
    result = await call(hass, "get_monthly_costs", end_date="2025-01-11")
    account.post.assert_awaited_once_with(
        account,
        PLUG + "PowerStatisByMonth",
        {
            "DID": 7,
            "StartTime": "2024/11/1",
            "EndTime": "2025/2/1",
        },
    )
    assert result["months"] == [
        {"month": "2024-11", "cost_ils": 0.0},
        {"month": "2025-01", "cost_ils": 13.27},
    ]


async def test_reject_partial_access_to_whole_panel_report(hass, account):
    devices = [{"DID": 7, "DeviceType": "0F05", "LineNo": 2, "LineType": 3}]
    account.client.get_devices.return_value = devices
    for service, line in (("get_cost_report", 2), ("get_history", 1), ("get_history", 0)):
        with pytest.raises(ServiceValidationError):
            await call(hass, service, line_no=line)
    account.post.assert_not_called()
    devices.append(dict(devices[0], LineNo=1))
    account.post.return_value = {"OpeningSecond": 0, "TotalCost": 0}
    result = await call(hass, "get_cost_report", line_no=2)
    assert result["scope"] == "device"
    assert "LineNo" not in account.post.await_args.args[-1]


@pytest.mark.parametrize(
    "fields",
    [
        {"did": 8},
        {"line_no": 2},
        {"end_date": "1969-12-31"},
        {"start_date": "2024-01-01", "end_date": "2023-12-31"},
    ],
)
async def test_invalid_scope_never_posts(hass, account, fields):
    with pytest.raises(ServiceValidationError):
        await call(hass, **fields)
    account.post.assert_not_called()


@pytest.mark.parametrize("fields", [{"did": True}, {"line_no": 1.5}, {"page": 0}, {"did": "1.2"}])
def test_no_truncated_identifiers(fields):
    with pytest.raises(vol.Invalid):
        history.SCHEMAS["get_history"]({"config_entry_id": "test", "did": "7", **fields})


@pytest.mark.parametrize(
    ("action", "reply"),
    [
        ("get_history", {"ControlRecordList": [{"DID": 8, "OpenTime": 12345}]}),
        ("get_history", {"ControlRecordList": {"private": "private"}}),
        ("get_cost_report", {"TotalCost": "NaN", "OpeningSecond": 0}),
        ("get_monthly_costs", [{"StatisMonth": "2024-13", "TodayPrice": 5}]),
    ],
)
async def test_reject_mismatched_or_malformed_report(hass, account, action, reply):
    account.post.return_value = reply
    with pytest.raises(HomeAssistantError) as exc:
        await call(hass, action)
    assert exc.value.translation_key == "history_invalid_response"


async def test_no_implicit_fallback_or_tariff(hass, account):
    account.post.side_effect = SwitcherApiError()
    with pytest.raises(HomeAssistantError):
        await call(hass)
    with pytest.raises(ServiceValidationError):
        await call(hass, "get_cost_report", source="home_assistant")
    with pytest.raises(ServiceValidationError):
        await call(hass, "get_cost_report", tariff_ils_per_kwh=0.62)
    account.post.assert_awaited_once()


async def test_only_admin_and_reauth(hass, account):
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await call(hass, context=Context(user_id=user.id))
    account.client.get_devices.assert_not_called()
    account.post.side_effect = SwitcherAuthError()
    with pytest.raises(HomeAssistantError):
        await call(hass)
    account.config_entry.async_start_reauth.assert_called_once_with(hass)


@pytest.fixture
def recorder(hass, monkeypatch):
    """Use a real HA entity registry, faking only the Recorder backend."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for domain in ("sensor", "switch"):
        registry.async_get_or_create(
            domain, DOMAIN, f"{DOMAIN}_7_power", suggested_object_id="boiler", config_entry=entry
        )
    hass.config.components.add("recorder")
    monkeypatch.setattr(local_reports, "get_instance", lambda h: h)
    read = Mock()
    monkeypatch.setattr(recorder_history, "get_significant_states", read)
    return read


async def test_local_history_is_scoped_and_paginated(hass, account, recorder):
    start = datetime(2025, 1, 1, tzinfo=UTC)
    recorder.return_value = {
        "switch.boiler": [
            State(
                "switch.boiler",
                "on" if i % 2 else "off",
                {"secret": True},
                last_updated=start + timedelta(minutes=i),
            )
            for i in range(22)
        ]
    }
    result = await call(hass, page=2, source="home_assistant")
    assert result["entity_id"] == "switch.boiler"
    assert [row["state"] for row in result["records"]] == ["on", "off"]
    assert "secret" not in str(result)
    assert recorder.call_args.args[3] == ["switch.boiler"]
    assert not recorder.call_args.kwargs["include_start_time_state"]
    account.post.assert_not_called()
    account.client.get_devices.assert_not_called()


async def test_local_estimate_excludes_unknown_gaps_and_converts_units(hass, account, recorder):
    day = "2025-02-12"
    start = dt_util.start_of_local_day(datetime.fromisoformat(day)).astimezone(UTC)
    recorder.return_value = {
        "sensor.boiler": [
            State(
                "sensor.boiler",
                value,
                {"unit_of_measurement": unit},
                last_updated=start + timedelta(hours=hour),
            )
            for hour, value, unit in [
                (0, "2000", "W"),
                (1, "unavailable", "W"),
                (3, "1", "kW"),
                (4, "0", "W"),
            ]
        ]
    }
    result = await call(
        hass,
        "get_cost_report",
        source="home_assistant",
        tariff_ils_per_kwh=0.65,
        start_date=day,
        end_date=day,
    )
    assert recorder.call_args.kwargs["include_start_time_state"] is True
    assert result["estimated_kwh"] == 3
    assert result["estimated_cost_ils"] == 1.95
    assert result["observed_seconds"] == 22 * 3600
    assert result["missing_seconds"] == 2 * 3600
    assert result["drawing_seconds"] == 2 * 3600
    account.post.assert_not_called()
    account.client.get_devices.assert_not_called()


async def test_no_data_is_not_free_energy(hass, account, recorder):
    recorder.return_value = {}
    result = await call(hass, "get_cost_report", source="home_assistant", tariff_ils_per_kwh=0.65)
    assert result["estimated_kwh"] is result["estimated_cost_ils"] is None
    assert result["observed_seconds"] == 0
    assert result["missing_seconds"] > 0
    with pytest.raises(ServiceValidationError):
        await call(hass, source="home_assistant", config_entry_id="other")
    recorder.assert_called_once()


async def test_in_memory_recorder_looks_up_renamed_entity(recorder_mock, hass, account):
    """Exercise HA's real history reader and database executor on an isolated DB."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
    entry.add_to_hass(hass)
    entity = er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{DOMAIN}_7_power", suggested_object_id="kitchen", config_entry=entry
    )
    hass.states.async_set(entity.entity_id, "on")
    hass.states.async_set(entity.entity_id, "off")
    await async_wait_recording_done(hass)
    result = await call(hass, source="home_assistant")
    assert result["entity_id"] == "switch.kitchen"
    assert [row["state"] for row in result["records"]] == ["off", "on"]
    account.client.get_devices.assert_not_called()
    account.post.assert_not_called()


async def test_one_query_for_months_and_carry_across_year(hass, account, recorder):
    start = dt_util.start_of_local_day(datetime(2025, 1, 1)).astimezone(UTC)
    recorder.return_value = {
        "sensor.boiler": [
            State(
                "sensor.boiler",
                value,
                {"unit_of_measurement": "W"},
                last_updated=start + timedelta(hours=hour),
            )
            for hour, value in [(-2, "1000"), (1, "unavailable"), (5, "0")]
        ]
    }
    result = await call(
        hass,
        "get_monthly_costs",
        source="home_assistant",
        tariff_ils_per_kwh=0.65,
        end_date="2025-01-02",
    )
    assert [row["month"] for row in result["months"]] == ["2024-11", "2024-12", "2025-01"]
    assert [row["estimated_kwh"] for row in result["months"]] == [None, 2, 1]
    assert [row["estimated_cost_ils"] for row in result["months"]] == [None, 1.3, 0.65]
    assert result["months"][-1]["missing_seconds"] == 4 * 3600
    recorder.assert_called_once()
    account.post.assert_not_called()
    account.client.get_devices.assert_not_called()


async def test_monthly_bound_and_local_daylight_saving(hass, account, recorder):
    data = {"source": "home_assistant", "tariff_ils_per_kwh": 0.5, "end_date": "2024-12-31"}
    with pytest.raises(ServiceValidationError):
        await call(hass, "get_monthly_costs", **data, start_date="2023-12-31")
    recorder.assert_not_called()
    start = dt_util.start_of_local_day(datetime(2024, 1, 1)).astimezone(UTC)
    recorder.return_value = {
        "sensor.boiler": [
            State("sensor.boiler", "1000", {"unit_of_measurement": "W"}, last_updated=start),
        ]
    }
    result = await call(hass, "get_monthly_costs", **data, start_date="2024-01-01")
    assert len(result["months"]) == 12
    assert result["months"][1]["estimated_kwh"] == 29 * 24
    assert sum(row["estimated_kwh"] for row in result["months"]) == 366 * 24
    recorder.assert_called_once()


@pytest.mark.parametrize("rate", [True, "Infinity", "NaN", -1, {}, None])
def test_cost_schemas_reject_invalid_prices(rate):
    with pytest.raises(vol.Invalid):
        history.SCHEMAS["get_monthly_costs"](
            {"config_entry_id": "test", "did": "7", "tariff_ils_per_kwh": rate}
        )


async def test_recorder_cost_reads_units_and_intervals(recorder_mock, hass, account):
    """The Recorder must supply both unit attributes and sample timestamps."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
    entry.add_to_hass(hass)
    entity = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{DOMAIN}_7_power", suggested_object_id="meter", config_entry=entry
    )
    now = dt_util.utcnow().timestamp()
    for ago, watts in [(7200, "1500"), (3600, "0")]:
        hass.states.async_set(
            entity.entity_id, watts, {"unit_of_measurement": "W"}, timestamp=now - ago
        )
    await async_wait_recording_done(hass)
    result = await call(hass, "get_cost_report", source="home_assistant", tariff_ils_per_kwh=0.6)
    assert result["estimated_kwh"] == 1.5
    assert result["estimated_cost_ils"] == 0.9
    assert result["drawing_seconds"] == 3600
    account.post.assert_not_called()


def test_operation_sources_and_duration_are_fixed_labels_only():
    result = history._record({
        "OpenTime": 1700000000, "CloseTime": 1700005400,
        "OpenNick": "Schedule", "CloseNick": "AutoShutdown", "OpeningSecond": 5400,
        "OperationNick": "private@example.test",
    })
    assert result["open_source"] == "schedule"
    assert result["close_source"] == "auto_shutdown"
    assert "private" not in str(result)
    he = reports_ui._record(result, he=True)
    assert "תוכנית" in he and "כיבוי אוטומטי" in he and "01:30:00" in he
    assert "Auto shutdown" in reports_ui._record(result)
    assert "On 01:30:00" in reports_ui._cost({"cost_ils": 2.5, "opening_seconds": 5400})
    assert "Timer" in reports_ui._record({
        "operated_at": result["opened_at"], "operation_type": 3, "run_mode": 1,
    })


def test_ha_context_labels_exclude_the_user_identifier():
    row = State("switch.boiler", "on", context=Context(user_id="private"))
    result = local_reports._records([row], 1, 1)
    assert "private" not in str(result)
    assert result["records"][0]["actor"] == "ha_user"
    assert "משתמש במערכת" in reports_ui._record(result["records"][0], he=True)
    assert local_reports._actor(State("switch.boiler", "off")) == {}


@pytest.mark.parametrize("code", PRODUCTS)
async def test_history_display_names_per_request_all_families(hass, account, code):
    """Only the selected report may reveal a vendor-provided display name."""
    for i, kind in enumerate(PANEL_LINES.get(code, (0,))):
        line = i + 1 if kind else 0
        account.client.get_devices.return_value = [
            {"DID": 7, "DeviceType": code, "LineType": kind, "LineNo": line}
        ]
        names = {"DID": 7, "LineNo": line, "OpenUID": 88001, "OperationUID": 90001,
                 "OpenAccount": "private@example.test", "OpenHeadImgUrl": "https://private.test"}
        if code == "0E01":
            names.update(OperationTime=1743152400, OperationNick="בודק", OperationType=2)
            expected = {"operation_actor_name": "בודק"}
        else:
            names.update(OpenTime=1743152400, CloseTime=1743153000, OpenNick="בודק", CloseNick="Example")
            expected = {"open_actor_name": "בודק", "close_actor_name": "Example"}
        key = "Rows" if (code in {"0E01", "0C01", "0C02"} or kind == 12) else "ControlRecordList"
        account.post.return_value = {key: [names]}
        detailed = await call(hass, line_no=line, include_actor_names=True)
        assert "include_actor_names" not in account.post.await_args.args[2]
        record = detailed["records"][0]
        assert expected.items() <= record.items()
        assert all(part not in str(detailed) for part in ("private", "88001", "90001", "UID"))
        assert "בודק" in reports_ui._record(record, he=True)
        minimal = await call(hass, line_no=line)
        assert "בודק" not in str(minimal) and "Example" not in str(minimal)


@pytest.mark.parametrize("name", [
    "", "123456789", "Account", "Manual", "AutoShutdown", "Schedule", "https://private.example",
    "[link](untrusted)", "<script>", "text\nnext", "test@example.test", "א\u202eב", "a" * 65,
    True, 32, ["private"], {"private": 1}, "  ", "null",
])
def test_display_name_redaction(name):
    result = history._record({
        "OpenTime": 1743152400, "OpenAccount": "account", "OpenNick": name,
        "CloseNick": "orphan",
    }, include_actor_names=True)
    assert not any(key.endswith("actor_name") for key in result)
    result["open_actor_name"] = "<script>"
    assert "<script>" not in reports_ui._record(result)


async def test_name_disclosure_admin_only_and_strict_opt_in(hass, account):
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await call(hass, context=Context(user_id=user.id), include_actor_names=True)
    with pytest.raises(vol.Invalid):
        await call(hass, include_actor_names="true")
    with pytest.raises(vol.Invalid):
        await call(hass, "get_cost_report", include_actor_names=True)
    account.client.get_devices.assert_not_called()
    account.post.assert_not_called()


async def test_named_history_uses_real_recorder_context_only_on_exact_entity_and_time(
    recorder_mock, hass, account
):
    """HA's history provider returns LazyState with empty context by default."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
    entry.add_to_hass(hass)
    target = er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{DOMAIN}_7_power", suggested_object_id="kitchen", config_entry=entry
    )
    actor = MockUser(name="Alex Example").add_to_hass(hass)
    other = MockUser(name="Hidden Person").add_to_hass(hass)
    system = MockUser(name="System Person", system_generated=True).add_to_hass(hass)
    absent = MockUser(name="Gone", is_active=False).add_to_hass(hass)
    hass.states.async_set("switch.other", "on", context=Context(user_id=other.id))
    hass.states.async_set(target.entity_id, "on", context=Context(user_id=actor.id))
    hass.states.async_set(target.entity_id, "off", context=Context(user_id=system.id))
    hass.states.async_set(target.entity_id, "on", context=Context(user_id=absent.id))
    hass.states.async_set(target.entity_id, "off")
    await async_wait_recording_done(hass)
    basic = await call(hass, source="home_assistant")
    assert not any("actor_name" in row for row in basic["records"])
    named = await call(hass, source="home_assistant", include_actor_names=True)
    assert [row.get("actor_name") for row in named["records"]] == [None, None, None, actor.name]
    assert actor.name in reports_ui._record(named["records"][-1])
    assert all(value not in str(named) for value in (actor.id, other.name, system.name, absent.name))
    account.client.get_devices.assert_not_called()
    account.post.assert_not_called()
