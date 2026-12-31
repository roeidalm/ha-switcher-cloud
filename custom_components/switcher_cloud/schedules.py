"""Device schedules in the Switcher cloud, independent of HA automations.

Observed in Switcher Smart Home 2.59, OGEAPI*Timer*Request, OGES215Timer,
OGECurtainTimer and NVRemoteAnalyzeManager's 0x0201 response parsers.
Read before modifying, preserve device-only fields, then verify by reading back.
"""

from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from .breeze import FANS, MODES, build_command, get_remote
from .const import DOMAIN
from .coordinator import SwitcherCloudCoordinator
from .devices import CURTAIN_LINE, Family
from .management import coordinator_for

# S201 list replies have 16-byte rows but the write accepts only the first 12.
# S215/S216 and Runner/Light have timestamp and author fields on read.
# Breeze appends IR bytes after a 12-byte remark and a 16-bit byte count.
S201 = struct.Struct("<BBBBII4x")
HEAT = struct.Struct("<BB32sBBBIIII")
PANEL = struct.Struct("<B32sBBBIII")
BREEZE = struct.Struct("<B32sBBI12sH")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
OPCODES = {
    Family.PLUG: (6, 3, 7, 8),
    Family.BATH_HEATER: (0x24, 0x25, 0x26, 0x27),
    Family.ON_WALL: (0x24, 0x25, 0x26, 0x27),
    Family.CURTAIN: (3, 4, 5, 6),
    Family.MIX: (3, 4, 5, 6),
    Family.AIRCON: (3, 4, 5, 6),
}
ACTIONS = ("list", "create", "update", "delete")
AC_MODES = {mode.display: key for key, mode in MODES.items()}
AC_FANS = {fan.display: key for key, fan in FANS.items()}
AC_FIELDS = {"ac_mode", "ac_temperature", "ac_fan"}


def _integer(value: Any) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        return int(value)
    raise vol.Invalid("Expected a whole number")


def _timestamp(value: str) -> int:
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or dt.microsecond or dt.second:
            raise ValueError
        stamp = int(dt.timestamp())
        if not 0 < stamp <= 0x7FFFFFFF or stamp % 60:
            raise ValueError
        return stamp
    except (ValueError, OverflowError, OSError) as exc:
        raise vol.Invalid("Use a date and time with UTC offset and minute precision") from exc


SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
        vol.Required("did"): vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF)),
        vol.Optional("line_no", default=0): vol.All(_integer, vol.Range(min=0, max=255)),
        vol.Required("action"): vol.In(ACTIONS),
        vol.Optional("transport", default="cloud"): vol.In(("cloud", "local")),
        vol.Optional("timer_id"): vol.All(_integer, vol.Range(min=0, max=255)),
        vol.Optional("start"): vol.All(str, _timestamp),
        vol.Optional("end"): vol.All(str, _timestamp),
        vol.Optional("enabled"): bool,
        vol.Optional("days"): vol.All([vol.In(DAYS)], vol.Unique()),
        vol.Optional("value"): vol.All(_integer, vol.Range(min=0, max=100)),
        vol.Optional("ac_mode"): vol.In(AC_MODES),
        vol.Optional("ac_temperature"): vol.All(_integer, vol.Range(min=1, max=50)),
        vol.Optional("ac_fan"): vol.In(AC_FANS),
        vol.Optional("confirm", default=False): bool,
    }
)


