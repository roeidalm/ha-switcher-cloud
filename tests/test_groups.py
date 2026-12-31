"""Switcher group operations using a fake account and the Home Assistant service registry."""

import json
import struct
from unittest.mock import Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.switcher_cloud import groups
from custom_components.switcher_cloud.api import SwitcherAuthError
from custom_components.switcher_cloud.const import DOMAIN

MEMBERS = [{"did": 7, "line_no": 2}, {"did": 7, "line_no": 1}, {"did": 9, "line_no": 0}]


@pytest.fixture
def account(hass, monkeypatch):
    """Two shared circuits and an unnumbered boiler. One circuit belongs to a group."""
    cloud = Mock()
    cloud.client.uid = 456
    cloud.client.get_devices.return_value = [
        {
            "DeviceName": "A",
            "DeviceType": "0F02",
            "DID": "7",
            "LineNo": "1",
            "GroupID": "23",
            "VisitPwd": "secret",
            "DMAC": "sensitive",
            "WorkStatus": "not public",
        },
        {"DeviceName": "B", "DeviceType": "0F02", "DID": 7, "LineNo": 2, "OnlineStatus": 1},
        {"DeviceName": "C", "DeviceType": "0321", "DID": 9},
    ]
    cloud.groups = json.dumps(
        [
            {"GroupID": "23", "GroupName": "Salon", "SortNo": 2, "GroupType": 1, "Other": "secret"},
            {"GroupID": 22, "GroupName": "Office", "SortNo": 1, "GroupType": 1},
        ]
    ).encode()
    cloud.reply = b""
    cloud.writes = []

    def request(cmd, body, *, encrypted, relation_id):
        assert not encrypted and relation_id == bytes(6)
        if cmd == 0x1517:
            assert body == b""
            return {"cmd": cmd, "errcode": 0, "body": cloud.groups}
        cloud.writes.append((cmd, body))
        return {"cmd": cmd, "errcode": 0, "body": cloud.reply}

    cloud.client.request.side_effect = request
    monkeypatch.setattr(groups, "coordinator_for", lambda h, entry_id: cloud)
    groups.register_groups(hass)
    return cloud


async def call(hass, action, *, context=None, **data):
    return await hass.services.async_call(
        DOMAIN,
        "manage_groups",
        {"config_entry_id": "test", "action": action, **data},
        blocking=True,
        return_response=True,
        context=context,
    )


async def test_group_and_device_reads_only_expose_selected_fields(hass, account):
    result = await call(hass, "list_devices")
    assert result["devices"][0] == {
        "did": 7,
        "line_no": 1,
        "name": "A",
        "device_type": "0F02",
        "group_id": 23,
        "sort_no": 0,
        "online": False,
    }
    assert result["devices"][2]["line_no"] == 0
    assert not account.client.request.called
    result = await call(hass, "list")
    assert [g["group_id"] for g in result["groups"]] == [22, 23]
    assert result["groups"][1]["members"] == [{"did": 7, "line_no": 1}]
    assert "secret" not in str(result)
    assert not account.writes


@pytest.mark.parametrize(
    ("action", "kwargs", "gid"), [("create", {}, 0), ("update", {"group_id": "23"}, 23)]
)
async def test_ordered_groups_preserve_line_selection_and_utf8(hass, account, action, kwargs, gid):
    result = await call(hass, action, name="סלון", members=MEMBERS, confirm=True, **kwargs)
    assert result == {"acknowledged": True}
    [(cmd, body)] = account.writes
    assert cmd == 0x1518
    assert json.loads(body) == {
        "groupID": gid,
        "groupName": "סלון",
        "ICO": "",
        "devList": [
            {"DID": 7, "lineNo": 2, "sortNo": 1},
            {"DID": 7, "lineNo": 1, "sortNo": 2},
            {"DID": 9, "lineNo": 0, "sortNo": 3},
        ],
    }


