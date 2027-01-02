"""Switcher device settings, light links and account report preferences.

The wire layouts and model dispatch below follow the app's settings screens.
See docs/settings.md for the static evidence and the scope of verification.
"""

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
from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import DOMAIN
from .coordinator import SwitcherCloudCoordinator
from .devices import (
    CURTAIN_LINE,
    LIGHT_LINE,
    Family,
    _head,
    body_plug_auto_shutdown,
    body_read_params,
    body_write_params,
    classify_line,
)
from .management import coordinator_for

INDICATORS = {Family.MIX: 0x0C09, Family.CURTAIN: 0x0C15, Family.BATH_HEATER: 0x0C17}
HEATER_TIMER = 0x0C18
ON_WALL_DIRECTION = 0x0C19
MONTHLY_EMAIL = 403
BREEZE_DISPLAY = 0x0B04
DISPLAY_UNITS = ("celsius", "fahrenheit")
HEATER_MINUTES = (10, 20, 30, 60)
LINK = struct.Struct("<IIB32sIB32s")
CANDIDATE = struct.Struct("<IBBB32sH32s")
LINK_FIELDS = {
    "list": set(),
    "available": set(),
    "targets": {"did", "line_no"},
    "link": {"did", "line_no", "linked_did", "linked_line_no"},
    "unlink": {"link_id"},
}
VERIFY_DELAYS = (0.35, 1.4)


def _integer(value: Any) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        return int(value)
    raise vol.Invalid("Expected a whole number")


def _name(value: str) -> str:
    value = value.strip()
    if not value.isprintable() or not 1 <= len(value.encode()) <= 32:
        raise vol.Invalid("Expected a name of 1 to 32 UTF-8 bytes")
    return value


ENTRY = {vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1))}
ID = vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF))
LINE = vol.All(_integer, vol.Range(min=1, max=4))
DEVICE = {
    **ENTRY,
    vol.Required("did"): ID,
    vol.Optional("line_no", default=0): vol.All(_integer, vol.Range(min=0, max=4)),
}
SCHEMAS = {
    "plug_auto_off": vol.Schema({
        **ENTRY, vol.Required("did"): ID,
        vol.Optional("minutes"): vol.All(_integer, vol.Any(0, vol.Range(min=61, max=1439))),
        vol.Optional("confirm", default=False): bool,
        vol.Optional("confirm_disable", default=False): bool,
    }),
    "mounting_direction": vol.Schema({
        **ENTRY, vol.Required("did"): ID,
        vol.Optional("direction"): vol.All(_integer, vol.Range(min=1, max=4)),
        vol.Optional("confirm", default=False): bool,
    }),
    "shutter_setup": vol.Schema({
        **DEVICE, vol.Optional("action", default="status"):
            vol.In(("status", "automatic", "manual", "calibrate")),
        vol.Optional("confirm", default=False): bool,
        vol.Optional("present_and_clear", default=False): bool,
    }),
    "rename_device": vol.Schema({
        **DEVICE, vol.Required("name"): vol.All(str, _name),
        vol.Optional("transport", default="cloud"): vol.In(("local", "cloud")),
    }),
    "device_indicators": vol.Schema(
        {**DEVICE, vol.Optional("wifi_led"): bool, vol.Optional("night_backlight"): bool}
    ),
    "light_auto_off": vol.Schema(
        {
            **ENTRY,
            vol.Required("did"): ID,
            vol.Required("line_no"): LINE,
            vol.Optional("minutes"): vol.All(_integer, vol.Any(0, vol.Range(min=61, max=1439))),
            vol.Optional("confirm_disable", default=False): bool,
        }
    ),
    "breeze_display_unit": vol.Schema(
        {
            **ENTRY,
            vol.Required("did"): ID,
            vol.Optional("unit"): vol.In(DISPLAY_UNITS),
        }
    ),
    "heater_default_timer": vol.Schema(
        {
            **ENTRY,
            vol.Required("did"): ID,
            vol.Optional("minutes"): vol.All(_integer, vol.In(HEATER_MINUTES)),
            vol.Optional("confirm", default=False): bool,
        }
    ),
    "monthly_report_email": vol.Schema(
        {**ENTRY, vol.Optional("enabled"): bool, vol.Optional("confirm", default=False): bool}
    ),
    "linked_lights": vol.Schema(
        {
            **ENTRY,
            vol.Required("action"): vol.In(tuple(LINK_FIELDS)),
            vol.Optional("did"): ID,
            vol.Optional("line_no"): LINE,
            vol.Optional("linked_did"): ID,
            vol.Optional("linked_line_no"): LINE,
            vol.Optional("link_id"): ID,
            vol.Optional("confirm", default=False): bool,
        }
    ),
}


