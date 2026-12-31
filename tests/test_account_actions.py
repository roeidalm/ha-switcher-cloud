"""Static and mocked checks. Never connect to the vendor or a Switcher."""

import json
import struct
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.switcher_cloud import account as ac
from custom_components.switcher_cloud import account_actions as actions
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherClient, build_packet
from custom_components.switcher_cloud.const import DOMAIN

ADDRESS = "guest@example.invalid"
OWNER = {"DID": "71", "UserType": 1}
GUEST = {"DID": "71", "UserType": "2"}


def reply(cmd, body=b"", code=0):
    return {"cmd": cmd, "body": body, "errcode": code}


def users(*roles):
    return reply(
        0x1305,
        bytes([len(roles)])
        + b"".join(
            struct.pack("<I32s32sB", uid, ADDRESS.encode(), b"name", role) for uid, role in roles
        ),
    )


@pytest.fixture
def client():
    c = Mock(spec=SwitcherClient)
    c.uid = 18
    c.session = 99
    c.get_devices.return_value = [OWNER, {"DID": 72, "UserType": "1"}]
    return c


def test_invite_one_batch(client):
    client.request.return_value = reply(0x1301)
    ac.share_many(client, (72, 71), ADDRESS)
    client.get_devices.assert_called_once()
    client.request.assert_called_once_with(
        0x1301,
        struct.pack("<IB32sBII", 18, 3, ADDRESS.encode(), 2, 72, 71),
        version=b"\x02\x32",
        control=0x100,
        relation_id=bytes(6),
        encrypted=True,
    )


@pytest.mark.parametrize("dids", [(), (1, 71), (71, 71), (True,), (0,), tuple(range(1, 257))])
def test_unsafe_batch(client, dids):
    with pytest.raises(ac.StaleSelection):
        ac.share_many(client, dids, ADDRESS)
    client.request.assert_not_called()


def test_mixed_circuit_roles_block_batch_and_leave(client):
    client.get_devices.return_value = [OWNER, GUEST]
    for operation in (
        lambda: ac.share_many(client, (71,), ADDRESS),
        lambda: ac.leave_shared(client, 71),
    ):
        with pytest.raises(ac.StaleSelection):
            operation()
    client.request.assert_not_called()


def test_leave_guest_only(client):
    client.get_devices.return_value = [GUEST]
    client.request.side_effect = [users((8, 1), (18, 2)), reply(0x1306)]
    ac.leave_shared(client, 71)
    assert client.get_devices.call_count == 2
    assert [call.args[0] for call in client.request.call_args_list] == [0x1305, 0x1306]
    client.request.assert_called_with(
        0x1306, struct.pack("<IBI", 18, 1, 71), relation_id=struct.pack("<I2x", 71), encrypted=False
    )


@pytest.mark.parametrize(
    "roster",
    [
        users((8, 1)),
        users((18, 1)),
        users((18, 2)),
        users((8, 1), (18, 0)),
        users((8, 1), (18, 1)),
        users((8, 1), (18, 2), (18, 2)),
        reply(0x1305, code=8),
        reply(0x1305, b"\x02"),
    ],
)
def test_incomplete_or_unverified_roster_cannot_leave(client, roster):
    client.get_devices.return_value = [GUEST]
    client.request.return_value = roster
    with pytest.raises(SwitcherApiError):
        ac.leave_shared(client, 71)
    assert [call.args[0] for call in client.request.call_args_list] == [0x1305]


@pytest.mark.parametrize("role", [1, 3, 0, None, True])
def test_never_remove_owner_or_unrecognized_role(client, role):
    client.get_devices.return_value = [{"DID": 71, "UserType": role}]
    with pytest.raises(ac.StaleSelection):
        ac.leave_shared(client, 71)
    client.request.assert_not_called()


def test_role_change_before_exit_and_unauthorized_roster(client):
    client.get_devices.side_effect = [[GUEST], [OWNER], [GUEST]]
    client.request.return_value = users((8, 1), (18, 2))
    with pytest.raises(ac.StaleSelection):
        ac.leave_shared(client, 71)
    with pytest.raises(ac.StaleSelection):
        ac.members(client, 71)
    client.request.assert_called_once()


def test_nickname_confirmed_utf8_length(client):
    client.request.return_value = reply(0x1202)
    with patch.object(ac.time, "time", return_value=1800000000):
        ac.set_nickname(client, "דנה")
    client.request.assert_called_once_with(
        0x1202,
        struct.pack("<BIH", 2, 1800000000, 6) + "דנה".encode(),
        version=b"\x02\x32",
        control=0x100,
        relation_id=bytes(6),
        encrypted=True,
    )


def test_reset_uses_email_and_preserves_leading_zeroes():
    with patch.object(ac, "_prelogin") as send:
        ac.request_reset_code(ADDRESS)
        send.assert_called_once_with(0x1106, struct.pack("<BBH32s", 2, 2, 972, ADDRESS.encode()))
        ac.reset_password(ADDRESS, "001201", "offline1")
        send.assert_called_with(
            0x1105, struct.pack("<B32s32s6s", 2, ADDRESS.encode(), b"offline1", b"001201")
        )
        for code in ("123", "abcdef", "0000012", "１２３４５６"):
            with pytest.raises(ValueError):
                ac.reset_password(ADDRESS, code, "offline1")
        assert send.call_count == 2


