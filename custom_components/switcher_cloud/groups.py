"""Admin actions for the Switcher account's device groups."""

from __future__ import annotations

import asyncio
import json
import struct
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .account import StaleSelection, checked_request
from .api import HEADER_LEN, SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import DOMAIN
from .devices import model_code
from .management import coordinator_for

LIST_GROUPS = 0x1517
SAVE_GROUP = 0x1518
DELETE_GROUP = 0x1514


def _integer(value: Any) -> int:
    """IDs are decimal. Never truncate floats or turn a boolean into a device ID."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("Invalid Switcher identifier")


def _name(value: str) -> str:
    value = value.strip()
    if not value.isprintable() or not 1 <= len(value.encode()) <= 32:
        raise vol.Invalid("Group names must be 1 to 32 UTF-8 bytes")
    return value


SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
        vol.Required("action"): vol.In(["list_devices", "list", "create", "update", "delete"]),
        vol.Optional("group_id"): vol.All(_integer, vol.Range(min=1, max=65535)),
        vol.Optional("name"): vol.All(str, _name),
        vol.Optional("members"): [
            {
                vol.Required("did"): vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF)),
                vol.Required("line_no"): vol.All(_integer, vol.Range(min=0, max=255)),
            }
        ],
        vol.Optional("confirm", default=False): bool,
    }
)


def _invalid(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _groups(client: SwitcherClient) -> dict[int, dict]:
    """0x1517 contains group metadata. Membership comes from the 0x1343 rows."""
    body = checked_request(client, LIST_GROUPS, b"")
    groups = {}
    try:
        rows = json.loads(body)
        if not isinstance(rows, list):
            raise TypeError
        for row in rows:
            gid = _integer(row["GroupID"])
            name = row.get("GroupName") or ""
            if gid in groups or not 0 <= gid <= 65535 or not isinstance(name, str):
                raise ValueError
            groups[gid] = {
                "group_id": gid,
                "name": name,
                "group_type": _integer(row.get("GroupType") or 0),
                "sort_no": _integer(row.get("SortNo") or 0),
                "members": [],
            }
    except (KeyError, TypeError, ValueError, RecursionError):
        raise SwitcherApiError("Invalid group list") from None
    return groups


def _devices(client: SwitcherClient) -> dict[tuple[int, int], dict]:
    """Only return fields needed to identify devices and select exact panel lines."""
    devices = {}
    for row in client.get_devices():
        try:
            did = _integer(row["DID"])
            line = _integer(row.get("LineNo") or 0)
            key = (did, line)
            if key in devices or not (1 <= did <= 0xFFFFFFFF and 0 <= line <= 255):
                raise ValueError
            devices[key] = {
                "did": did,
                "line_no": line,
                "name": row["DeviceName"] if isinstance(row.get("DeviceName"), str) else "",
                "device_type": model_code(row.get("DeviceType")),
                "group_id": _integer(row.get("GroupID") or 0),
                "sort_no": _integer(row.get("SortNo") or 0),
                "online": str(row.get("OnlineStatus")) == "1",
            }
        except (KeyError, TypeError, ValueError):
            raise SwitcherApiError("Invalid device list") from None
    return devices


def _manage(client: SwitcherClient, data: Mapping[str, Any]) -> dict:
    """Run one admin operation, rechecking group and device identities before writing."""
    action = data["action"]
    gid = data.get("group_id", 0)
    if (action in ("update", "delete")) != bool(gid):
        raise _invalid("group_fields")
    if action in ("create", "update"):
        if "name" not in data or "members" not in data:
            raise _invalid("group_fields")
    elif "name" in data or "members" in data:
        raise _invalid("group_fields")
    if gid and not data["confirm"]:
        raise _invalid("group_confirm")
    if action == "list_devices":
        return {"devices": list(_devices(client).values())}

    groups = _groups(client)
    if gid and gid not in groups:
        raise StaleSelection
    if action == "delete":
        result = checked_request(client, DELETE_GROUP, struct.pack("<IH", client.uid, gid))
        # The legacy delete reply can include a status and a length-prefixed message.
        if result and (
            len(result) < 3 or result[0] or len(result) != 3 + int.from_bytes(result[1:3], "little")
        ):
            raise SwitcherApiError("Group removal not acknowledged")
        return {"acknowledged": True}

    devices = _devices(client)
    if action == "list":
        for dev in sorted(devices.values(), key=lambda row: row["sort_no"]):
            if group := groups.get(dev["group_id"]):
                group["members"].append({"did": dev["did"], "line_no": dev["line_no"]})
        return {"groups": sorted(groups.values(), key=lambda row: row["sort_no"])}

    if any(g["name"] == data["name"] and g["group_id"] != gid for g in groups.values()):
        raise _invalid("group_duplicate")
    members = []
    seen = set()
    for index, item in enumerate(data["members"], start=1):
        key = (item["did"], item["line_no"])
        if key not in devices:
            raise StaleSelection
        if key in seen:
            raise _invalid("group_fields")
        seen.add(key)
        if devices[key]["group_id"] and not data["confirm"]:
            raise _invalid("group_confirm")
        members.append({"DID": key[0], "lineNo": key[1], "sortNo": index})
    # OGEUpdateGroupModelV2 uses lower camel case except for ICO and DID.
    # The app sends an empty icon and groupID zero when creating a group.
    body = json.dumps(
        {"groupID": gid, "groupName": data["name"], "ICO": "", "devList": members},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    if len(body) + HEADER_LEN + 4 > 0xFFFF:
        raise _invalid("group_fields")
    checked_request(client, SAVE_GROUP, body)
    return {"acknowledged": True}


@callback
def register_groups(hass: HomeAssistant) -> None:
    """Serialize membership changes per account, including their preflight reads."""
    locks: dict[str, asyncio.Lock] = {}

    async def handle(call: ServiceCall) -> dict:
        entry_id = call.data["config_entry_id"]
        async with locks.setdefault(entry_id, asyncio.Lock()):
            co = coordinator_for(hass, entry_id)
            try:
                return await hass.async_add_executor_job(_manage, co.client, call.data)
            except StaleSelection as exc:
                raise _invalid("stale") from exc
            except SwitcherAuthError as exc:
                co.config_entry.async_start_reauth(hass)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from exc
            except (SwitcherApiError, OSError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="account_failed"
                ) from exc

    async_register_admin_service(
        hass, DOMAIN, "manage_groups", handle, SCHEMA, SupportsResponse.OPTIONAL
    )

    from .group_control import register_group_control

    register_group_control(hass, locks)
