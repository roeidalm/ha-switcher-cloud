"""Synthetic timer list frames and HA actions. No account or LAN required."""

from __future__ import annotations

import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.exceptions import ServiceValidationError

from custom_components.switcher_cloud import api
from custom_components.switcher_cloud import schedules as sc
from custom_components.switcher_cloud.devices import Family

START = 1_920_000_000
END = START + 1800
DAYS = 0x82  # Sunday + Monday
BASE = {"config_entry_id": "test", "did": "12", "action": "list"}


def reply(op, *rows):
    records = b"".join(rows)
    return struct.pack("<BBHB", op, 0, len(records) + 1, len(rows)) + records


def heat(tid=1, enabled=1, end=END):
    return struct.pack(
        "<BB32sBBBIIII", tid, 0, b"Hot water", enabled, DAYS, 1, START, end, 100, 999
    )


def plug(tid=1):
    return struct.pack("<BBBBIII", tid, 1, DAYS, 1, START, END, 100)


def panel(tid=1):
    return struct.pack("<B32sBBBIII", tid, b"Window", 1, DAYS, 70, START, 100, 999)


def breeze(tid=1):
    return struct.pack("<B32sBBI12sH", tid, b"Air", 1, DAYS, START, b"opaque", 7) + b"ir-code"


@pytest.mark.parametrize(
    ("family", "op", "row", "length"),
    [
        (Family.ON_WALL, 0x24, heat, 49),
        (Family.BATH_HEATER, 0x24, heat, 49),
        (Family.PLUG, 6, plug, 12),
        (Family.CURTAIN, 3, panel, 44),
        (Family.MIX, 3, panel, 44),
        (Family.AIRCON, 3, breeze, 60),
    ],
)
def test_parse_edit_layout_and_hidden_data(family, op, row, length):
    timers = sc._parse(family, reply(op, row(), row(2)))
    assert [timer.timer_id for timer in timers] == [1, 2]
    record = timers[0]
    assert record.public()["days"] == ["mon", "sun"]
    assert record.enabled and record.start == START
    assert "opaque" not in repr(record.public()) and "ir-code" not in repr(record.public())
    encoded = sc._encode(family, record)
    assert len(encoded) == length
    if family is Family.AIRCON:
        assert encoded == row()
    elif family is Family.PLUG:
        assert encoded == row()[:12]
    else:
        assert encoded[:-4] == row()[:-8]
    assert sc._parse(family, reply(op)) == []


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        reply(0x25, heat()),
        reply(0x24, heat(), heat()),
        reply(0x24, heat()[:-1]),
        reply(0x24, heat(enabled=2)),
        reply(0x24, heat()) + b"x",
        b"\x24\x01\x01\x00\x00",
    ],
)
def test_incomplete_or_contradictory_response_is_not_actionable(bad):
    with pytest.raises(api.SwitcherApiError):
        sc._parse(Family.ON_WALL, bad)


@pytest.mark.parametrize("value", ["2033-03-09T10:10", "not a date", "2033-03-09T10:10:59+02:00"])
def test_minute_precision_and_explicit_zone_required(value):
    with pytest.raises(vol.Invalid):
        sc.SCHEMA({**BASE, "start": value})


@pytest.mark.parametrize("push_first", [True, False])
@pytest.mark.parametrize("single", [True, False])
def test_push_reply_correlates_with_request_serial(push_first, single):
    c = api.SwitcherClient("test", "test")
    c._ready.set()
    c._listener = Mock()
    c._listener.is_alive.return_value = True
    c._on_push = Mock()
    c._sock = Mock()
    payload = reply(0x24, heat())

    def respond(pkt):
        request = api.parse_packet(pkt)
        assert request["cmd"] == 0x0201
        assert pkt[4:6] == (b"\x02\x32" if single else b"\x03\x05")
        assert pkt[16:18] == (b"\x00\x01" if single else b"\x00\x00")
        assert pkt[18:24] == struct.pack("<I2x", 12)
        serial = request["serial"]

        def push(inner_serial):
            return {
                "cmd": 0x0103,
                "serial": 92,
                "errcode": 0,
                "body": struct.pack("<HHIBH", 0x0201, inner_serial, 0, 3, len(payload)) + payload,
            }

        c._dispatch(push(serial + 1))
        ack = {"cmd": 0x0201, "serial": serial, "errcode": 0, "body": b""}
        for message in (push(serial), ack) if push_first else (ack, push(serial)):
            c._dispatch(message)

    c._sock.sendall.side_effect = respond
    assert c.read_control(12, b"example", timeout=0.5, single=single) == payload
    assert c._pending == {}
    c._on_push.assert_called_once()


