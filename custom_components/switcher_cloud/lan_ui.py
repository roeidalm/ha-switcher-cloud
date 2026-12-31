"""Opt in to local control for one physical Switcher at a time."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from aioswitcher.device import DeviceType
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import DOMAIN
from .lan_api import model_for
from .lan_config import endpoint_errors, valid_config
from .lan_discovery import discover

_MODES = ["prefer_local", "local", "cloud"]
_SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off"))


def _identity(row: dict) -> tuple[DeviceType | None, str]:
    return model_for(row), str(row.get("dmac") or "")


def _devices(rows: dict) -> dict[str, dict]:
    """Group circuits by cloud DID. Skip ambiguous physical identities."""
    devices = {}
    ambiguous = set()
    for row in rows.values():
        did = row.get("did_int")
        if type(did) is not int or not 0 < did <= 0xFFFFFFFF:
            continue
        key = str(did)
        model, mac = _identity(row)
        if model is None or (key in devices and _identity(devices[key]) != (model, mac)):
            ambiguous.add(key)
            continue
        devices.setdefault(key, row)
    return {key: row for key, row in devices.items() if key not in ambiguous}


class LanSteps:
    """Offer stored routes for removal even after cloud sharing ends."""

    _lan_did: str
    _lan_mode: str
    _lan_targets: dict[str, tuple[DeviceType | None, str]]
    _lan_found: dict[str, str] | None

    def _lan_conflict(self, config: dict) -> bool:
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            for did, other in entry.options.get("lan", {}).items():
                if did == self._lan_did or not isinstance(other, dict):
                    continue
                if (
                    other.get("host") == config["host"]
                    or str(other.get("device_id")).lower() == config["device_id"]
                ):
                    return True
        return False

    def _lan_save(self, config: dict | None) -> ConfigFlowResult:
        options = dict(self.config_entry.options)
        routes = dict(options.pop("lan", {}))
        if config is None:
            routes.pop(self._lan_did, None)
        else:
            routes[self._lan_did] = config
        if routes:
            options["lan"] = routes
        self._lan_found = None
        return self.async_create_entry(title="", data=options)

    async def async_step_lan(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        devices = _devices(entry.runtime_data.data or {})
        routes = entry.options.get("lan", {})
        if user_input is None:
            self._lan_targets = {key: _identity(row) for key, row in devices.items()}
            labels = {
                key: f"{'●' if key in routes else '○'} {row.get('name') or 'Switcher'} (#{key})"
                for key, row in devices.items()
            }
            for key in routes:
                labels.setdefault(key, f"● Switcher (#{key})")
            if not labels:
                return self.async_abort(reason="lan_empty")
            return self.async_show_form(
                step_id="lan",
                data_schema=vol.Schema(
                    {
                        vol.Required("device"): vol.In(labels),
                        vol.Required("mode"): SelectSelector(
                            SelectSelectorConfig(options=_MODES, translation_key="lan_mode")
                        ),
                        vol.Required("discover", default=False): bool,
                    }
                ),
                last_step=False,
            )

        self._lan_did = user_input["device"]
        self._lan_mode = user_input["mode"]
        self._lan_found = None
        if self._lan_mode == "cloud":
            return self._lan_save(None)
        row = devices.get(self._lan_did)
        if row is None or self._lan_targets.get(self._lan_did) != _identity(row):
            return self.async_abort(reason="lan_removed")
        if user_input.get("discover") is True:
            found = await discover(self.hass, row)
            if found:
                self._lan_found = found
                return await self.async_step_lan_detected()
            return self._lan_form(errors={"base": "lan_not_found"})
        return await self.async_step_lan_manual()

    async def async_step_lan_detected(self, user_input=None) -> ConfigFlowResult:
        return self._lan_form(user_input)

    async def async_step_lan_manual(self, user_input=None) -> ConfigFlowResult:
        return self._lan_form(user_input)

    def _lan_form(self, user_input=None, *, errors=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        row = _devices(entry.runtime_data.data or {}).get(self._lan_did)
        model, mac = self._lan_targets[self._lan_did]
        if model is None or row is None or _identity(row) != (model, mac):
            return self.async_abort(reason="lan_removed")
        found = self._lan_found
        errors = errors or {}
        if user_input is not None:
            endpoint = found or user_input
            config = {
                "host": endpoint["host"].strip(),
                "device_id": endpoint["device_id"].strip().lower(),
                "device_key": endpoint["device_key"].strip().lower()
                if model.protocol_type == 1
                else "00",
                "token": user_input["token"].strip() if model.token_needed else None,
                "mode": self._lan_mode,
                "model": model.hex_rep.upper(),
                "dmac": mac,
            }
            errors = endpoint_errors(config, model)
            if self._lan_conflict(config):
                errors["base"] = "lan_conflict"
            if user_input.get("confirm") is not True:
                errors["confirm"] = "lan_permission"
            if not errors and valid_config(config):
                return self._lan_save(config)

        fields: dict[Any, Any] = {}
        if found:
            fields[vol.Required("target")] = vol.In(
                {"detected": f"{found['host']} · {found['device_id']}"}
            )
        else:
            fields[vol.Required("host")] = str
            fields[vol.Required("device_id")] = str
            if model.protocol_type == 1:
                fields[vol.Required("device_key")] = _SECRET
        if model.token_needed:
            fields[vol.Required("token")] = _SECRET
        fields[vol.Required("confirm", default=False)] = bool
        return self.async_show_form(
            step_id="lan_detected" if found else "lan_manual",
            description_placeholders={"device": self._lan_did, "model": model.value},
            errors=errors,
            data_schema=vol.Schema(fields),
            last_step=True,
        )
