"""Protocol-1 scheduling with real aioswitcher parsers and simulated transports."""

from __future__ import annotations

import struct
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from aioswitcher.api.messages import SwitcherBaseResponse, SwitcherGetSchedulesResponse
from aioswitcher.schedule import Days, tools
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan, schedules
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.coordinator import SwitcherCloudCoordinator

BOILERS = ("01A1", "01A7", "030B", "030F", "0317")
ROW = {
    "did_int": 42,
    "device_type": "030B",
    "family": "plug",
    "device_pwd": "placeholder",
    "owner": True,
    "online": True,
    "boiler": True,
    "dmac": "02:11:22:33:44:55",
}
CFG = {
    "model": ROW["device_type"],
    "dmac": ROW["dmac"],
    "mode": "prefer_local",
    "host": "192.168.1.12",
    "device_id": "a121b3",
    "device_key": "0f",
    "token": None,
}
GUEST = {"DID": 42, "DMAC": ROW["dmac"], "DeviceType": ROW["device_type"], "UserType": 2}
BASE = {"config_entry_id": "test", "did": "42", "action": "list"}
DELETE = {"action": "delete", "timer_id": 2, "confirm": True}


def row(tid=2, *, enabled=1, days=0x82, start=1893456000):
    return schedules.S201.pack(tid, enabled, days, 1, start, start + 1800)


def response(*rows, op=6, status=0, count=None):
    body = b"".join(rows)
    inner = struct.pack("<BBHB", op, status, len(body) + 1, len(rows) if count is None else count)
    total = 40 + len(inner) + len(body) + 4
    header = b"\xfe\xf0" + struct.pack("<H", total) + bytes(36)
    return SwitcherGetSchedulesResponse(header + inner + body + bytes(4))


@pytest.fixture
def paired(hass, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"account": "example@example.test", "password": "unused"},
        options={"lan": {"42": CFG.copy()}},
    )
    entry.add_to_hass(hass)
    co = SwitcherCloudCoordinator(hass, entry)
    entry.runtime_data = co
    co.client = Mock(uid=4, login_rejected=False, auth_error=False)
    co.client.session_ready.return_value = True
    co.client.get_devices.return_value = [GUEST]
    co.data = {"42": ROW.copy()}
    co.lan.account = co.data
    api = AsyncMock()
    api.get_schedules.return_value = response(row())
    api.create_schedule.return_value = api.delete_schedule.return_value = SwitcherBaseResponse(
        b"ok"
    )
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = api
    monkeypatch.setattr(lan, "SwitcherApi", factory)
    monkeypatch.setattr(lan, "VERIFY_DELAYS", (0, 0))
    monkeypatch.setattr(lan, "_observe", AsyncMock(return_value={"auto_shutdown_s": 3600}))
    yield co, api
    co.client.send_control.assert_not_called()
    co.client.send_control_single.assert_not_called()
    co.client.read_control.assert_not_called()
    co.stop_realtime()


