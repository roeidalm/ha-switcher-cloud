"""Switcher Breeze IR commands for a remote already paired to the cloud device."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from aioswitcher.api.remotes import SwitcherBreezeRemote, SwitcherBreezeRemoteManager
from aioswitcher.device import DeviceState, ThermostatFanLevel, ThermostatMode, ThermostatSwing

from .devices import _head, body_write_params

MODES = {int(mode.value, 16): mode for mode in ThermostatMode}
FANS = {int(fan.value, 16): fan for fan in ThermostatFanLevel}


@lru_cache(maxsize=32)
def get_remote(remote_id: str) -> SwitcherBreezeRemote | None:
    """Look up and cache only requested remotes. Run in an executor (large local JSON)."""
    try:
        remote = SwitcherBreezeRemoteManager().get_remote(remote_id)
    except KeyError:
        return None
    return remote if remote.supported_modes else None


@dataclass(frozen=True)
class BreezeCommand:
    """An IR signal and the subset of WorkStatus that can confirm the request."""

    payload: bytes
    expected: dict[str, int | bool]
    duration: int = 0

    def confirmed(self, state: dict[str, Any]) -> bool:
        if self.duration and not (
            state.get("isdelay") == 1
            and 0 < state.get("remaining", 0) <= self.duration
            and state["remaining"] >= self.duration - 30
        ):
            return False
        return bool(state.get("online")) and all(
            state.get(field) == value for field, value in self.expected.items()
        )

    def body(self, did: int, uid: int, pwd_block: bytes) -> bytes:
        """OGEAPIUpdateIRMateControlRequest, 0x0201, sub 1, relation DID.

        aioswitcher's command already includes the four bytes of closeDuration
        before the UTF-8 IR value. Include them once in the little-endian length.
        """
        if len(pwd_block) != 32 or not 4 <= len(self.payload) < 65536:
            raise ValueError("Invalid Breeze command length")
        if len(self.payload) == 4 and not self.duration:
            raise ValueError("Empty Breeze IR command")
        return bytes(_head(did, uid, pwd_block, 1, len(self.payload))) + self.payload


def timed_command(
    remote: SwitcherBreezeRemote, state: dict[str, Any], minutes: int
) -> BreezeCommand:
    """BreezeHomeViewController.moveCloseDurationTime: an active AC needs no new IR."""
    seconds = minutes * 60
    limit = state.get("autoclosing")
    if not 1 <= minutes <= 1439 or limit is None or (limit > 0 and seconds > limit):
        raise ValueError("Timer exceeds the device limit or the limit is unknown")
    command = build_command(remote, state, power=True)
    wave = command.payload[4:] if command else b""
    return BreezeCommand(struct.pack("<I", seconds) + wave, {"on": True}, seconds)


def sync_state_body(state: dict[str, Any], uid: int, pwd_block: bytes, assume_on: bool) -> bytes:
    """0x0B03 (SyncACWorkState) updates Breeze's memory without transmitting IR."""
    mode, target, fan = state["mode"], state["target_temp"], state["fan"]
    if mode not in MODES or fan not in FANS or not 0 < target <= 255:
        raise ValueError("Incomplete AC state")
    values = bytes([assume_on, mode, target, (fan << 4) | int(state["swing"])])
    return body_write_params(state["did_int"], uid, pwd_block, {0x0B03: values})


def auto_off_body(did: int, uid: int, pwd_block: bytes, minutes: int) -> bytes:
    """0x0B09 (IRMateAutoOffTime) stores seconds. Zero is unlimited."""
    if minutes != 0 and not 60 <= minutes <= 1439:
        raise ValueError("Invalid auto-off minutes")
    return body_write_params(did, uid, pwd_block, {0x0B09: struct.pack("<I", minutes * 60)})


def build_command(
    remote: SwitcherBreezeRemote,
    state: dict[str, Any],
    *,
    power: bool | None = None,
    mode: ThermostatMode | None = None,
    temperature: float | None = None,
    fan: ThermostatFanLevel | None = None,
    swing: bool | None = None,
) -> BreezeCommand | None:
    """Resolve a full IR signal from the latest device state and one HA request."""
    on = state.get("on")
    if state.get("remote_id") != remote.remote_id or not isinstance(on, bool):
        raise ValueError("Breeze has no current state for this remote")
    if power is not None and power == on and mode is temperature is fan is swing is None:
        # Replaying a power command on a toggle-only AC can reverse its state.
        return None
    if power is None and not on:
        raise ValueError("Choose an HVAC mode or turn on the air conditioner first")
    desired = on if power is None else power
    mode = mode or MODES.get(state.get("mode"))
    if mode not in remote.modes_features:
        raise ValueError("Unsupported Breeze mode")
    features = remote.modes_features[mode]
    expected: dict[str, int | bool] = {"on": desired}
    if desired:
        expected["mode"] = int(mode.value, 16)
    if swing is not None:
        if not features["swing"]:
            raise ValueError("Swing is unavailable in this mode")
        expected["swing"] = swing
        if remote.separated_swing_command:
            command = remote.build_swing_command(
                ThermostatSwing.ON if swing else ThermostatSwing.OFF
            )
            return BreezeCommand(bytes.fromhex(command.command), expected)
    if fan is not None:
        if fan not in features["fan_levels"]:
            raise ValueError("Unsupported fan level for this mode")
        expected["fan"] = int(fan.value, 16)
    else:
        fan = FANS.get(state.get("fan"))
        if fan not in features["fan_levels"]:
            fan = next(
                (f for f in FANS.values() if f in features["fan_levels"]), ThermostatFanLevel.AUTO
            )
    if temperature is not None:
        if not features["temperature_control"] or not float(temperature).is_integer():
            raise ValueError("This mode requires a supported whole-degree target")
        expected["target_temp"] = int(temperature)
    target = int(temperature if temperature is not None else state.get("target_temp") or 0)
    if (
        desired
        and features["temperature_control"]
        and not (remote.min_temperature <= target <= remote.max_temperature)
    ):
        raise ValueError("Set a target within the paired remote's temperature range")
    use_swing = state.get("swing") if swing is None else swing
    command = remote.build_command(
        DeviceState.ON if desired else DeviceState.OFF,
        mode,
        target,
        fan,
        ThermostatSwing.ON
        if use_swing and features["swing"] and not remote.separated_swing_command
        else ThermostatSwing.OFF,
        DeviceState.ON if on else DeviceState.OFF,
    )
    return BreezeCommand(bytes.fromhex(command.command), expected)
