"""Typed operations for one already-connected Switcher LAN client.

The caller owns device authorization, transport choice, timeouts and confirmation.
An acknowledgment alone never establishes that the requested change took effect.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta

from aioswitcher.api import Command, SwitcherApi, packets
from aioswitcher.api.messages import SwitcherBaseResponse
from aioswitcher.api.remotes import SwitcherBreezeRemote
from aioswitcher.device import (
    DeviceState,
    ShutterChildLock,
    ShutterDirection,
    ThermostatFanLevel,
    ThermostatMode,
    ThermostatSwing,
)

from .devices import (
    CURTAIN_LINE,
    LIGHT_LINE,
    PANEL_LINES,
    Family,
    auto_shutdown_valid,
    classify_line,
    is_timed,
    is_water_heater,
    model_code,
    parse_aircon,
    parse_curtain,
    parse_mix_line,
)
from .lan_config import MODELS, SL04, LanModel
from .lan_sl04 import SL04Client

_BREEZE_FIELDS = {
    "state": DeviceState,
    "mode": ThermostatMode,
    "fan_level": ThermostatFanLevel,
    "swing": ThermostatSwing,
}


async def s201_extra(
    api: SwitcherApi, device_id: str, check: Callable[[], object], *,
    name: str | None = None, timer: bytes | None = None, update: bool = False,
) -> SwitcherBaseResponse:
    """Extend only the S201 fields omitted by the library's convenience methods.

    Reuse the stock 6.8/6.9 session, framing and transport. Reject changed
    templates or incompatible libraries before handing off a mutation.
    """
    if not re.fullmatch("[0-9a-fA-F]{6}", device_id):
        raise ValueError("Invalid local device ID")
    if name is not None and timer is None and not update:
        raw = name.encode("utf-8")
        if not name.isprintable() or not 1 <= len(raw) <= 32 or name != name.strip():
            raise ValueError("Invalid device name")
        template = packets.UPDATE_DEVICE_NAME_PACKET
        label = "set name"
        payload = raw.ljust(32, b"\0")
        suffix = b""
        size = 112
    elif name is None and isinstance(timer, bytes) and len(timer) == 12:
        # The stock create template fixes timer ID to FF (allocate a slot).
        # In-place update changes the operation and uses the existing ID.
        if timer[1] > 1 or timer[2] & 1 or timer[3] > 1 or (
            timer[0] > 9 if update else timer[0] != 255
        ):
            raise ValueError("Invalid S201 timer")
        template = packets.CREATE_SCHEDULE_PACKET
        label = "update schedule" if update else "create schedule"
        payload = timer[1:]
        suffix = bytes((3, 12, 0, 255))
        size = 95
    else:
        raise ValueError("Invalid S201 operation")
    if not callable(getattr(api, "_login", None)) or not callable(getattr(api, "_send_packet", None)):
        raise TypeError("Unsupported LAN library")
    timestamp, session = await api._login()
    if not session.successful:
        raise RuntimeError("No local session")
    frame = bytes.fromhex(template.format(session.session_id, timestamp, device_id, payload.hex()))
    if (
        len(frame) != size or frame[:2] != b"\xfe\xf0"
        or int.from_bytes(frame[2:4], "little") != size + 4
        or frame[80:] != suffix + payload
    ):
        raise ValueError("Incompatible S201 template")
    if update:
        frame = frame[:80] + bytes((7, 12, 0)) + timer
    check()
    return SwitcherBaseResponse(await api._send_packet(label, frame.hex()))


async def set_direction(api, st, device_id, args, check):
    """Use the S201 control envelope only after validating its complete parameter tail."""
    if not can_write(st, "mounting_direction", args) or not re.fullmatch("[0-9a-fA-F]{6}", device_id):
        raise ValueError("Invalid V4 direction")
    if not callable(getattr(api, "_login", None)) or not callable(getattr(api, "_send_packet", None)):
        raise TypeError("Unsupported LAN library")
    timestamp, session = await api._login()
    if not session.successful:
        raise RuntimeError("No local session")
    control = bytes.fromhex(packets.SET_AUTO_OFF_SET_PACKET.format(
        session.session_id, timestamp, device_id, "00000000"
    ))
    if (
        len(control) != 87 or control[:8] != bytes.fromhex("fef05b0002320102")
        or control[80:] != bytes((4, 4, 0, 0, 0, 0, 0))
    ):
        raise ValueError("Unexpected S201 control header")
    # Sub-operation 5 carries exactly one direction byte. Never submit the template.
    frame = control[:2] + (88).to_bytes(2, "little") + control[4:80] + bytes((5, 1, 0, args["direction"]))
    check()
    if not SwitcherBaseResponse(await api._send_packet("set direction", frame.hex())).successful:
        raise ValueError("Direction response missing")


def model_for(st: dict) -> LanModel | None:
    """Require the LAN adapter and cloud inventory to agree on model and line."""
    code = model_code(st.get("device_type"))
    line, kind = st.get("line_no", 0), st.get("line_type", 0)
    if not code or type(line) is not int or type(kind) is not int:
        return None
    family, _, _ = classify_line(code, line, kind)
    if family is Family.UNKNOWN or st.get("family") != family.value:
        return None
    if family is not Family.MIX and (line or kind):
        return None
    return MODELS.get(code)


def _index(st: dict) -> int:
    """LAN numbers each kind separately. Count even lines not shared with us."""
    if st["family"] != Family.MIX:
        return 0
    lines = PANEL_LINES[st["device_type"].upper()]
    return lines[:st["line_no"] - 1].count(st["line_type"])


def _light_index(api: SwitcherApi | SL04Client, st: dict) -> int:
    if isinstance(api, SL04Client) and st["device_type"].lower() != SL04.hex_rep:
        raise TypeError("Mismatched Switcher SL04 client")
    return _index(st)


def _breeze_supported(st: dict, args: dict) -> bool:
    remote = args.get("remote")
    target = args.get("target_temp", 0)
    update = args.get("update_state", False)
    if (
        not isinstance(remote, SwitcherBreezeRemote)
        or not remote.remote_id
        or remote.remote_id != st.get("remote_id")
        or args.keys() - _BREEZE_FIELDS.keys() - {"remote", "target_temp", "update_state"}
        or type(target) is not int
        or type(update) is not bool
        or any(args.get(k) is not None and not isinstance(args[k], t)
               for k, t in _BREEZE_FIELDS.items())
    ):
        return False
    mode, fan, swing = args.get("mode"), args.get("fan_level"), args.get("swing")
    if not (args.get("state") or mode or fan or swing or target):
        return False
    if mode is not None and mode not in remote.supported_modes:
        return False
    if target and not remote.min_temperature <= target <= remote.max_temperature:
        return False
    # A separate swing request mixed with other fields would send two IR signals.
    if swing is not None and remote.separated_swing_command:
        return not (update or target or mode or fan or args.get("state"))
    return True


def can_write(st: dict, op: str, args: dict) -> bool:
    """Check a command without sending it, including exact LAN timer granularity."""
    if model_for(st) is None or not isinstance(args, dict):
        return False
    family = Family(st["family"])
    code = st["device_type"]
    if op == "power":
        seconds = args.get("seconds")
        if (
            args.keys() != {"on", "seconds"} or type(args["on"]) is not bool
            or type(seconds) is not int or not 0 <= seconds <= 150 * 60 or seconds % 60
        ):
            return False
        if family is Family.MIX:
            return st["line_type"] == LIGHT_LINE and (
                seconds == 0 or (args["on"] and st.get("timed") is True)
            )
        return family in (Family.PLUG, Family.BATH_HEATER) and (
            seconds == 0 or (args["on"] and is_timed(code) and st.get("timed", True) is True)
        )
    if op == "light_auto_off":
        seconds = args.get("seconds")
        return (
            family is Family.MIX and st["line_type"] == LIGHT_LINE
            and st.get("owner") is True and args.keys() == {"seconds"}
            and type(seconds) is int and seconds % 60 == 0
            and (seconds == 0 or 61 * 60 <= seconds <= 1439 * 60)
        )
    if op == "shutdown":
        seconds = args.get("seconds")
        return (
            family is Family.PLUG and is_water_heater(code) and st.get("boiler", True) is True
            and args.keys() == {"seconds"} and type(seconds) is int
            and seconds % 60 == 0 and auto_shutdown_valid(family, seconds)
        )
    if op == "mounting_direction":
        return (
            family is Family.PLUG and code.upper() == "0317" and st.get("owner") is True
            and args.keys() == {"direction"} and type(args["direction"]) is int
            and 1 <= args["direction"] <= 4
        )
    if op == "plug_auto_off":
        # The Power Plug's unlimited setting exceeds the library's range.
        seconds = args.get("seconds")
        return (
            family is Family.PLUG and code.upper() == "01A8"
            and st.get("owner") is True and not st.get("boiler")
            and args.keys() == {"seconds"} and type(seconds) is int
            and seconds % 60 == 0 and 61 * 60 <= seconds <= 1439 * 60
        )
    if op == "breeze":
        return family is Family.AIRCON and _breeze_supported(st, args)
    if family is Family.CURTAIN or (family is Family.MIX and st["line_type"] == CURTAIN_LINE):
        if op == "position":
            return (args.keys() == {"position"} and type(args["position"]) is int
                    and 0 <= args["position"] <= 100)
        if op == "lock":
            return args.keys() == {"locked"} and type(args["locked"]) is bool
        return op == "stop" and not args
    return False


def _frame(response, end: int) -> bytes:
    """Reject partial reads. aioswitcher's successful flag only checks for data."""
    raw = getattr(response, "unparsed_response", None)
    # End is exclusive of the four trailing checksum bytes. The frame's
    # declared little-endian length includes those bytes.
    if (
        getattr(response, "successful", False) is not True
        or not isinstance(raw, bytes)
        or len(raw) < end + 4
        or raw[:2] != b"\xfe\xf0"
        or int.from_bytes(raw[2:4], "little") != len(raw)
    ):
        raise ValueError("Invalid or incomplete Switcher state response")
    return raw