@dataclass(frozen=True)
class _Timer:
    timer_id: int
    enabled: bool
    period: int
    start: int
    end: int = 0
    value: int | None = None
    name: bytes = b""
    channel: int = 0
    remark: bytes = field(default=b"", repr=False)
    ir: bytes = field(default=b"", repr=False)

    def public(self) -> dict[str, Any]:
        """No IR, author ID or opaque metadata in service responses."""
        return {
            "timer_id": self.timer_id,
            "name": self.name.rstrip(b"\x00").decode("utf-8", "replace"),
            "enabled": self.enabled,
            "days": [day for bit, day in enumerate(DAYS, 1) if self.period & (1 << bit)],
            "start": datetime.fromtimestamp(self.start, UTC).isoformat(),
            "end": datetime.fromtimestamp(self.end, UTC).isoformat() if self.end else None,
            "value": self.remark[0] if self.remark and self.remark[0] in (0, 1) else self.value,
            **(
                {
                    "ac_mode": MODES[self.remark[1]].display,
                    "ac_temperature": self.remark[2],
                    "ac_fan": FANS[self.remark[3]].display,
                }
                if self.remark and self.remark[1] in MODES and self.remark[3] in FANS
                else {}
            ),
        }


def _parse(family: Family, payload: bytes) -> list[_Timer]:
    """Validate the entire nested response before returning any actionable IDs."""
    if len(payload) < 5:
        raise SwitcherApiError("Truncated schedule list")
    op, result, size, count = struct.unpack_from("<BBHB", payload)
    if op != OPCODES[family][0] or result != 0 or size != len(payload) - 4:
        raise SwitcherApiError("Unexpected schedule response")
    timers: dict[int, _Timer] = {}
    offset = 5
    for _ in range(count):
        try:
            if family is Family.PLUG:
                tid, enabled, period, value, start, end = S201.unpack_from(payload, offset)
                offset += S201.size
                timer = _Timer(tid, bool(enabled), period, start, end, value)
            elif family in (Family.BATH_HEATER, Family.ON_WALL):
                tid, channel, name, enabled, period, value, start, end, _, _ = HEAT.unpack_from(
                    payload, offset
                )
                offset += HEAT.size
                timer = _Timer(tid, bool(enabled), period, start, end, value, name, channel)
            elif family is Family.AIRCON:
                tid, name, enabled, period, start, remark, length = BREEZE.unpack_from(
                    payload, offset
                )
                offset += BREEZE.size
                ir = payload[offset : offset + length]
                offset += length
                timer = _Timer(tid, bool(enabled), period, start, name=name, remark=remark, ir=ir)
            else:
                tid, name, enabled, period, value, start, _, _ = PANEL.unpack_from(payload, offset)
                offset += PANEL.size
                timer = _Timer(tid, bool(enabled), period, start, value=value, name=name)
        except struct.error as exc:
            raise SwitcherApiError("Truncated schedule record") from exc
        if tid in timers or enabled > 1 or period & 1:
            raise SwitcherApiError("Inconsistent schedule data")
        timers[tid] = timer
    if offset != len(payload):
        raise SwitcherApiError("Invalid schedule length")
    return list(timers.values())


def _encode(family: Family, timer: _Timer) -> bytes:
    """Use the original name/remark/IR verbatim and omit read-only author data."""
    if family is Family.PLUG:
        return struct.pack(
            "<BBBBII",
            timer.timer_id,
            timer.enabled,
            timer.period,
            timer.value,
            timer.start,
            timer.end,
        )
    if family in (Family.BATH_HEATER, Family.ON_WALL):
        return struct.pack(
            "<BB32sBBBIII",
            timer.timer_id,
            timer.channel,
            timer.name,
            timer.enabled,
            timer.period,
            timer.value,
            timer.start,
            timer.end,
            int(time.time()),
        )
    if family is Family.AIRCON:
        return (
            BREEZE.pack(
                timer.timer_id,
                timer.name,
                timer.enabled,
                timer.period,
                timer.start,
                timer.remark,
                len(timer.ir),
            )
            + timer.ir
        )
    return struct.pack(
        "<B32sBBBII",
        timer.timer_id,
        timer.name,
        timer.enabled,
        timer.period,
        timer.value,
        timer.start,
        int(time.time()),
    )