@pytest.fixture
def interval(monkeypatch):
    # Give the library a stable host-local date without changing HA's time zone.
    start = (datetime.now() + timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
    clock = SimpleNamespace(
        strftime=lambda fmt, when=None: time.strftime(fmt, when or start.timetuple()),
        strptime=time.strptime,
        mktime=time.mktime,
        localtime=time.localtime,
    )
    monkeypatch.setattr(tools, "time", clock)
    return {
        "action": "create",
        "confirm": True,
        "start": start.astimezone(UTC).isoformat(),
        "end": (start + timedelta(minutes=30)).astimezone(UTC).isoformat(),
        "days": ["mon", "sun"],
    }


def call(co, **params):
    return schedules._manage(co, schedules.SCHEMA({**BASE, "transport": "local", **params}))


@pytest.mark.parametrize("code", (*BOILERS, "01A8"))
async def test_list_keeps_absolute_times_and_disabled_slots(paired, code):
    co, api = paired
    co.data["42"].update(device_type=code, boiler=code in BOILERS)
    co.lan.bindings["42"]["model"] = code
    api.get_schedules.return_value = response(row(enabled=0), row(3, days=0))
    result = await call(co)
    assert result["transport"] == "local"
    first, second = result["schedules"]
    assert first == {
        "timer_id": 2,
        "name": "",
        "enabled": False,
        "days": ["mon", "sun"],
        "start": "2030-01-01T00:00:00+00:00",
        "end": "2030-01-01T00:30:00+00:00",
        "value": 1,
    }
    assert not second["days"]
    assert api.get_schedules.await_count == 1
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("days", [[], ["mon", "sun"]])
@pytest.mark.parametrize("code", BOILERS)
async def test_accurate_local_creation_with_fresh_limit_and_readback(paired, interval, code, days):
    co, api = paired
    co.data["42"].update(device_type=code, auto_shutdown_s=60)
    co.lan.bindings["42"]["model"] = code
    co.lan.cloud_available = False
    previous = row(enabled=0)
    added = row(
        3,
        start=int(datetime.fromisoformat(interval["start"]).timestamp()),
        days=0x82 if days else 0,
    )
    api.get_schedules.side_effect = [
        response(previous),
        response(previous),
        response(previous, added),
    ]
    result = await call(co, **{**interval, "days": days})
    assert result["verified"] is True and result["transport"] == "local"
    assert result["schedules"][1]["start"] == interval["start"]
    api.create_schedule.assert_awaited_once_with(
        "12:00", "12:30", {Days.MONDAY, Days.SUNDAY} if days else set()
    )
    co.client.get_devices.assert_not_called()
    api.delete_schedule.assert_not_awaited()


async def test_shared_local_delete_requires_current_access_and_fresh_read(paired):
    co, api = paired
    co.data["42"]["owner"] = False
    api.get_schedules.side_effect = [response(row()), response(row()), response()]
    assert await call(co, **DELETE) == {"verified": True, "transport": "local", "schedules": []}
    assert co.client.get_devices.call_count >= 2
    api.delete_schedule.assert_awaited_once_with("2")
    api.create_schedule.assert_not_awaited()


@pytest.mark.parametrize("change", ["identity", "binding", "removed", "session", "share"])
async def test_no_dispatch_after_access_or_target_changes(paired, change):
    co, api = paired
    co.data["42"]["owner"] = False

    async def revoke():
        if change == "identity":
            co.data["42"]["dmac"] = "02:11:22:33:44:66"
        elif change == "binding":
            co.lan.bindings["42"]["host"] = "10.0.0.15"
        elif change == "removed":
            co.lan.account = {}
        elif change == "session":
            co.client.login_rejected = True
        else:
            co.client.get_devices.return_value = []
        return response(row())

    api.get_schedules.side_effect = revoke
    with pytest.raises(HomeAssistantError):
        await call(co, **DELETE)
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("bad", ["guest_offline", "missing", "s216", "wrong_mac", "mixed", "auth"])
async def test_list_does_not_contact_unavailable_or_unsupported_target(paired, bad):
    co, api = paired
    if bad == "guest_offline":
        co.data["42"]["owner"] = False
        co.lan.cloud_available = False
    elif bad == "missing":
        co.lan.bindings.clear()
    elif bad == "s216":
        co.data["42"].update(device_type="0321", family="on_wall")
    elif bad == "wrong_mac":
        co.lan.bindings["42"]["dmac"] = "02:11:22:33:44:99"
    elif bad == "mixed":
        co.data["42"].update(device_type="0F04", family="mix")
    else:
        co.client.auth_error = True
    with pytest.raises(HomeAssistantError):
        await call(co)
    api.get_schedules.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {**DELETE, "confirm": False},
        {**DELETE, "timer_id": 3},
        {**DELETE, "action": "update", "enabled": True},
    ],
)
async def test_unconfirmed_or_unsupported_edits_never_fall_back(paired, params):
    co, api = paired
    with pytest.raises(ServiceValidationError):
        await call(co, **params)
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


async def test_no_truncated_delete_id(paired):
    co, api = paired
    api.get_schedules.return_value = response(row(13))
    with pytest.raises(ServiceValidationError):
        await call(co, **{**DELETE, "timer_id": 13})
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("changed", [True, False])
async def test_delete_checks_ui_review_even_if_slot_was_reused(paired, changed):
    co, api = paired
    selected = (await call(co))["schedules"][0]
    api.get_schedules.side_effect = [response(row(enabled=int(not changed))), response(row(enabled=int(not changed))), response()]
    args = schedules.SCHEMA({**BASE, **DELETE, "transport": "local"})
    request = schedules._manage(co, args, reviewed=selected)
    if changed:
        with pytest.raises(ServiceValidationError) as exc:
            await request
        assert exc.value.translation_key == "stale"
        api.delete_schedule.assert_not_awaited()
    else:
        assert (await request)["verified"] is True
        api.delete_schedule.assert_awaited_once_with("2")