async def test_delete_only_selected_group(hass, account):
    account.reply = b"\0\0\0"
    await call(hass, "delete", group_id=23, confirm=True)
    assert account.writes == [(0x1514, struct.pack("<IH", 456, 23))]


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("delete", {"group_id": 23}),
        ("delete", {"group_id": 999, "confirm": True}),
        ("delete", {"confirm": True}),
        ("update", {"group_id": 23, "name": "Changed", "members": []}),
        ("update", {"group_id": 23, "name": "Changed", "confirm": True}),
        ("create", {"name": "Shift", "members": MEMBERS}),
        ("create", {"name": "Office", "members": []}),
        ("create", {"name": "Repeated", "members": [MEMBERS[0]] * 2}),
        ("create", {"name": "Missing", "members": [{"did": 7, "line_no": 3}]}),
        ("create", {"name": "Other", "members": [{"did": 404, "line_no": 0}]}),
        ("create", {"name": "Oops", "group_id": 23, "members": [], "confirm": True}),
        ("list", {"group_id": 23}),
    ],
)
async def test_invalid_or_unconfirmed_changes_never_write(hass, account, action, fields):
    with pytest.raises(ServiceValidationError):
        await call(hass, action, **fields)
    assert not account.writes


@pytest.mark.parametrize(
    "fields",
    [
        {"group_id": 0},
        {"group_id": 65536},
        {"group_id": True},
        {"group_id": 23.2},
        {"name": "א" * 17},
        {"name": "   "},
        {"confirm": "true"},
        {"members": [{"did": "7"}]},
        {"members": [{"did": 7, "line_no": -1}]},
    ],
)
def test_schema_rejects_truncation(fields):
    with pytest.raises(vol.Invalid):
        groups.SCHEMA({"action": "create", "config_entry_id": "test", **fields})


@pytest.mark.parametrize("response", [b"{", b"{}", b'[{"GroupID":7},{"GroupID":7}]'])
async def test_malformed_current_group_list_prevents_mutation(hass, account, response):
    account.groups = response
    with pytest.raises(HomeAssistantError):
        await call(hass, "delete", group_id=7, confirm=True)
    assert not account.writes


async def test_server_rejects_delete(hass, account):
    account.reply = b"\1\0\0"
    with pytest.raises(HomeAssistantError):
        await call(hass, "delete", group_id=22, confirm=True)
    assert len(account.writes) == 1


async def test_admin_only(hass, account):
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await call(hass, "list", context=Context(user_id=user.id))
    assert not account.client.method_calls


async def test_reauth(hass, account):
    account.client.request.side_effect = SwitcherAuthError()
    with pytest.raises(HomeAssistantError):
        await call(hass, "list")
    account.config_entry.async_start_reauth.assert_called_once_with(hass)


@pytest.mark.parametrize(
    "case", ["ok", "drift", "mixed", "duplicate", "partial", "no_confirm", "unavailable", "unknown"]
)
async def test_reviewed_group_controls(hass, account, monkeypatch, case):
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.switcher_cloud import group_control as ctrl

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    monkeypatch.setattr(ctrl, "coordinator_for", lambda *_: account)
    rows = []
    states = {}
    members = []
    sent = []

    async def capture(call):
        sent.append(call.data["entity_id"])
        if case == "partial" and len(sent) == 2:
            raise HomeAssistantError("simulated communication failure")

    hass.services.async_register("switch", "turn_on", capture)
    for did in (33, 34):
        item = registry.async_get_or_create(
            "switch", DOMAIN, f"{DOMAIN}_{did}_power", config_entry=entry
        )
        # A stale HA entity on the second member must block the whole group,
        # even if the cached vendor rows still say both devices are online.
        state = case if did == 34 and case in {"unavailable", "unknown"} else "off"
        hass.states.async_set(item.entity_id, state)
        rows.append({"DID": did, "LineNo": 0, "GroupID": 23, "DeviceType": "030B"})
        states[str(did)] = {
            "family": "plug", "device_type": "030B", "boiler": True,
            "line_no": 0, "did_int": did, "online": True,
        }
        members.append({"did": did, "line_no": 0})
    account.client.get_devices.return_value = rows
    account.require_device.side_effect = states.__getitem__
    if case == "drift":
        rows.pop()
    if case == "mixed":
        states["34"]["boiler"] = False
    if case == "duplicate":
        members.append(members[0])
    payload = {"group_id": 23, "members": members, "config_entry_id": entry.entry_id,
               "command": "turn_on", "confirm": case != "no_confirm"}
    task = hass.services.async_call(
        DOMAIN, "control_group", payload, blocking=True, return_response=True
    )
    if case in ("ok", "partial"):
        result = await task
        assert len(sent) == 2 and len(set(sent)) == 2
        assert [r["result"] for r in result["results"]] == [
            "completed", "unconfirmed" if case == "partial" else "completed"
        ]
    else:
        with pytest.raises(ServiceValidationError):
            await task
        assert not sent