@pytest.fixture
def co(hass, monkeypatch):
    monkeypatch.setattr(sc, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    info = {
        "family": "on_wall",
        "did_int": 12,
        "boiler": True,
        "device_pwd": "p",
        "line_no": 0,
        "online": True,
    }
    obj = SimpleNamespace(client=Mock(uid=15), hass=hass, require_device=Mock(return_value=info))
    obj.client.pwd_block.return_value = bytes(32)
    return obj


async def test_write_then_verify_even_when_first_read_is_stale(co):
    co.client.read_control.side_effect = [
        reply(0x24, heat()),
        reply(0x24, heat()),
        reply(0x24, heat(enabled=0)),
    ]
    result = await sc._manage(
        co,
        sc.SCHEMA({**BASE, "action": "update", "timer_id": 1, "enabled": False, "confirm": True}),
    )
    assert result["verified"] and not result["schedules"][0]["enabled"]
    co.client.send_control.assert_called_once()
    body, did = co.client.send_control.call_args.args
    assert did == 12
    assert body[40:43] == b"\x26\x31\x00"
    assert body[43:-4] == heat(enabled=0)[:-8]
    assert co.client.read_control.call_args.args[1][40:] == b"\x24\x00\x00"


async def test_panel_delete_addresses_only_requested_line(co):
    co.require_device.return_value.update(family="mix", line_no=3, line_type=12, boiler=False)
    co.client.read_control.side_effect = [reply(3, panel()), reply(3)]
    result = await sc._manage(
        co, sc.SCHEMA({**BASE, "action": "delete", "line_no": 3, "timer_id": 1, "confirm": True})
    )
    assert result == {"verified": True, "schedules": []}
    co.require_device.assert_called_with("12_L3")
    assert co.client.send_control.call_args.args[0][40:] == b"\x06\x02\x00\x03\x01"
    assert co.client.read_control.call_args.args[1][40:] == b"\x03\x01\x00\x03"


async def test_create_legacy_boiler_preserves_local_time_as_instant(co):
    co.require_device.return_value.update(family="plug")
    co.client.read_control.side_effect = [reply(6), reply(6, plug())]
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=2))
    result = await sc._manage(
        co,
        sc.SCHEMA(
            {
                **BASE,
                "action": "create",
                "confirm": True,
                "start": datetime.fromtimestamp(START, tz).isoformat(),
                "end": datetime.fromtimestamp(END, tz).isoformat(),
                "days": ["sun", "mon"],
            }
        ),
    )
    assert result["verified"]
    co.client.send_control_single.assert_called_once()
    assert co.client.send_control_single.call_args.kwargs == {"version": b"\x02\x32"}
    did, body = co.client.send_control_single.call_args.args
    assert did == 12 and body[40:] == b"\x03\x0c\x00\x00" + plug()[1:12]


async def test_never_replay_an_unconfirmed_change(co):
    co.client.read_control.return_value = reply(0x24, heat())
    with pytest.raises(api.SwitcherApiError, match="unconfirmed"):
        await sc._manage(
            co, sc.SCHEMA({**BASE, "action": "delete", "timer_id": 1, "confirm": True})
        )
    co.client.send_control.assert_called_once()


@pytest.mark.parametrize(
    "change",
    [
        {"action": "delete", "timer_id": 1},
        {"action": "delete", "timer_id": 2, "confirm": True},
        {"action": "create", "start": "2032-01-01T11:00+02:00", "confirm": True},
        {"action": "update", "timer_id": 1, "value": 1, "confirm": True},
        {"action": "update", "timer_id": 1, "enabled": False, "line_no": 1, "confirm": True},
    ],
)
async def test_invalid_inputs_never_send_control(co, change):
    co.client.read_control.return_value = reply(0x24, heat())
    with pytest.raises(ServiceValidationError):
        await sc._manage(co, sc.SCHEMA({**BASE, **change}))
    co.client.send_control.assert_not_called()
    co.client.send_control_single.assert_not_called()


