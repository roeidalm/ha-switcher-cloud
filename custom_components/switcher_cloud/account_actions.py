"""Explicit administrator actions for one Switcher account. No relay commands."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import voluptuous as vol
from aioswitcher.api.remotes import BREEZE_REMOTE_DB_FPATH, SwitcherBreezeRemote
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .account import (
    Rejected,
    StaleSelection,
    _uid,
    checked_request,
    leave_shared,
    members,
    set_nickname,
    share_many,
    valid_email,
    valid_nickname,
)
from .api import HEADER_LEN, SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import DOMAIN
from .groups import _devices, _groups, _integer
from .management import coordinator_for

SORT_DEVICES = 0x1308
SORT_GROUPS = 0x1516
_ENTRY = {vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1))}
_WRITE = {**_ENTRY, vol.Required("confirm"): bool}
_DID = vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF))
_GROUP = vol.All(_integer, vol.Range(min=1, max=65535))
_LINE = {
    vol.Required("did"): _DID,
    vol.Required("line_no"): vol.All(_integer, vol.Range(min=0, max=255)),
}
SCHEMAS = {
    "breeze_profile": vol.Schema(
        {
            **_ENTRY,
            vol.Optional("did"): _DID,
            vol.Optional("query"): vol.All(str, vol.Match(r"^[a-zA-Z0-9_]{0,32}\Z")),
            vol.Optional("offset", default=0): vol.All(_integer, vol.Range(min=0)),
            vol.Optional("limit", default=10): vol.All(_integer, vol.Range(min=1, max=50)),
        }
    ),
    "list_device_members": vol.Schema({**_ENTRY, vol.Required("did"): _DID}),
    "share_devices": vol.Schema(
        {
            **_WRITE,
            vol.Required("devices"): vol.All([_DID], vol.Length(min=1, max=255)),
            vol.Required("email"): str,
        }
    ),
    "leave_shared_device": vol.Schema(
        {
            **_WRITE,
            vol.Required("did"): _DID,
            vol.Required("confirm_did"): _DID,
        }
    ),
    "set_nickname": vol.Schema({**_WRITE, vol.Required("nickname"): str}),
    "sort_groups": vol.Schema(
        {
            **_WRITE,
            vol.Required("groups"): vol.All([_GROUP], vol.Length(min=2)),
        }
    ),
    "sort_devices": vol.Schema(
        {
            **_WRITE,
            vol.Required("group_id"): vol.All(_integer, vol.Range(min=0, max=65535)),
            vol.Required("devices"): vol.All([_LINE], vol.Length(min=2)),
        }
    ),
}


@lru_cache(maxsize=1)
def _profiles() -> dict[str, dict]:
    """Index local library metadata once. Do not retain or expose waveforms."""
    database = json.loads(Path(BREEZE_REMOTE_DB_FPATH).read_text(encoding="utf-8"))
    profiles = {}
    for key, item in sorted(database.items()):
        if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", key) or not item.get("IRWaveList"):
            continue
        remote = SwitcherBreezeRemote(item)
        if not remote.supported_modes or key != remote.remote_id:
            continue
        # Some remotes have no temperature codes. The library then returns
        # its initial extrema (100, -100) instead of a temperature range.
        has_range = remote.min_temperature <= remote.max_temperature
        profiles[key] = {
            "id": key,
            "min_celsius": remote.min_temperature if has_range else None,
            "max_celsius": remote.max_temperature if has_range else None,
            "power_toggle": remote.on_off_type,
            "separate_swing": remote.separated_swing_command,
            "modes": {
                mode.name.lower(): {
                    "swing": features["swing"],
                    "temperature_control": features["temperature_control"],
                    "fan_levels": sorted(fan.name.lower() for fan in features["fan_levels"]),
                }
                for mode, features in remote.modes_features.items()
            },
        }
    return profiles


async def _breeze_profile(co, data: Mapping) -> dict:
    """Look up a cached Breeze and/or browse profiles without a cloud or device call."""

    def current() -> str | None:
        if "did" not in data:
            return None
        state = (co.data or {}).get(str(data["did"]), {})
        if (
            state.get("did_int") != data["did"]
            or state.get("family") != "aircon"
            or str(state.get("device_type")).upper() != "0E01"
            or not co.last_update_success
            or (not co.lan.cloud_available and state.get("owner") is not True)
        ):
            raise StaleSelection
        profile = state.get("remote_id")
        return (
            profile
            if isinstance(profile, str) and re.fullmatch("[A-Za-z0-9_]{1,8}", profile)
            else None
        )

    selected = current()
    try:
        profiles = await co.hass.async_add_executor_job(_profiles)
    except (ValueError, KeyError, TypeError, OSError):
        raise SwitcherApiError("Local profile catalog unavailable") from None
    if selected != current():
        raise StaleSelection
    result = {}
    if "did" in data:
        result.update(
            reported_id=selected,
            supported=selected in profiles if selected else None,
            current_profile=deepcopy(profiles.get(selected)),
        )
    if "query" in data or "did" not in data:
        query = data.get("query", "").upper()
        matched = [v for k, v in profiles.items() if query in k.upper()]
        start = data["offset"]
        end = start + data["limit"]
        result.update(
            total=len(matched),
            profiles=deepcopy(matched[start:end]),
            next_offset=end if end < len(matched) else None,
        )
    return result


def _sort(client: SwitcherClient, uid: int, action: str, data: Mapping) -> None:
    """Require an exact permutation, with no reassignment between groups."""
    if action == "sort_groups":
        groups = data["groups"]
        if len(set(groups)) != len(groups) or set(groups) != set(_groups(client)) - {0}:
            raise StaleSelection
        command = SORT_GROUPS
        rows = [{"groupID": gid, "sortNo": i} for i, gid in enumerate(groups, 1)]
    else:
        gid = data["group_id"]
        order = [(item["did"], item["line_no"]) for item in data["devices"]]
        current = {key for key, device in _devices(client).items() if device["group_id"] == gid}
        if len(set(order)) != len(order) or set(order) != current:
            raise StaleSelection
        command = SORT_DEVICES
        rows = [
            {"DID": did, "lineNo": line, "groupID": gid, "sortNo": i}
            for i, (did, line) in enumerate(order, 1)
        ]
    payload = json.dumps(rows, separators=(",", ":")).encode()
    if _uid(client) != uid or len(payload) + HEADER_LEN + 4 > 0xFFFF:
        raise StaleSelection
    checked_request(client, command, payload)


def _run(client: SwitcherClient, uid: int, action: str, data: Mapping) -> dict:
    if _uid(client) != uid:
        raise StaleSelection
    if action == "list_device_members":
        return {
            "members": [
                {
                    "uid": str(user.uid),
                    "nickname": user.nickname,
                    "email": user.account,
                    "role": user.role,
                    "is_self": user.uid == uid,
                }
                for user in members(client, data["did"])
            ]
        }
    if data.get("confirm") is not True:
        raise StaleSelection
    if action == "share_devices" and valid_email(data["email"].strip()):
        share_many(client, tuple(data["devices"]), data["email"].strip())
    elif action == "set_nickname" and valid_nickname(data["nickname"].strip()):
        set_nickname(client, data["nickname"].strip())
    elif action == "leave_shared_device" and data["confirm_did"] == data["did"]:
        leave_shared(client, data["did"])
    elif action in ("sort_groups", "sort_devices"):
        _sort(client, uid, action, data)
    else:
        raise StaleSelection
    return {"acknowledged": True}


@callback
def register_account_actions(hass: HomeAssistant) -> None:
    """Never publish the roster in state, events or diagnostics."""
    locks: dict[str, asyncio.Lock] = {}

    async def handle(call: ServiceCall) -> dict:
        entry_id = call.data["config_entry_id"]
        co = coordinator_for(hass, entry_id)
        client = co.client
        uid = client.uid
        async with locks.setdefault(entry_id, asyncio.Lock()):
            try:
                if (
                    coordinator_for(hass, entry_id) is not co
                    or co.client is not client
                    or co.config_entry.unique_id not in (None, f"switcher_{uid}")
                ):
                    raise StaleSelection
                if call.service == "breeze_profile":
                    result = await _breeze_profile(co, call.data)
                else:
                    result = await hass.async_add_executor_job(
                        _run, client, uid, call.service, call.data
                    )
                if (
                    co.client is not client
                    or client.uid != uid
                    or coordinator_for(hass, entry_id) is not co
                ):
                    raise StaleSelection
            except StaleSelection as exc:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="account_selection"
                ) from exc
            except SwitcherAuthError as exc:
                co.config_entry.async_start_reauth(hass)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from exc
            except Rejected as exc:
                key = (
                    "invite_unregistered"
                    if call.service == "share_devices" and exc.code == 5
                    else "account_failed"
                )
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key=key) from exc
            except (SwitcherApiError, OSError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="account_failed"
                ) from exc
            if call.service == "leave_shared_device":
                await co.async_refresh()
                result["removed"] = (
                    not any(st.get("did_int") == call.data["did"] for st in co.data.values())
                    if co.last_update_success and co.lan.cloud_available
                    else None
                )
            return result

    for name, schema in SCHEMAS.items():
        async_register_admin_service(
            hass,
            DOMAIN,
            name,
            handle,
            schema,
            SupportsResponse.ONLY
            if name in ("list_device_members", "breeze_profile")
            else SupportsResponse.OPTIONAL,
        )