def test_prelogin_never_retries_or_logs_in():
    with patch.object(ac.socket, "create_connection") as create:
        sock = create.return_value
        packet = build_packet(0x1106, b"", 999, 0)
        sock.recv.side_effect = [packet[:40], packet[40:]]
        with pytest.raises(SwitcherApiError):
            ac.request_reset_code(ADDRESS)
        sock.sendall.assert_called_once()
        assert sock.sendall.call_args.args[0][4:8] == b"\x02\x32\x06\x11"
        sock.close.assert_called_once()


@pytest.fixture
def service(hass, client, monkeypatch):
    co = Mock(client=client, hass=hass)
    co.config_entry.unique_id = "switcher_18"
    co.async_refresh = AsyncMock()
    co.data = {}
    monkeypatch.setattr(actions, "coordinator_for", Mock(return_value=co))
    actions.register_account_actions(hass)

    async def run(action, context=None, **fields):
        return await hass.services.async_call(
            DOMAIN,
            action,
            {"config_entry_id": "entry", **fields},
            context=context,
            blocking=True,
            return_response=True,
        )

    return run


async def test_roster_and_admin_only(service, client, hass):
    client.request.return_value = users((18, 1), (80, 2))
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await service("list_device_members", did="71", context=Context(user_id=user.id))
    client.request.assert_not_called()
    data = await service("list_device_members", did="71")
    assert [row["role"] for row in data["members"]] == [1, 2]
    assert [row["is_self"] for row in data["members"]] == [True, False]


@pytest.mark.parametrize(
    "action,fields",
    [
        ("leave_shared_device", {"did": 71, "confirm_did": 72}),
        ("share_devices", {"devices": [71], "email": "bad"}),
        ("set_nickname", {"nickname": " "}),
        ("sort_groups", {"groups": [5, 5]}),
        ("sort_devices", {"group_id": 0, "devices": [{"did": 71, "line_no": 0}] * 2}),
    ],
)
async def test_no_write_with_invalid_confirmation_or_fields(service, client, action, fields):
    for confirm in (False, True):
        with pytest.raises(ServiceValidationError):
            await service(action, confirm=confirm, **fields)
    with pytest.raises(vol.Invalid):
        await service(action, confirm="true", **fields)
    client.request.assert_not_called()


async def test_reorder_groups(service, client):
    client.request.side_effect = [reply(0x1517, b'[{"GroupID":8},{"GroupID":7}]'), reply(0x1516)]
    result = await service("sort_groups", groups=["7", "8"], confirm=True)
    assert result["acknowledged"]
    command, body = client.request.call_args.args
    assert command == 0x1516
    assert json.loads(body) == [{"groupID": 7, "sortNo": 1}, {"groupID": 8, "sortNo": 2}]


async def test_sort_preserves_circuits_and_group(service, client):
    client.get_devices.return_value = [
        {"DID": 7, "GroupID": 1, "LineNo": 1},
        {"DID": 7, "GroupID": 1, "LineNo": 2},
        {"DID": 8, "GroupID": 2, "LineNo": 0},
    ]
    lines = [{"did": 7, "line_no": n} for n in (2, 1)]
    client.request.return_value = reply(0x1308)
    with pytest.raises(ServiceValidationError):
        await service(
            "sort_devices", devices=[*lines, {"did": 8, "line_no": 0}], group_id=1, confirm=True
        )
    client.request.assert_not_called()
    await service("sort_devices", devices=lines, group_id=1, confirm=True)
    command, body = client.request.call_args.args
    assert command == 0x1308
    assert json.loads(body) == [
        {"DID": 7, "lineNo": 2, "sortNo": 1, "groupID": 1},
        {"DID": 7, "lineNo": 1, "sortNo": 2, "groupID": 1},
    ]


async def test_browse_breeze_profiles_locally(service, client):
    result = await service("breeze_profile", query="elec", limit=1)
    assert result["total"] > 1 and result["next_offset"] == 1
    first = result["profiles"][0]["id"]
    second = await service("breeze_profile", query="ELEC", offset=1, limit=1)
    assert second["profiles"][0]["id"] != first
    details = await service("breeze_profile", query="ELEC7022")
    (profile,) = details["profiles"]
    assert profile["id"] == "ELEC7022" and profile["separate_swing"] is True
    assert profile["modes"]["cool"]["temperature_control"]
    assert "IRWaveList" not in repr(details) and "HexCode" not in repr(details)
    assert (await service("breeze_profile", query="no_match_xyz"))["total"] == 0
    with pytest.raises(vol.Invalid):
        await service("breeze_profile", query="../invalid")
    assert not client.mock_calls


@pytest.mark.parametrize("remote,known", [("ELEC7022", True), ("ABC00000", False), (None, None)])
async def test_cached_remote_only(service, client, hass, remote, known):
    co = actions.coordinator_for(hass, "entry")
    co.data = {
        "55": {"did_int": 55, "device_type": "0e01", "family": "aircon", "remote_id": remote}
    }
    result = await service("breeze_profile", did=55)
    assert result["reported_id"] == remote and result["supported"] is known
    assert "profiles" not in result
    assert bool(result["current_profile"]) == bool(known)
    co.data["55"]["family"] = "plug"
    with pytest.raises(ServiceValidationError):
        await service("breeze_profile", did=55)
    assert not client.mock_calls


def test_no_placeholder_temperature_ranges():
    for profile in actions._profiles().values():
        lo, hi = profile["min_celsius"], profile["max_celsius"]
        assert (lo is None and hi is None) or lo <= hi