def _invalid(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _owned(co: SwitcherCloudCoordinator, did: int, line: int) -> dict:
    key = f"{did}_L{line}" if line else str(did)
    st = co.require_device(key)
    family, _, _ = classify_line(st["device_type"], line, st["line_type"])
    if (
        not st["owner"]
        or st["did_int"] != did
        or st["line_no"] != line
        or family is Family.UNKNOWN
        or st["family"] != family.value
        or (family is Family.MIX) != bool(line)
    ):
        raise _invalid("settings_target")
    return st


def _rename(client: SwitcherClient, st: dict, name: str) -> None:
    """ChangeNameViewController dispatches per-line metadata or a device rename."""
    did = st["did_int"]
    family = Family(st["family"])
    if family is Family.MIX:
        row = {"DID": did, "lineNo": st["line_no"], "deviceName": name}
        checked_request(client, 0x1309, json.dumps(row, ensure_ascii=False).encode())
        return

    # S201 and the normal rename use different existing client envelopes.
    single = family is Family.PLUG
    pwd = st["device_pwd"]
    block = pwd.encode() if single else client.pwd_block(pwd)
    if not 1 <= len(block) <= 32:
        raise SwitcherApiError("Invalid device credential size")
    body = struct.pack("<II32s32s", did, client.uid, block, name.encode())
    options = {"encrypted": True, "version": b"\x02\x32", "control": 0x0100} if single else {}
    checked_request(client, 0x0202, body, relation_id=struct.pack("<I2x", did), **options)


def _display_unit(st: dict) -> str:
    """Temperature values remain in Celsius. The unit selector is byte 7."""
    try:
        raw = bytes.fromhex(st.get("workstatus_hex", ""))
    except (TypeError, ValueError):
        raise SwitcherApiError("Invalid Breeze status") from None
    if len(raw) not in (30, 32) or raw[7] >= len(DISPLAY_UNITS):
        raise SwitcherApiError("Unknown Breeze display state")
    return DISPLAY_UNITS[raw[7]]


async def _settings(co: SwitcherCloudCoordinator, service: str, data: Mapping[str, Any]) -> dict:
    """Read, optionally write once, then verify independently against the device."""
    did, line = data["did"], data.get("line_no", 0)
    client = co.client
    st = _owned(co, did, line)
    identity = {k: st.get(k) for k in ("device_type", "line_type", "device_pwd", "dmac")}

    def recheck() -> dict:
        fresh = _owned(co, did, line)
        if any(fresh.get(k) != v for k, v in identity.items()):
            raise StaleSelection
        return fresh

    if service == "mounting_direction" and st["device_type"] == "0321":
        # S216 uses a separate cloud parameter, never the S201 V4 control.
        if "direction" in data and not data["confirm"]:
            raise _invalid("settings_confirm")

        def check_cloud() -> None:
            row = recheck()
            if (row.get("cloud_online") is False or row.get("control_mode") == "local"
                    or co.lan.cloud_available is False):
                raise _invalid("lan_failed")

        check_cloud()
        block = client.pwd_block(st["device_pwd"])
        query = body_read_params(did, client.uid, block, [ON_WALL_DIRECTION])

        async def direction() -> int:
            check_cloud()
            reply = await co.hass.async_add_executor_job(
                lambda: client.read_params(query, relation_did=did)
            )
            check_cloud()
            raw = reply.get(ON_WALL_DIRECTION)
            if not isinstance(raw, bytes) or len(raw) != 1 or raw[0] not in range(1, 5):
                raise _invalid("settings_target")
            return raw[0]

        current = await direction()
        requested = data.get("direction", current)
        if current != requested:
            # The SDK reads one byte but writes a four-byte little-endian value.
            body = body_write_params(
                did, client.uid, block, {ON_WALL_DIRECTION: struct.pack("<I", requested)}
            )
            await co.hass.async_add_executor_job(client.send_write_params, body, did)
            for delay in VERIFY_DELAYS:
                await asyncio.sleep(delay)
                if await direction() == requested:
                    break
            else:
                raise SwitcherApiError("Unconfirmed On Wall mounting direction")
        return {"direction": requested}

    if service in ("plug_auto_off", "mounting_direction"):
        plug = service == "plug_auto_off"
        if st["device_type"] != ("01A8" if plug else "0317") or line:
            raise _invalid("settings_target")
        field, source = ("minutes", "autoclosing") if plug else ("direction", "mounting_direction")
        current = st.get(source)
        if type(current) is not int or (
            (plug and (current % 60 or not 0 <= current <= 108000))
            or (not plug and current not in range(1, 5))
        ):
            raise _invalid("settings_target")
        if field in data:
            if not data["confirm"]:
                raise _invalid("settings_confirm")
            value = data[field]
            if plug and not value and not data["confirm_disable"]:
                raise _invalid("settings_confirm")
            # The iOS socket picker sends 0x1a5e0 for the unlimited choice.
            # Never use this value for a boiler or a heater.
            desired = (value * 60 or 108000) if plug else value
            if desired != current:
                pwd = st["device_pwd"]
                if not 0 < len(pwd.encode()) <= 32:
                    raise _invalid("settings_target")
                body = (body_plug_auto_shutdown(did, client.uid, pwd, desired) if plug else
                        struct.pack("<II32sBHB", did, client.uid, pwd.encode(), 5, 1, desired))
                await co.async_single_setting(str(did), st, body, source, desired)
                if recheck().get(source) != desired:
                    raise SwitcherApiError("Unconfirmed device setting")
                current = desired
        if plug:
            return {"seconds": current, "app_unlimited": current == 108000}
        return {"direction": current}

    if service == "shutter_setup":
        if st["family"] != Family.CURTAIN and not (
            st["family"] == Family.MIX and st["line_type"] == CURTAIN_LINE
        ):
            raise _invalid("settings_target")
        action = data["action"]
        if action == "status":
            return {key: st.get(key) for key in ("shutter_mode", "calibrated", "locked")}
        if not data["confirm"] or not data["present_and_clear"]:
            raise _invalid("settings_confirm")
        if (
            type(st.get("position")) is not int or not 0 <= st["position"] <= 100
            or st.get("cloud_online") is False
            or any(st.get(k) is not False for k in ("locked", "moving_up", "moving_down"))
        ):
            raise _invalid("settings_target")
        if action == "automatic" and st.get("calibrated") is not True:
            raise _invalid("settings_target")
        calibration = action == "calibrate"
        payload = bytes([line]) if line else b""
        if not calibration:
            payload += bytes([int(action == "manual")])
        key = f"{did}_L{line}" if line else str(did)
        block = client.pwd_block(st["device_pwd"])
        body = bytes(_head(did, client.uid, block, 8 if calibration else 9, len(payload))) + payload
        if calibration:
            await co.async_begin_calibration(key, st, body)
            # The acknowledgement only says that Switcher received the request.
            return {"acknowledged": True, "completion_verified": False}
        if st.get("shutter_mode") != action:
            await co.async_control(
                key, body, lambda row: row.get("shutter_mode") == action, relation_did=did,
                setup_state=st,
            )
            if recheck().get("shutter_mode") != action:
                raise SwitcherApiError("Unconfirmed curtain mode")
        return {"shutter_mode": action}

    if service == "light_auto_off":
        if st["family"] != Family.MIX.value or st["line_type"] != LIGHT_LINE:
            raise _invalid("settings_target")
        limit = st.get("autoclosing")
        if limit is None or not 0 <= limit <= 86400 or limit % 60:
            raise SwitcherApiError("Unknown light auto-off setting")
        minutes = data.get("minutes", limit // 60)
        if "minutes" in data and not minutes and not data["confirm_disable"]:
            raise _invalid("light_disable")
        seconds = minutes * 60
        if limit != seconds:
            block = client.pwd_block(st["device_pwd"])
            body = bytes(_head(did, client.uid, block, 0x0B, 5)) + struct.pack("<BI", line, seconds)
            await co.async_control(
                f"{did}_L{line}",
                body,
                lambda fresh: fresh.get("autoclosing") == seconds,
                relation_did=did,
                local=("light_auto_off", {"seconds": seconds}),
            )
            if recheck().get("autoclosing") != seconds:
                raise SwitcherApiError("Unconfirmed light auto-off")
        return {"minutes": minutes}

    if service == "breeze_display_unit":
        if st["family"] != Family.AIRCON.value:
            raise _invalid("settings_target")
        unit = _display_unit(st)
        if "unit" in data and data["unit"] != unit:
            value = bytes([DISPLAY_UNITS.index(data["unit"])])
            body = body_write_params(
                did, client.uid, client.pwd_block(st["device_pwd"]), {BREEZE_DISPLAY: value}
            )
            await co.async_write_breeze_params(str(did), body)
            for delay in VERIFY_DELAYS:
                await asyncio.sleep(delay)
                await co.async_refresh()
                unit = _display_unit(recheck())
                if unit == data["unit"]:
                    break
            else:
                raise SwitcherApiError("Unconfirmed Breeze display unit")
        return {"unit": unit}

    if service == "rename_device":
        name = data["name"]
        if data.get("transport") == "local":
            return await co.lan.rename(str(did), st, name)
        if name != st["name"]:
            await co.hass.async_add_executor_job(_rename, client, st, name)
            for delay in VERIFY_DELAYS:
                await asyncio.sleep(delay)
                await co.async_refresh()
                if recheck()["name"] == name:
                    break
            else:
                raise SwitcherApiError("Unconfirmed device name")
        return {"name": name, "verified": True}

    heater = service == "heater_default_timer"
    family = Family(st["family"])
    if heater:
        if family is not Family.BATH_HEATER:
            raise _invalid("settings_target")
        if "minutes" in data and not data["confirm"]:
            raise _invalid("settings_confirm")
        pid = HEATER_TIMER
    else:
        if family not in INDICATORS:
            raise _invalid("settings_target")
        pid = INDICATORS[family]

    def read() -> dict:
        body = body_read_params(did, client.uid, client.pwd_block(st["device_pwd"]), [pid])
        raw = client.read_params(body, relation_did=did).get(pid)
        if not raw or len(raw) != 4:
            raise SwitcherApiError("Invalid parameter size")
        if heater:
            seconds = int.from_bytes(raw, "little")
            if seconds not in (m * 60 for m in HEATER_MINUTES):
                raise SwitcherApiError("Unknown default heater duration")
            return {"minutes": seconds // 60}
        if max(raw[:2]) > 1 or raw[2:] != bytes(2):
            raise SwitcherApiError("Unknown indicator flags")
        return {"wifi_led": bool(raw[0]), "night_backlight": bool(raw[1])}

    current = await co.hass.async_add_executor_job(read)
    wanted = {key: data.get(key, value) for key, value in current.items()}
    if wanted == current:
        return current

    # Only one of the two indicator switches may have been specified.
    recheck()
    value = (
        struct.pack("<I", wanted["minutes"] * 60)
        if heater
        else bytes((wanted["wifi_led"], wanted["night_backlight"], 0, 0))
    )
    body = body_write_params(did, client.uid, client.pwd_block(st["device_pwd"]), {pid: value})
    await co.hass.async_add_executor_job(client.send_write_params, body, did)
    for delay in VERIFY_DELAYS:
        await asyncio.sleep(delay)
        recheck()
        if await co.hass.async_add_executor_job(read) == wanted:
            return wanted
    raise SwitcherApiError("Unconfirmed parameter change")


def _monthly_report(client: SwitcherClient, data: Mapping[str, Any]) -> dict:
    """Only the account's Switcher email preference, never other notification types."""
    if "enabled" in data and not data["confirm"]:
        raise _invalid("report_email_confirm")

    def read() -> bool:
        raw = checked_request(client, 0x1407, struct.pack("<I", client.uid))
        if not raw or len(raw) != 1 + 3 * raw[0]:
            raise SwitcherApiError("Invalid report preference list")
        states = [
            value for code, value in struct.iter_unpack("<HB", raw[1:]) if code == MONTHLY_EMAIL
        ]
        if not states:
            raise _invalid("report_email_unavailable")
        if len(states) != 1 or states[0] not in (0, 1):
            raise SwitcherApiError("Invalid report preference")
        return bool(states[0])

    enabled = read()
    if "enabled" in data and enabled != data["enabled"]:
        checked_request(
            client, 0x1408, struct.pack("<IBHB", client.uid, 1, MONTHLY_EMAIL, data["enabled"])
        )
        enabled = read()
        if enabled != data["enabled"]:
            raise SwitcherApiError("Unconfirmed report preference")
    return {"enabled": enabled}


def _linked_request(client: SwitcherClient, cmd: int, args: bytes = b"") -> bytes:
    """Associated-list operations put the session number in the relation field."""
    return checked_request(
        client,
        cmd,
        struct.pack("<I", client.uid) + args,
        relation_id=struct.pack("<I2x", client.session),
    )


def _records(raw: bytes, record: struct.Struct):
    if len(raw) < 2 or len(raw) != 2 + int.from_bytes(raw[:2], "little") * record.size:
        raise SwitcherApiError("Invalid linked lights list")
    return record.iter_unpack(raw[2:])


def _label(raw: bytes) -> str:
    return raw.partition(b"\x00")[0].decode("utf-8", "replace")


def _links(client: SwitcherClient) -> dict[int, dict]:
    links = {}
    for ident, did, line, name, other, channel, label in _records(
        _linked_request(client, 0x1551), LINK
    ):
        if not ident or ident in links or not did or not other or (did, line) == (other, channel):
            raise SwitcherApiError("Invalid linked lights entry")
        links[ident] = {
            "link_id": ident,
            "did": did,
            "line_no": line,
            "name": _label(name),
            "linked_did": other,
            "linked_line_no": channel,
            "linked_name": _label(label),
        }
    return links


def _candidates(client: SwitcherClient, source: tuple[int, int] | None) -> dict:
    raw = (
        _linked_request(client, 0x1553, struct.pack("<IB", *source))
        if source
        else _linked_request(client, 0x1552)
    )
    candidates = {}
    for did, line, main, sub, name, group, label in _records(raw, CANDIDATE):
        key = (did, line)
        if not did or key in candidates:
            raise SwitcherApiError("Invalid candidate entry")
        candidates[key] = {
            "did": did,
            "line_no": line,
            "name": _label(name),
            "device_type": f"{main:02X}{sub:02X}",
            "group_id": group,
            "group_name": _label(label),
        }
    return candidates


def _light(co: SwitcherCloudCoordinator, key: tuple[int, int]) -> str:
    st = _owned(co, *key)
    if st["family"] != Family.MIX.value or st["line_type"] != LIGHT_LINE:
        raise _invalid("settings_target")
    return st["device_type"].upper()


async def _linked(co: SwitcherCloudCoordinator, data: Mapping[str, Any]) -> dict:
    """Check both ends against the current account and the server's eligibility lists."""
    action = data["action"]
    if data.keys() - {"config_entry_id", "action", "confirm"} != LINK_FIELDS[action]:
        raise _invalid("link_fields")
    if action in ("link", "unlink") and not data["confirm"]:
        raise _invalid("settings_confirm")
    client = co.client
    run = co.hass.async_add_executor_job

    async def eligible(source=None):
        rows = await run(_candidates, client, source)
        result = {}
        for key, row in rows.items():
            if key == source:
                continue
            try:
                if _light(co, key) == row["device_type"]:
                    result[key] = row
            except HomeAssistantError:
                # Some candidates may belong to unknown models or be offline.
                continue
        return result

    if action == "list":
        return {"links": list((await run(_links, client)).values())}
    if action == "unlink":
        ident = data["link_id"]
        link = (await run(_links, client)).get(ident)
        if not link:
            raise StaleSelection
        _light(co, (link["did"], link["line_no"]))
        _light(co, (link["linked_did"], link["linked_line_no"]))
        await run(_linked_request, client, 0x1555, struct.pack("<I", ident))
        if ident in await run(_links, client):
            raise SwitcherApiError("Unconfirmed unlink")
        return {"verified": True, "link_id": ident}

    available = await eligible()
    if action == "available":
        return {"devices": list(available.values())}
    source = (data["did"], data["line_no"])
    if source not in available:
        raise StaleSelection
    targets = await eligible(source)
    if action == "targets":
        return {"devices": list(targets.values())}
    target = (data["linked_did"], data["linked_line_no"])
    if target not in targets:
        raise StaleSelection
    before = await run(_links, client)
    if (
        _light(co, source) != available[source]["device_type"]
        or _light(co, target) != targets[target]["device_type"]
    ):
        raise StaleSelection

    def matches(link):
        return (link["did"], link["line_no"], link["linked_did"], link["linked_line_no"]) == (
            *source,
            *target,
        )

    if any(matches(link) for link in before.values()):
        raise StaleSelection
    await run(_linked_request, client, 0x1554, struct.pack("<IBIB", *source, *target))
    for ident, link in (await run(_links, client)).items():
        if ident not in before and matches(link):
            return {"verified": True, "link_id": ident}
    raise SwitcherApiError("Unconfirmed link")


@callback
def register_settings(hass: HomeAssistant) -> None:
    """Serialize per account since links can span panels and LEDs span all lines."""
    locks: dict[str, asyncio.Lock] = {}

    async def handle(call: ServiceCall) -> dict:
        entry_id = call.data["config_entry_id"]
        async with locks.setdefault(entry_id, asyncio.Lock()):
            co = coordinator_for(hass, entry_id)
            try:
                if call.service == "monthly_report_email":
                    return await hass.async_add_executor_job(_monthly_report, co.client, call.data)
                if call.service != "linked_lights" or call.data["action"] != "list":
                    await co.async_refresh()
                if call.service == "linked_lights":
                    return await _linked(co, call.data)
                return await _settings(co, call.service, call.data)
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

    for service, schema in SCHEMAS.items():
        async_register_admin_service(
            hass, DOMAIN, service, handle, schema, SupportsResponse.OPTIONAL
        )