def _invalid(key: str = "schedule_fields") -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _ac_signal(st: dict, data: Mapping[str, Any]) -> tuple[bytes, bytes]:
    """AddBreezeTimerVC stores four single-byte settings and the IR string without a delay."""
    try:
        remote = get_remote(st["remote_id"])
        power = data["value"]
        if not remote or remote.on_off_type or power not in (0, 1):
            raise ValueError
        if not power and AC_FIELDS & data.keys():
            raise ValueError
        mode = AC_MODES[data["ac_mode"]] if "ac_mode" in data else st["mode"]
        target = data.get("ac_temperature", st["target_temp"])
        fan = AC_FANS[data["ac_fan"]] if "ac_fan" in data else st["fan"]
        if not 1 <= target <= 50:
            raise ValueError
        signal = build_command(
            remote,
            {
                **st,
                "on": not power,
                "swing": False,
                "mode": mode,
                "target_temp": target,
                "fan": fan,
            },
            power=bool(power),
            mode=MODES[mode],
            temperature=data.get("ac_temperature"),
            fan=FANS[fan] if power and "ac_fan" in data else None,
        )
        if not signal or len(signal.payload) <= 4:
            raise ValueError
        return bytes([power, mode, target, fan]) + bytes(8), signal.payload[4:]
    except (KeyError, ValueError, TypeError, RuntimeError, OSError) as exc:
        raise _invalid("breeze_unsupported") from exc


def _updated(st: dict, data: Mapping[str, Any], old: _Timer | None) -> _Timer:
    family = Family(st["family"])
    boiler = st.get("boiler") or family is Family.BATH_HEATER
    curtain = family is Family.CURTAIN or st.get("line_type") == CURTAIN_LINE
    if old is None:
        if "start" not in data:
            raise _invalid()
        if (boiler and "end" not in data) or (not boiler and "value" not in data):
            raise _invalid()
        old = _Timer(0, True, 0, data["start"], value=1 if boiler else None)
    if ("end" in data and not boiler) or ("value" in data and boiler):
        raise _invalid()
    if "value" in data and not curtain and data["value"] > 1:
        raise _invalid()
    changes = {key: data[key] for key in ("start", "end", "enabled", "value") if key in data}
    if family is Family.AIRCON and "value" in data:
        changes["remark"], changes["ir"] = _ac_signal(st, data)
        changes["value"] = None
    if "days" in data:
        changes["period"] = sum(2 << DAYS.index(day) for day in data["days"])
    if not changes:
        raise _invalid()
    timer = replace(old, **changes)
    if timer.enabled and (not timer.period or "start" in data) and timer.start <= time.time():
        raise _invalid()
    if boiler and (timer.enabled or "start" in data or "end" in data):
        duration = timer.end - timer.start
        if not 60 <= duration < 86400 or duration > (st.get("auto_shutdown_s") or 86400):
            raise _invalid()
    return timer


def _body(client: SwitcherClient, st: dict, family: Family, op: int, args: bytes) -> bytes:
    password = st["device_pwd"]
    block = password.encode() if family is Family.PLUG else client.pwd_block(password)
    if family is Family.MIX:
        args = bytes([st["line_no"]]) + args
    if len(block) > 32 or len(args) > 65535 - 87:
        raise SwitcherApiError("Invalid schedule size")
    return struct.pack("<II32sBH", st["did_int"], client.uid, block, op, len(args)) + args