@pytest.mark.parametrize("message", ["ack_error", "push_error"])
def test_rejected_device_read_fails_without_an_actionable_list(message):
    client = api.SwitcherClient("example", "synthetic")
    client._ready.set()
    client._listener = Mock()
    client._listener.is_alive.return_value = True
    client._sock = Mock()

    def reject(packet):
        serial = api.parse_packet(packet)["serial"]
        if message == "ack_error":
            client._dispatch({"cmd": 0x0201, "serial": serial, "errcode": 8, "body": b""})
        else:
            payload = reply(0x24, heat())
            client._dispatch(
                {
                    "cmd": 0x0103,
                    "serial": 99,
                    "errcode": 0,
                    "body": struct.pack("<HHIBH", 0x0201, serial, 0, 5, len(payload)) + payload,
                }
            )

    client._sock.sendall.side_effect = reject
    with pytest.raises(api.SwitcherApiError, match="errcode=8|device error 5"):
        client.read_control(12, b"example", timeout=0.5)
    assert not client._pending
    client._sock.sendall.assert_called_once()


async def test_breeze_new_timer_uses_paired_remote_and_preserves_signal_on_edit(co):
    st = co.require_device.return_value
    st.update(family="aircon", remote_id="ELEC7022", mode=4, fan=1, target_temp=24, boiler=False)
    options = {
        **BASE,
        "action": "create",
        "value": 1,
        "start": START,
        "ac_mode": "cool",
        "ac_temperature": 23,
        "ac_fan": "low",
        "confirm": True,
        "line_no": 0,
    }
    timer = await co.hass.async_add_executor_job(sc._updated, st, options, None)
    assert timer.remark == bytes([1, 4, 23, 1]) + bytes(8)
    assert timer.ir.startswith(b"NECX|")
    expected = sc._encode(Family.AIRCON, timer)
    co.client.read_control.side_effect = [reply(3), reply(3, b"\1" + expected[1:])]
    result = await sc._manage(co, options)
    assert result["verified"] and result["schedules"][0]["ac_temperature"] == 23
    assert co.client.send_control.call_args.args[0][43:] == expected
    # Editing the time without requesting a new signal works even without the DB.
    edited = sc._updated(st, {"start": START + 60}, timer)
    assert edited.ir == timer.ir and edited.remark == timer.remark


def test_disallow_toggle_only_ac_schedule(monkeypatch):
    monkeypatch.setattr(sc, "get_remote", lambda remote_id: SimpleNamespace(on_off_type=True))
    with pytest.raises(ServiceValidationError):
        sc._ac_signal({"remote_id": "toggle"}, {"value": 1})


async def test_ninth_schedule_refused_before_write(co):
    co.client.read_control.return_value = reply(0x24, *(heat(i) for i in range(8)))
    with pytest.raises(ServiceValidationError) as caught:
        await sc._manage(co, {
            "did": 12, "line_no": 0, "action": "create", "start": START, "end": END,
            "confirm": True,
        })
    assert caught.value.translation_key == "schedule_full"
    co.client.send_control.assert_not_called()


async def test_editor_checks_reviewed_schedule_at_commit(co):
    reviewed = sc._parse(Family.ON_WALL, reply(0x24, heat()))[0].public()
    co.client.read_control.return_value = reply(0x24, heat(enabled=0))
    with pytest.raises(ServiceValidationError) as caught:
        await sc._manage(co, sc.SCHEMA({**BASE, "action": "delete", "timer_id": 1,
                                        "confirm": True}), reviewed=reviewed)
    assert caught.value.translation_key == "stale"
    co.client.send_control.assert_not_called()


@pytest.mark.parametrize(
    "end,initial_limit,current_limit",
    [(0, 7200, 7200), (END, 900, 900), (END, 7200, 900)],
)
async def test_reenable_weekly_heat_rechecks_unchanged_interval(
    co, end, initial_limit, current_limit
):
    row = co.require_device.return_value
    co.require_device.side_effect = [
        {**row, "auto_shutdown_s": initial_limit},
        {**row, "auto_shutdown_s": current_limit},
    ]
    co.client.read_control.return_value = reply(0x24, heat(enabled=0, end=end))
    change = sc.SCHEMA({**BASE, "action": "update", "timer_id": 1, "enabled": True, "confirm": True})
    with pytest.raises(ServiceValidationError) as error:
        await sc._manage(co, change)
    assert error.value.translation_key == "schedule_fields"
    co.client.send_control.assert_not_called()
    co.client.send_control_single.assert_not_called()


async def test_disabling_over_limit_weekly_heat_is_still_allowed(co):
    co.require_device.return_value["auto_shutdown_s"] = 900
    co.client.read_control.side_effect = [reply(0x24, heat()), reply(0x24, heat(enabled=0))]
    change = sc.SCHEMA({**BASE, "action": "update", "timer_id": 1, "enabled": False, "confirm": True})
    result = await sc._manage(co, change)
    assert result["verified"] and result["schedules"][0]["enabled"] is False
    co.client.send_control.assert_called_once()
