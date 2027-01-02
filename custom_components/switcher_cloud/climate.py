"""Climate control for Switcher Breeze using the paired remote's IR codes."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from aioswitcher.api.remotes import SwitcherBreezeRemote
from aioswitcher.device import DeviceState, ThermostatFanLevel, ThermostatMode, ThermostatSwing
from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    SWING_OFF,
    SWING_VERTICAL,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .breeze import (
    FANS,
    MODES,
    auto_off_body,
    build_command,
    get_remote,
    sync_state_body,
    timed_command,
)
from .const import DOMAIN
from .coordinator import SwitcherCloudConfigEntry, SwitcherCloudCoordinator
from .entity import SwitcherCloudEntity

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0

HVAC = {
    ThermostatMode.COOL: HVACMode.COOL,
    ThermostatMode.HEAT: HVACMode.HEAT,
    ThermostatMode.DRY: HVACMode.DRY,
    ThermostatMode.AUTO: HVACMode.HEAT_COOL,
    ThermostatMode.FAN: HVACMode.FAN_ONLY,
}
MODE = {value: key for key, value in HVAC.items()}
FAN = {
    ThermostatFanLevel.AUTO: FAN_AUTO,
    ThermostatFanLevel.LOW: FAN_LOW,
    ThermostatFanLevel.MEDIUM: FAN_MEDIUM,
    ThermostatFanLevel.HIGH: FAN_HIGH,
}
LEVEL = {value: key for key, value in FAN.items()}
SWING = {SWING_OFF: False, SWING_VERTICAL: True}
NATIVE_TEMPERATURE = hasattr(ClimateEntity, "native_temperature_unit")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SwitcherCloudConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover new and re-paired remotes without reading the IR database on the loop."""
    coordinator = entry.runtime_data
    remotes: dict[str, SwitcherBreezeRemote | None] = {}
    added: set[str] = set()

    async def load_remote(code: str) -> None:
        try:
            remotes[code] = await hass.async_add_executor_job(get_remote, code)
        except (OSError, ValueError):
            _LOGGER.warning("Could not load the Breeze IR database")
            return
        if remotes[code] is None:
            _LOGGER.warning("Unsupported Breeze remote. Only temperature is available")
            return
        # Refresh both previously added entities and those awaiting a first IR set.
        coordinator.async_update_listeners()

    @callback
    def discover() -> None:
        new = []
        for did, state in (coordinator.data or {}).items():
            code = state.get("remote_id")
            if state.get("device_type", "").upper() != "0E01" or not code:
                continue
            if code not in remotes:
                remotes[code] = None  # avoid repeated loads of missing or pending remotes
                entry.async_create_task(hass, load_remote(code), "switcher_cloud_breeze_remote")
            elif remotes[code] is not None and did not in added:
                added.add(did)
                new.append(BreezeClimate(coordinator, did, remotes))
        if new:
            async_add_entities(new)

    entry.async_on_unload(coordinator.async_add_listener(discover))
    discover()
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "breeze_assume_state",
        {vol.Required("assume_on"): cv.boolean},
        "async_assume_state",
    )
    platform.async_register_entity_service(
        "breeze_turn_on_with_timer",
        {vol.Required("timer_minutes"): vol.All(cv.positive_int, vol.Range(min=1, max=1439))},
        "async_turn_on_with_timer",
    )
    platform.async_register_entity_service(
        "breeze_set_auto_off",
        {
            vol.Required("auto_off_minutes"): vol.All(
                cv.positive_int, vol.Any(0, vol.Range(min=60, max=1439))
            ),
            vol.Optional("confirm_disable", default=False): cv.boolean,
        },
        "async_set_auto_off",
    )


