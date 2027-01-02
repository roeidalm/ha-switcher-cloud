"""Opt in to local control for one physical Switcher at a time."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from uuid import uuid4

import voluptuous as vol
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
from .lan_cache import eligible
from .lan_config import LanModel, endpoint_errors, valid_config
from .lan_discovery import _mac, discover

_LOCAL_MODES = ["prefer_local", "local"]
_MARKERS = {"local": "●", "prefer_local": "◉"}
_SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off"))
_Identity = tuple[LanModel | None, str, bool]


def _identity(row: dict) -> _Identity:
    return model_for(row), str(row.get("dmac") or ""), row.get("owner") is True


def _reusable(config: dict | None, row: dict) -> bool:
    """Only reuse a complete binding for the same identifiable physical device."""
    model, mac, _ = _identity(row)
    return (
        model is not None
        and _mac(row.get("dmac")) is not None
        and config is not None
        and valid_config(config)
        and config["model"] == model.hex_rep.upper()
        and config["dmac"] == mac
    )


def _devices(rows: dict) -> dict[str, dict]:
    """Group circuits by cloud DID. Skip ambiguous physical identities."""
    devices = {}
    ambiguous = set()
    for row in rows.values():
        did = row.get("did_int")
        if type(did) is not int or not 0 < did <= 0xFFFFFFFF:
            continue
        key = str(did)
        identity = _identity(row)
        if identity[0] is None or (key in devices and _identity(devices[key]) != identity):
            ambiguous.add(key)
            continue
        devices.setdefault(key, row)
    return {key: row for key, row in devices.items() if key not in ambiguous}


class LanSteps:
    """Offer stored routes for removal even after cloud sharing ends."""

    _lan_did: str
    _lan_mode: str
    _lan_targets: dict[str, _Identity]
    _lan_routes: dict[str, dict]
    _lan_found: dict[str, str] | None

    def _lan_conflict(self, config: dict) -> bool:
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            for did, other in entry.options.get("lan", {}).items():
                if not isinstance(other, dict):
                    continue
                if did == self._lan_did and (
                    entry is self.config_entry
                    or (
                        other.get("model") == config["model"]
                        and other.get("dmac") == config["dmac"]
                        and _mac(config["dmac"]) is not None
                    )
                ):
                    continue
                if (
                    other.get("host") == config["host"]
                    or str(other.get("device_id")).lower() == config["device_id"].lower()
                ):
                    return True
        return False

    def _lan_changed(self) -> bool:
        """Do not replace or delete a binding another options flow just edited."""
        routes = self.config_entry.options.get("lan", {})
        return routes.get(self._lan_did) != self._lan_routes.get(self._lan_did)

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

    def _lan_picker(self, devices: dict, errors: dict | None = None) -> ConfigFlowResult:
        routes = self.config_entry.options.get("lan", {})
        self._lan_routes = deepcopy(routes)
        if match := getattr(self, "_matched", None):
            devices = {k: v for k, v in devices.items() if k == match[0]}
            routes = {k: v for k, v in routes.items() if k == match[0]}
        self._lan_targets = {key: _identity(row) for key, row in devices.items()}
        labels = {}
        for key, row in devices.items():
            marker = "○"
            if key in routes:
                marker = _MARKERS[routes[key]["mode"]] if _reusable(routes[key], row) else "◆"
            labels[key] = f"{marker} {row.get('name') or 'Switcher'} (#{key})"
        for key in routes:
            labels.setdefault(key, f"◆ Switcher (#{key})")
        if not labels:
            return self.async_abort(reason="lan_empty")
        fields = {
            vol.Required("device"): vol.In(labels),
            vol.Required("mode"): SelectSelector(
                SelectSelectorConfig(options=[*_LOCAL_MODES, "cloud"], translation_key="lan_mode")
            ),
            vol.Required("discover", default=False): bool,
        }
        if routes:
            fields[vol.Required("reuse", default=False)] = bool
        return self.async_show_form(
            step_id="lan", data_schema=vol.Schema(fields), errors=errors, last_step=False
        )

    async def async_step_lan(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        devices = _devices(entry.runtime_data.data or {})
        if user_input is None:
            return self._lan_picker(devices)

        self._lan_did = user_input["device"]
        if (match := getattr(self, "_matched", None)) and (
            self._lan_did != match[0] or not entry.runtime_data.last_update_success
            or not entry.runtime_data.lan.cloud_available or self._match_label() != match
        ):
            return self.async_abort(reason="stale")
        self._lan_mode = user_input["mode"]
        self._lan_found = None
        if self._lan_changed():
            return self.async_abort(reason="stale")
        if self._lan_mode == "cloud":
            return self._lan_save(None)
        row = devices.get(self._lan_did)
        if row is None or self._lan_targets.get(self._lan_did) != _identity(row):
            return self.async_abort(reason="lan_removed")
        if user_input.get("reuse") is True:
            if user_input.get("discover") is True:
                return self._lan_picker(devices, {"reuse": "lan_reuse_discovery"})
            if not _reusable(self._lan_routes.get(self._lan_did), row):
                return self._lan_picker(devices, {"reuse": "lan_cannot_reuse"})
            return await self.async_step_lan_reuse()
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

    async def async_step_lan_reuse(self, user_input=None) -> ConfigFlowResult:
        return self._lan_form(user_input, reuse=True)

    def _lan_reuse_form(self, saved: dict, model: LanModel, user_input) -> ConfigFlowResult:
        """Keep the destination and credentials together and out of editable fields."""
        if self._lan_conflict(saved):
            return self.async_abort(reason="lan_reuse_conflict")
        can_restore = self._lan_targets[self._lan_did][2] and eligible(saved)
        errors = {}
        if user_input is not None:
            if user_input.get("mode") not in _LOCAL_MODES:
                return self.async_abort(reason="stale")
            self._lan_mode = user_input["mode"]
            if user_input.get("confirm") is True:
                changed = {**saved, "mode": self._lan_mode}
                changed.pop("restart_id", None)
                if (
                    can_restore
                    and self._lan_mode == "local"
                    and user_input.get("cold_start") is True
                ):
                    changed["restart_id"] = uuid4().hex
                return self._lan_save(changed)
            errors = {"confirm": "lan_permission"}
        fields: dict[Any, Any] = {
            vol.Required("mode", default=self._lan_mode): SelectSelector(
                SelectSelectorConfig(options=_LOCAL_MODES, translation_key="lan_mode")
            )
        }
        if can_restore:
            fields[vol.Required("cold_start", default="restart_id" in saved)] = bool
        fields[vol.Required("confirm", default=False)] = bool
        return self.async_show_form(
            step_id="lan_reuse",
            description_placeholders={
                "model": model.value,
                "device": self._lan_did,
                "host": saved["host"],
                "device_id": saved["device_id"],
            },
            data_schema=vol.Schema(fields),
            errors=errors,
            last_step=True,
        )

    def _lan_form(self, user_input=None, *, errors=None, reuse=False) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        if self._lan_changed():
            return self.async_abort(reason="stale")
        row = _devices(entry.runtime_data.data or {}).get(self._lan_did)
        identity = self._lan_targets[self._lan_did]
        model, mac, _ = identity
        if model is None or row is None or _identity(row) != identity:
            return self.async_abort(reason="lan_removed")
        if reuse:
            saved = self._lan_routes.get(self._lan_did)
            if saved is None or not _reusable(saved, row):
                return self.async_abort(reason="lan_removed")
            return self._lan_reuse_form(saved, model, user_input)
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