@pytest.mark.parametrize(
    "problem", ["cap", "unknown", "duplicate", "full", "plug"]
)
async def test_reject_unrepresentable_or_unsafe_create(paired, interval, problem):
    co, api = paired
    if problem == "cap":
        lan._observe.return_value = {"auto_shutdown_s": 600}
    elif problem == "unknown":
        lan._observe.return_value = {}
    elif problem == "duplicate":
        start = int(datetime.fromisoformat(interval["start"]).timestamp())
        api.get_schedules.return_value = response(row(start=start))
    elif problem == "full":
        api.get_schedules.return_value = response(*(row(i, enabled=0) for i in range(8)))
    else:
        co.data["42"].update(device_type="01A8", boiler=False)
        co.lan.bindings["42"]["model"] = "01A8"
    with pytest.raises(HomeAssistantError):
        await call(co, **interval)
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize(
    "issue", ["truncated", "duplicate", "status", "wrong_op", "mismatched", "failed"]
)
async def test_malformed_preflight_rejects_local_edit(paired, issue):
    co, api = paired
    if issue == "truncated":
        api.get_schedules.return_value = response(row(), count=2)
    elif issue == "duplicate":
        api.get_schedules.return_value = response(row(), row())
    elif issue == "status":
        api.get_schedules.return_value = response(row(), status=1)
    elif issue == "wrong_op":
        api.get_schedules.return_value = response(row(), op=7)
    elif issue == "mismatched":
        api.get_schedules.return_value.schedules.clear()
    else:
        api.get_schedules.side_effect = TimeoutError("private")
    with pytest.raises(HomeAssistantError) as exc:
        await call(co, **DELETE)
    assert "private" not in str(exc.value)
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("issue", ["timeout", "empty_ack", "stale", "changed", "verify_timeout"])
async def test_never_replay_unconfirmed_mutation(paired, issue):
    co, api = paired
    if issue == "timeout":
        api.delete_schedule.side_effect = TimeoutError("private")
    elif issue == "empty_ack":
        api.delete_schedule.return_value = SwitcherBaseResponse(b"")
    elif issue == "changed":
        api.get_schedules.side_effect = [response(row(), row(3)), response(row(), row(3)), response(), response()]
    elif issue == "verify_timeout":
        api.get_schedules.side_effect = [response(row()), response(row()), TimeoutError(), TimeoutError()]
    with pytest.raises(HomeAssistantError) as exc:
        await call(co, **DELETE)
    assert "private" not in str(exc.value) and exc.value.translation_key == "lan_uncertain"
    api.delete_schedule.assert_awaited_once_with("2")
    api.create_schedule.assert_not_awaited()


def extended(api):
    api._login.return_value = ("00000000", SimpleNamespace(session_id="01020304", successful=True))
    api._send_packet.return_value = b"ack"