class BreezeClimate(SwitcherCloudEntity, ClimateEntity):
    """Breeze reports its last IR state. The AC does not acknowledge IR reception."""

    _attr_name = None
    _attr_target_temperature_step = 1
    _attr_assumed_state = True
    if NATIVE_TEMPERATURE:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: SwitcherCloudCoordinator,
        did: str,
        remotes: dict[str, SwitcherBreezeRemote | None],
    ) -> None:
        super().__init__(coordinator, did)
        self._attr_unique_id = f"switcher_cloud_{did}_climate"
        self._remotes = remotes
        self._write_lock = asyncio.Lock()
        self._refresh()

    @property
    def available(self) -> bool:
        state = self._st()
        return (
            super().available
            and state.get("device_type", "").upper() == "0E01"
            and self._remotes.get(state.get("remote_id")) is not None
            and isinstance(state.get("on"), bool)
            and (
                bool(state.get("device_pwd"))
                or (state.get("_lan_restored") is True and self.coordinator.lan.restored(self._did, state))
            )
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._refresh()
        super()._handle_coordinator_update()

    def _refresh(self) -> None:
        state = self._st()
        remote = self._remotes.get(state.get("remote_id"))
        if remote is None:
            return
        mode = MODES.get(state.get("mode"))
        features = remote.modes_features.get(mode, {})
        self._attr_hvac_modes = [HVACMode.OFF, *(HVAC[m] for m in remote.supported_modes)]
        self._attr_hvac_mode = HVAC.get(mode) if state.get("on") else HVACMode.OFF
        self._attr_supported_features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        # Keep combined set_temperature(hvac_mode=...) available across mode changes.
        if any(f["temperature_control"] for f in remote.modes_features.values()):
            self._attr_supported_features |= ClimateEntityFeature.TARGET_TEMPERATURE
            self._attr_min_temp = remote.min_temperature
            self._attr_max_temp = remote.max_temperature
        target = state.get("target_temp") if features.get("temperature_control") else None
        if NATIVE_TEMPERATURE:
            self._attr_native_current_temperature = state.get("temperature")
            self._attr_native_target_temperature = target or None
        else:
            self._attr_current_temperature = state.get("temperature")
            self._attr_target_temperature = target or None
        self._attr_fan_modes = [FAN[f] for f in FAN if f in features.get("fan_levels", ())]
        self._attr_fan_mode = None
        if self._attr_fan_modes:
            self._attr_supported_features |= ClimateEntityFeature.FAN_MODE
            self._attr_fan_mode = FAN.get(FANS.get(state.get("fan")))
        self._attr_swing_modes = []
        self._attr_swing_mode = None
        if features.get("swing"):
            self._attr_supported_features |= ClimateEntityFeature.SWING_MODE
            self._attr_swing_modes = list(SWING)
            self._attr_swing_mode = SWING_VERTICAL if state.get("swing") else SWING_OFF

    async def _send(
        self,
        *,
        power: bool | None = None,
        mode: HVACMode | None = None,
        temperature: float | None = None,
        fan: str | None = None,
        swing: str | None = None,
        timer_minutes: int | None = None,
    ) -> None:
        # Each IR frame carries the full setting. Build after the previous command
        # has been confirmed, so a fast fan change keeps the new temperature.
        async with self._write_lock:
            state = self._st()
            remote = self._remotes.get(state.get("remote_id"))
            if (not self.available or remote is None
                    or (timer_minutes is not None and state.get("_lan_restored"))):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="device_unavailable"
                )
            try:
                command = (
                    timed_command(remote, state, timer_minutes)
                    if timer_minutes is not None
                    else build_command(
                        remote,
                        state,
                        power=True if mode is not None else power,
                        mode=MODE[mode] if mode is not None else None,
                        temperature=temperature,
                        fan=LEVEL[fan] if fan is not None else None,
                        swing=SWING[swing] if swing is not None else None,
                    )
                )
                if command is None:
                    return
                client = self.coordinator.client
                body = None if state.get("_lan_restored") else command.body(
                    state["did_int"], client.uid, client.pwd_block(state["device_pwd"])
                )
            except (KeyError, ValueError, RuntimeError) as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="breeze_unsupported"
                ) from err
            local = None
            if timer_minutes is None:
                args: dict[str, Any] = {"remote": remote, "update_state": False}
                if mode is not None or power is not None:
                    args["state"] = DeviceState.ON if mode is not None or power else DeviceState.OFF
                if mode is not None:
                    args["mode"] = MODE[mode]
                if temperature is not None:
                    args["target_temp"] = int(temperature)
                if fan is not None:
                    args["fan_level"] = LEVEL[fan]
                if swing is not None:
                    args["swing"] = ThermostatSwing.ON if SWING[swing] else ThermostatSwing.OFF
                local = ("breeze", args)
            await self.coordinator.async_control(
                self._did, body, command.confirmed, relation_did=state["did_int"], local=local,
            )

    async def async_turn_on(self) -> None:
        await self._send(power=True)

    async def async_turn_off(self) -> None:
        await self._send(power=False)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            await self._send(mode=hvac_mode)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        await self._send(mode=kwargs.get("hvac_mode"), temperature=kwargs["temperature"])

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._send(fan=fan_mode)

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self._send(swing=swing_mode)

    async def async_turn_on_with_timer(self, timer_minutes: int) -> None:
        await self._send(timer_minutes=timer_minutes)

    async def async_assume_state(self, assume_on: bool) -> None:
        await self._write_settings(assume_on=assume_on)

    async def async_set_auto_off(
        self, auto_off_minutes: int, confirm_disable: bool = False
    ) -> None:
        if auto_off_minutes == 0 and not confirm_disable:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="breeze_disable"
            )
        await self._write_settings(minutes=auto_off_minutes)

    async def _write_settings(
        self, *, assume_on: bool | None = None, minutes: int | None = None
    ) -> None:
        async with self._write_lock:
            if not self.available or self._st().get("_lan_restored"):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="device_unavailable"
                )
            st = self._st()
            client = self.coordinator.client
            pwd = client.pwd_block(st["device_pwd"])
            try:
                if assume_on is not None:
                    body = sync_state_body(st, client.uid, pwd, assume_on)
                elif minutes is not None:
                    body = auto_off_body(st["did_int"], client.uid, pwd, minutes)
                else:
                    raise ValueError("Missing Breeze setting")
            except (KeyError, ValueError) as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="breeze_unsupported"
                ) from err
            await self.coordinator.async_write_breeze_params(self._did, body)
