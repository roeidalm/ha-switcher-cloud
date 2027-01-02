"""Explicit fixed commands for HA buttons. Only bind existing account entities."""

from __future__ import annotations

from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig

from .const import DOMAIN
from .devices import Family, classify_line, is_timed, model_code
from .lan_discovery import _mac
from .local_reports import _entity

SHORTCUTS = "shortcuts"
MINUTES = (5, 10, 15, 20, 30, 45, 60, 90)
COVERS = ("open_cover", "stop_cover", "close_cover", "half_open")


def choices(hass, entry, key):
    """Rebuild every allowed command from the current model, circuit and HA registry."""
    co = entry.runtime_data
    row = (co.data or {}).get(key, {})
    did, line, kind = (row.get(k, 0) for k in ("did_int", "line_no", "line_type"))
    mac, code = _mac(row.get("dmac")), model_code(row.get("device_type"))
    if (
        not mac or not code or type(row.get("owner")) is not bool
        or any(type(n) is not int for n in (did, line, kind))
        or did <= 0 or key != (f"{did}_L{line}" if line else str(did))
    ):
        return {}
    family = classify_line(code, line, kind)[0]
    if (family is Family.UNKNOWN or row.get("family") != family
            or family is not Family.MIX and (line or kind)):
        return {}
    try:
        entity = _entity(hass, co, {
            "config_entry_id": entry.entry_id, "did": did, "line_no": line,
        }, False)
    except HomeAssistantError:
        return {}
    reg = er.async_get(hass)
    identity = {
        "key": key, "model": code, "mac": mac, "kind": kind, "owner": row["owner"],
        "binding": reg.async_get(entity).id, "entity": entity,
    }
    domain = entity.split(".")[0]
    if domain == "climate":
        identity["profile"] = row.get("remote_id")
    commands = COVERS if domain == "cover" else ("turn_on", "turn_off")
    result = {c: {**identity, "command": c} for c in commands}
    if is_timed(code):
        result.pop("turn_on")  # Heating shortcuts always have an explicit duration.
    if domain == "climate" and (
        row.get("control_mode") == "local" or row.get("_lan_restored")
        or row.get("autoclosing") is None or not co.lan.cloud_available
        or row.get("cloud_online") is False
    ):
        return result
    if domain == "climate" or (row.get("timed") is True and (is_timed(code) or domain == "light")):
        if domain == "light":
            timer = reg.async_get_entity_id("number", DOMAIN, f"{DOMAIN}_{key}_run_timer")
            item = reg.async_get(timer) if timer else None
            if not item or item.config_entry_id != entry.entry_id or item.disabled:
                return result
            identity.update(timer=timer, timer_binding=item.id)
        limit = row.get("auto_shutdown_s") or row.get("autoclosing") or 0
        for minutes in MINUTES:
            if isinstance(limit, (int, float)) and 0 < limit < minutes * 60:
                continue
            command = f"run_{minutes}"
            result[command] = {**identity, "command": command}
    return result


def ready(hass, entry, spec):
    """No cloud fallback for revoked access, stale states or reassigned targets."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    co = entry.runtime_data
    row = (co.data or {}).get(spec["key"], {})
    try:
        co.require_device(spec["key"], allow_restored=True)
    except HomeAssistantError:
        return False
    if (
        co.client.auth_error or not co.last_update_success or not row.get("online")
        or not (co.lan.cloud_available or row.get("owner") is True and row.get("state_source") == "lan")
        or choices(hass, entry, spec["key"]).get(spec["command"]) != spec
    ):
        return False
    for target in {spec["entity"], spec.get("timer", spec["entity"])}:
        current = hass.states.get(target)
        if not current or current.state in ("unknown", "unavailable"):
            return False
    return True


def invocation(spec):
    """Called only after an exact match. Never take a service name from user input."""
    domain = spec["entity"].split(".")[0]
    command = spec["command"]
    data = {"entity_id": spec["entity"]}
    if command.startswith("run_"):
        minutes = int(command[4:])
        if domain == "light":
            return "number", "set_value", {"entity_id": spec["timer"], "value": minutes}
        service = "breeze_turn_on_with_timer" if domain == "climate" else "turn_on_with_timer"
        return DOMAIN, service, {**data, "timer_minutes": minutes}
    if command == "half_open":
        return "cover", "set_cover_position", {**data, "position": 50}
    return domain, command, data


class ShortcutSteps:
    """A config entry option per shortcut. Removing one needs no live target."""

    async def async_step_shortcuts(self, user_input=None):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        if user_input is None:
            self._saved_buttons = dict(entry.options.get(SHORTCUTS, {}))
            self._button_targets = {}
            for key in entry.runtime_data.data or {}:
                if commands := choices(self.hass, entry, key):
                    self._button_targets[key] = commands
            candidates = {
                key: next(iter(commands.values()))["entity"]
                for key, commands in self._button_targets.items()
            }
            reg = er.async_get(self.hass)
            for uid, spec in self._saved_buttons.items():
                button = reg.async_get_entity_id("button", DOMAIN, uid)
                candidates[uid] = f"− {button or spec['entity']} · {spec['command']}"
            if not candidates:
                return self.async_abort(reason="assistant_none")
            return self.async_show_form(
                step_id="shortcuts", last_step=False,
                data_schema=vol.Schema({vol.Required("device"): vol.In(candidates)}),
            )
        self._button_key = user_input["device"]
        if self._button_key in self._saved_buttons:
            return await self.async_step_shortcut_remove()
        return await self.async_step_shortcut_add()

    async def async_step_shortcut_add(self, user_input=None):
        key = self._button_key
        commands = self._button_targets[key]
        entry = self.config_entry
        if user_input is None:
            return self.async_show_form(
                step_id="shortcut_add", last_step=True,
                description_placeholders={"entity": next(iter(commands.values()))["entity"]},
                data_schema=vol.Schema({
                    vol.Required("command"): SelectSelector(SelectSelectorConfig(
                        options=list(commands), translation_key="shortcut_command",
                    )),
                    vol.Required("confirm", default=False): bool,
                }),
            )
        if user_input["confirm"] is not True:
            return self.async_abort(reason="cancelled")
        spec = commands[user_input["command"]]
        if entry.options.get(SHORTCUTS, {}) != self._saved_buttons or not ready(self.hass, entry, spec):
            return self.async_abort(reason="stale")
        if spec in self._saved_buttons.values():
            return self.async_abort(reason="shortcut_exists")
        self._saved_buttons[f"shortcut_{uuid4().hex}"] = spec
        return self.async_create_entry(title="", data={**entry.options, SHORTCUTS: self._saved_buttons})

    async def async_step_shortcut_remove(self, user_input=None):
        spec = self._saved_buttons[self._button_key]
        if user_input is None:
            return self.async_show_form(
                step_id="shortcut_remove", last_step=True,
                description_placeholders={"entity": spec["entity"], "command": spec["command"]},
                data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            )
        if user_input["confirm"] is not True:
            return self.async_abort(reason="cancelled")
        if self.config_entry.options.get(SHORTCUTS, {}) != self._saved_buttons:
            return self.async_abort(reason="stale")
        del self._saved_buttons[self._button_key]
        return self.async_create_entry(
            title="", data={**self.config_entry.options, SHORTCUTS: self._saved_buttons},
        )