@pytest.mark.parametrize("code", (*BOILERS, "01A8"))
@pytest.mark.parametrize("enabled", [False, True])
async def test_future_date_and_enable_bit_preserved(paired, interval, code, enabled):
    co, api = paired
    extended(api)
    co.data["42"].update(device_type=code, boiler=code in BOILERS)
    co.lan.bindings["42"]["model"] = code
    start = datetime.fromisoformat(interval["start"]) + timedelta(days=1)
    stamp = int(start.timestamp())
    interval.update(start=start.isoformat(), enabled=enabled)
    if code in BOILERS:
        interval["end"] = (start + timedelta(minutes=30)).isoformat()
        entry = row(3, enabled=int(enabled), start=stamp)
    else:
        interval.pop("end")
        interval["value"] = 0
        entry = schedules.S201.pack(3, int(enabled), 0x82, 0, stamp, 0)
    api.get_schedules.side_effect = [response(), response(), response(entry)]
    result = await call(co, **interval)
    assert result["verified"] is True and result["schedules"][0]["enabled"] is enabled
    assert result["schedules"][0]["start"] == start.isoformat()
    api._send_packet.assert_awaited_once()
    frame = bytes.fromhex(api._send_packet.await_args.args[1])
    assert frame[80:] == b"\x03\x0c\x00\xff" + entry[1:12]
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("code", (*BOILERS, "01A8"))
@pytest.mark.parametrize("tid", [0, 2])
async def test_update_in_place_preserves_other_slots(paired, code, tid):
    co, api = paired
    extended(api)
    co.data["42"].update(device_type=code, boiler=code in BOILERS)
    co.lan.bindings["42"]["model"] = code
    old, change = (
        (row(tid), row(tid, enabled=0)) if code in BOILERS else
        tuple(schedules.S201.pack(tid, flag, 0x82, 1, 1893456000, 0) for flag in (1, 0))
    )
    api.get_schedules.side_effect = [response(old, row(3)), response(old, row(3)), response(change, row(3))]
    result = await call(co, action="update", timer_id=tid, enabled=False, confirm=True)
    assert result["verified"] and not result["schedules"][0]["enabled"]
    api._send_packet.assert_awaited_once()
    frame = bytes.fromhex(api._send_packet.await_args.args[1])
    assert frame[80:] == b"\x07\x0c\x00" + change[:12]
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("issue", ["stale", "cap", "same", "other", "moved", "expired", "auth"])
async def test_update_fails_closed_on_stale_review_or_unexpected_change(paired, issue):
    co, api = paired
    extended(api)
    args = schedules.SCHEMA({
        **BASE, "transport": "local", "action": "update", "timer_id": 2,
        "enabled": issue != "same", "confirm": True,
    })
    old = row(enabled=0)
    reviewed = schedules._parse(schedules.Family.PLUG, response(old).unparsed_response[40:-4])[0].public()
    if issue == "stale":
        reviewed["enabled"] = True
    elif issue == "cap":
        lan._observe.return_value = {"auto_shutdown_s": 600}
    elif issue == "expired":
        async def change_config():
            co.lan.bindings.clear()
            return "00000000", SimpleNamespace(session_id="01020304", successful=True)

        api._login.side_effect = change_config
    elif issue == "auth":
        api._login.return_value = ("00000000", SimpleNamespace(successful=False))
    after = response(row(4), row(3, days=2)) if issue == "moved" else response(row(), row(3, enabled=0, days=2))
    api.get_schedules.side_effect = [response(old, row(3, days=2)), response(old, row(3, days=2)), after, after]
    with pytest.raises(HomeAssistantError):
        await schedules._manage(co, args, reviewed=reviewed)
    assert api._send_packet.await_count == int(issue in ("other", "moved"))
    api.create_schedule.assert_not_awaited()
    api.delete_schedule.assert_not_awaited()


@pytest.mark.parametrize("reused", [False, True])
async def test_create_with_slot_zero_already_in_use(paired, interval, reused):
    co, api = paired
    extended(api)
    interval["enabled"] = False
    existing = row(0)
    stamp = int(datetime.fromisoformat(interval["start"]).timestamp())
    new = row(0 if reused else 1, start=stamp, enabled=0)
    after = response(new) if reused else response(existing, new)
    api.get_schedules.side_effect = [response(existing), response(existing), after, after]
    if reused:
        with pytest.raises(HomeAssistantError) as exc:
            await call(co, **interval)
        assert exc.value.translation_key == "lan_uncertain"
    else:
        result = await call(co, **interval)
        assert result["verified"] and len(result["schedules"]) == 2
    api._send_packet.assert_awaited_once()
    assert bytes.fromhex(api._send_packet.await_args.args[1])[80:84] == b"\x03\x0c\x00\xff"
    api.delete_schedule.assert_not_awaited()


async def test_slot_replaced_during_preflight_is_never_deleted(paired):
    co, api = paired
    api.get_schedules.side_effect = [response(row()), response(row(enabled=0))]
    with pytest.raises(HomeAssistantError) as error:
        await call(co, **DELETE)
    assert error.value.translation_key == "stale"
    api.delete_schedule.assert_not_awaited()
    api._send_packet.assert_not_called()