async def _manage(co: SwitcherCloudCoordinator, data: Mapping[str, Any], *,
                  reviewed: dict | None = None) -> dict:
    line = data["line_no"]
    key = str(data["did"]) + (f"_L{line}" if line else "")
    st = co.require_device(key)
    family = Family(st["family"])
    if family not in OPCODES or st.get("line_no", 0) != line:
        raise _invalid()
    action = data["action"]
    if AC_FIELDS & data.keys() and (family is not Family.AIRCON or data.get("value") != 1):
        raise _invalid()
    if (action in ("update", "delete")) != ("timer_id" in data):
        raise _invalid()
    if action in ("list", "delete") and {"start", "end", "days", "value", "enabled"} & data.keys():
        raise _invalid()
    if action != "list" and not data["confirm"]:
        raise _invalid("schedule_confirm")
    if data.get("transport") == "local":
        if reviewed is not None:
            data = {**data, "_reviewed": reviewed}
        return await co.lan.schedules(key, st, data)
    client, did = co.client, st["did_int"]

    def read() -> list[_Timer]:
        body = _body(client, st, family, OPCODES[family][0], b"")
        return _parse(family, client.read_control(did, body, single=family is Family.PLUG))

    timers = await co.hass.async_add_executor_job(read)
    if action == "list":
        return {"schedules": [timer.public() for timer in timers]}
    if action == "create" and len(timers) >= 8:
        raise _invalid("schedule_full")
    old = next((timer for timer in timers if timer.timer_id == data.get("timer_id")), None)
    if reviewed is not None and (old is None or old.public() != reviewed):
        raise _invalid("stale")
    if action != "create" and old is None:
        raise _invalid("stale")
    if old and action == "delete":
        expected = None
        args = bytes([old.timer_id])
    else:
        expected = await co.hass.async_add_executor_job(_updated, st, data, old)
        args = _encode(family, expected)
    current = co.require_device(key)
    if any(
        current.get(k) != st.get(k)
        for k in ("family", "line_type", "device_pwd", "did_int", "remote_id", "device_type", "owner", "dmac")
    ):
        raise _invalid("stale")
    if (
        expected and expected.enabled
        and (current.get("boiler") or family == Family.BATH_HEATER)
        and expected.end - expected.start > (current.get("auto_shutdown_s") or 86400)
    ):
        raise _invalid()
    body = _body(client, current, family, OPCODES[family][ACTIONS.index(action)], args)
    if family is Family.PLUG:
        # createS201HeaderWithDataLen emits 02 32 on this path.
        await co.hass.async_add_executor_job(
            partial(client.send_control_single, did, body, version=b"\x02\x32")
        )
    else:
        await co.hass.async_add_executor_job(client.send_control, body, did)

    # A cloud ack does not prove the timer changed. Retry only the read.
    previous = {timer.timer_id for timer in timers}
    for pause in (0.35, 1.4):
        await asyncio.sleep(pause)
        co.require_device(key)
        after = await co.hass.async_add_executor_job(read)
        if expected is None:
            matched = all(timer.timer_id != old.timer_id for timer in after)
        else:
            matched = any(
                (timer.timer_id not in previous if old is None else old.timer_id == timer.timer_id)
                and replace(timer, timer_id=expected.timer_id, name=timer.name.rstrip(b"\0"))
                == replace(expected, name=expected.name.rstrip(b"\0"))
                for timer in after
            )
        if matched:
            return {"verified": True, "schedules": [timer.public() for timer in after]}
    raise SwitcherApiError("Schedule write unconfirmed")


@callback
def register_schedules(hass: HomeAssistant) -> None:
    """Serialize each device's read/modify/read sequence."""
    locks: dict[tuple[str, int], asyncio.Lock] = {}
    hass.data[f"{DOMAIN}_schedule_locks"] = locks

    async def handle(call: ServiceCall) -> dict:
        entry_id = call.data["config_entry_id"]
        async with locks.setdefault((entry_id, call.data["did"]), asyncio.Lock()):
            co = coordinator_for(hass, entry_id)
            try:
                return await _manage(co, call.data)
            except SwitcherAuthError as exc:
                co.config_entry.async_start_reauth(hass)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                ) from exc
            except (SwitcherApiError, OSError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="schedule_failed"
                ) from exc

    async_register_admin_service(
        hass, DOMAIN, "manage_schedules", handle, SCHEMA, SupportsResponse.OPTIONAL
    )