def _seconds(value: str) -> int:
    """Duration strings can exceed 24 hours. Reject signed counter sentinels."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2,7}:[0-5][0-9]:[0-5][0-9]", value):
        raise ValueError("Invalid Switcher duration")
    hours, minutes, seconds = map(int, value.split(":"))
    total = hours * 3600 + minutes * 60 + seconds
    if total > 0x7FFF_FFFF:
        raise ValueError("Invalid Switcher duration")
    return total


def _power_state(response, st: dict) -> dict:
    heater = st["family"] == Family.BATH_HEATER
    raw = _frame(response, 108 if heater else 101)
    if (
        not isinstance(response.state, DeviceState)
        or (not heater and raw[76] != 0)
        or type(response.power_consumption) is not int
        or not 0 <= response.power_consumption <= 65535
    ):
        raise ValueError("Invalid Switcher power reading")
    remaining = _seconds(response.time_left)
    limit = _seconds(response.auto_shutdown)
    data = {
        "on": response.state is DeviceState.ON,
        "power_raw": response.power_consumption,
        "remaining": remaining,
        "lasttime": remaining,
        "secs_on": _seconds(response.time_on),
        "autoclosing": limit,
        "isdelay": None,  # LAN does not expose a reliable delay-mode flag.
    }
    if st["device_type"].upper() == "0317" and len(raw) == 107 and raw[101] in range(1, 5):
        # S201 status begins at byte 75. Direction is at offset 26.
        data["mounting_direction"] = raw[101]
    if is_timed(st["device_type"]):
        data["auto_shutdown_s"] = limit
    return data


def _timer_fields(state) -> dict:
    """Treat the timer block as a unit. Never confirm from partial counters."""
    if (
        state.isdelay not in (0, 1) or state.remaining is None
        or state.secs_on is None or state.autoclosing is None
        or state.autoclosing > 86400 or state.autoclosing % 60
    ):
        return {}
    return {
        "remaining": state.remaining, "lasttime": state.lasttime,
        "secs_on": state.secs_on, "autoclosing": state.autoclosing, "isdelay": state.isdelay,
    }


def _breeze_state(response, st: dict) -> dict:
    raw = _frame(response, 92)
    # Unknown enums are coerced by aioswitcher into plausible defaults.
    if (
        not response.remote_id or response.remote_id != st.get("remote_id")
        or raw[78] not in (0, 1) or raw[79] not in range(1, 6)
        or raw[81] >> 4 > 3 or raw[81] & 15 not in (0, 1)
        or not isinstance(response.state, DeviceState)
        or not isinstance(response.mode, ThermostatMode)
        or not isinstance(response.fan_level, ThermostatFanLevel)
        or not isinstance(response.swing, ThermostatSwing)
    ):
        raise ValueError("Invalid Switcher Breeze state or mismatched remote")
    return {
        "on": response.state is DeviceState.ON,
        "remote_id": response.remote_id,
        "temperature": response.temperature,
        "target_temp": response.target_temperature,
        "mode": int(response.mode.value, 16),
        "fan": int(response.fan_level.value, 16),
        "swing": response.swing is ThermostatSwing.ON,
        **_timer_fields(parse_aircon(raw[75:-4])),
    }


async def read(api: SwitcherApi | SL04Client, st: dict) -> dict:
    """Read only the indicated model and circuit, returning fresh state fields."""
    if model_for(st) is None:
        raise ValueError("Unsupported Switcher LAN model or line")
    family = Family(st["family"])
    # Unlike the API argument, the response uses the absolute circuit ordinal.
    offset = 76 + 16 * (st["line_no"] - 1 if family is Family.MIX else 0)
    if family is Family.MIX and st["line_type"] == LIGHT_LINE:
        light = await api.get_light_state(index=_light_index(api, st))
        raw = _frame(light, offset + 1)
        if raw[offset] not in (0, 1) or not isinstance(light.state, DeviceState):
            raise ValueError("Invalid Switcher light state")
        result = {"on": light.state is DeviceState.ON}
        if len(raw) in (96, 112, 128, 144, 148):
            state = parse_mix_line(raw[75:-4], st["line_no"], LIGHT_LINE)
            if state.on is result["on"]:
                result.update(_timer_fields(state))
                if "autoclosing" in result:
                    result["auto_shutdown_s"] = result["autoclosing"]
        return result
    if isinstance(api, SL04Client):
        raise TypeError("Mismatched Switcher SL04 client")
    if family is Family.PLUG:
        return _power_state(await api.get_state(), st)
    if family is Family.BATH_HEATER:
        return _power_state(await api.get_heater_state(), st)
    if family is Family.AIRCON:
        return _breeze_state(await api.get_breeze_state(), st)

    response = await api.get_shutter_state(index=_index(st))
    raw = _frame(response, offset + 4)
    if (
        type(response.position) is not int or not 0 <= response.position <= 100
        or raw[offset + 1] not in (0, 1)
        or not isinstance(response.direction, ShutterDirection)
        or not isinstance(response.child_lock, ShutterChildLock)
    ):
        raise ValueError("Invalid Switcher shutter state")
    result = {
        "on": response.position > 0,
        "position": response.position,
        "moving_up": response.direction is ShutterDirection.SHUTTER_UP,
        "moving_down": response.direction is ShutterDirection.SHUTTER_DOWN,
        "locked": response.child_lock is ShutterChildLock.ON,
    }
    if len(raw) in (88, 96, 112, 128, 144, 148):
        state = (parse_mix_line(raw[75:-4], st["line_no"], CURTAIN_LINE)
                 if family is Family.MIX else parse_curtain(raw[75:-4]))
        if state.position == response.position:
            result.update(calibrated=state.calibrated, shutter_mode=state.shutter_mode)
    return result


async def set_light_timer(api, st: dict, op: str, args: dict, check: Callable[[], object]) -> None:
    """Use the normal type-2 lighting envelope for a timed run or a per-line limit."""
    if (
        st.get("family") != Family.MIX or op not in ("power", "light_auto_off")
        or not can_write(st, op, args) or (op == "power" and not args["seconds"])
    ):
        raise ValueError("Invalid light timer command")
    line = st["line_no"]
    if (
        _light_index(api, st) + 1 != line
        or not getattr(api, "_token", None)
        or not re.fullmatch("[0-9a-fA-F]{6}", getattr(api, "_device_id", ""))
    ):
        raise ValueError("Unrecognized light circuit")
    compat = isinstance(api, SL04Client)
    if compat:
        timestamp, _ = await api._session()
    else:
        if not callable(getattr(api, "_login", None)) or not callable(getattr(api, "_send_packet", None)):
            raise TypeError("Unsupported LAN library")
        timestamp, session = await api._login()
        if not session.successful:
            raise RuntimeError("No local session")
    raw = bytes.fromhex(packets.GENERAL_TOKEN_COMMAND.format(
        timestamp, api._device_id, api._token, packets.SET_LIGHT_PRECOMMAND, f"{line:02x}01",
    ))
    if (
        raw[:8] != bytes.fromhex("fef0000003050102")
        or raw[-10:] != bytes((0x37, 10, 6, 0, line, 1, 0, 0, 0, 0))
    ):
        raise ValueError("Unexpected lighting template")
    # 0x0a has an on/off byte before the duration. 0x0b sets only the limit.
    prefix = raw[:-4] if op == "power" else raw[:-10] + bytes((0x37, 11, 5, 0, line))
    frame = (prefix + args["seconds"].to_bytes(4, "little")).hex()
    check()
    reply = await api._exchange(frame) if compat else await api._send_packet("light timer", frame)
    if not SwitcherBaseResponse(reply).successful:
        raise RuntimeError("Missing light timer acknowledgment")


async def write(api: SwitcherApi | SL04Client, st: dict, op: str, args: dict) -> None:
    """Dispatch once. The caller must confirm with a subsequent read."""
    if not can_write(st, op, args):
        raise ValueError("Unsupported Switcher LAN command or arguments")
    if op == "power" and st["family"] == Family.MIX and not args["seconds"]:
        response = await api.set_light(
            DeviceState.ON if args["on"] else DeviceState.OFF, index=_light_index(api, st)
        )
    elif isinstance(api, SL04Client):
        raise TypeError("Mismatched Switcher SL04 client")
    elif op == "power" and st["family"] != Family.MIX:
        response = await api.control_device(
            Command.ON if args["on"] else Command.OFF, minutes=args["seconds"] // 60
        )
    elif op in ("shutdown", "plug_auto_off"):
        response = await api.set_auto_shutdown(timedelta(seconds=args["seconds"]))
    elif op == "position":
        response = await api.set_position(args["position"], index=_index(st))
    elif op == "stop":
        response = await api.stop_shutter(index=_index(st))
    elif op == "lock":
        response = await api.set_shutter_child_lock(
            ShutterChildLock.ON if args["locked"] else ShutterChildLock.OFF, index=_index(st)
        )
    elif op == "breeze":
        response = await api.control_breeze_device(**args)
    else:
        raise ValueError("Unsupported Switcher LAN command")
    if getattr(response, "successful", False) is not True:
        raise RuntimeError("Missing Switcher LAN acknowledgment")
