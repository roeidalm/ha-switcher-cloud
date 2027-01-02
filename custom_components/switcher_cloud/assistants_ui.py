"""Let administrators review CarPlay targets and HA voice exposure per entity."""

from __future__ import annotations

from dataclasses import dataclass

import voluptuous as vol
from homeassistant.components.homeassistant import exposed_entities as exposure
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .devices import Family, classify_line
from .local_reports import _entity
from .shortcuts import SHORTCUTS, choices

_NEVER_EXPOSED = getattr(exposure, "CLOUD_NEVER_EXPOSED_ENTITIES", frozenset())
_ASSISTANTS = {
    "conversation": "Assist",
    "cloud.google_assistant": "Google Assistant",
    "cloud.alexa": "Alexa",
}


@dataclass(frozen=True)
class _VoiceTarget:
    entity: str
    identity: tuple
    enabled: tuple[str, ...]
    disabled: tuple[str, ...]


class AssistantSteps:
    """Require confirmation for a change to one HA entity and one assistant."""

    def _voice_targets(self):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return {}
        co = entry.runtime_data
        targets = {}
        for key, st in (co.data or {}).items():
            did = st.get("did_int")
            line = st.get("line_no", 0)
            kind = st.get("line_type", 0)
            if (
                type(did) is not int or type(line) is not int or type(kind) is not int
                or key != (f"{did}_L{line}" if line else str(did))
                or not st.get("device_type")
            ):
                continue
            family = classify_line(st["device_type"], line, kind)[0]
            if family is Family.UNKNOWN or st.get("family") != family:
                continue
            entities = {}
            reg = er.async_get(self.hass)
            try:
                entities[key] = _entity(self.hass, co, {
                    "config_entry_id": entry.entry_id, "did": did, "line_no": line,
                }, False)
            except HomeAssistantError:
                pass
            if st.get("boiler"):
                entities[f"{key}:heater"] = reg.async_get_entity_id(
                    "water_heater", DOMAIN, f"{DOMAIN}_{key}_heater"
                )
            for uid, spec in entry.options.get(SHORTCUTS, {}).items():
                if spec["key"] == key and choices(self.hass, entry, key).get(spec["command"]) == spec:
                    entities[f"{key}:{uid}"] = reg.async_get_entity_id("button", DOMAIN, uid)
            for slot, entity in entities.items():
                item = reg.async_get(entity) if entity else None
                if (
                    not item or item.disabled or item.config_entry_id != entry.entry_id
                    or entity in _NEVER_EXPOSED
                ):
                    continue
                # HA's async_should_expose persists defaults on a first read.
                flags = {
                    name: item.options.get(name, {}).get("should_expose")
                    for name in _ASSISTANTS
                }
                targets[slot] = _VoiceTarget(entity, (
                    entry.entry_id, item.id, did, line, kind, st.get("device_type"),
                    st.get("dmac"), st.get("owner"),
                ), tuple(a for a in flags if flags[a] is True),
                    tuple(a for a in flags if flags[a] is False))
        return targets

    async def async_step_assistants(self, user_input=None):
        targets = self._voice_targets()
        if not targets:
            return self.async_abort(reason="assistant_none")
        if user_input is None:
            self._voice_choices = targets
            return self.async_show_form(
                step_id="assistants", last_step=False,
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In({k: v.entity for k, v in targets.items()}),
                    vol.Required("assistant", default="conversation"): vol.In(_ASSISTANTS),
                }),
            )
        key = user_input["device"]
        self._voice_key, self._assistant = key, user_input["assistant"]
        if not targets.get(key) or targets[key] != self._voice_choices.get(key):
            return self.async_abort(reason="stale")
        return await self.async_step_assistant_review()

    async def async_step_assistant_review(self, user_input=None):
        target = self._voice_choices[self._voice_key]
        if self._voice_targets().get(self._voice_key) != target:
            return self.async_abort(reason="stale")
        current = self._assistant in target.enabled
        if user_input is None:
            return self.async_show_form(
                step_id="assistant_review", last_step=True,
                description_placeholders={
                    "entity": target.entity,
                    "assistant": _ASSISTANTS[self._assistant],
                    "disabled": ", ".join(_ASSISTANTS[k] for k in target.disabled) or "—",
                    "enabled": ", ".join(_ASSISTANTS[k] for k in target.enabled) or "—",
                },
                data_schema=vol.Schema({
                    vol.Required("expose", default=current): bool,
                    vol.Required("confirm", default=False): bool,
                }),
            )
        desired = user_input["expose"]
        if user_input["confirm"] is not True or (
            desired is current and (current or self._assistant in target.disabled)
        ):
            return self.async_abort(reason="cancelled")
        co = self.config_entry.runtime_data
        if desired and (not co.last_update_success or not co.lan.cloud_available
                        or not (co.data or {}).get(self._voice_key.partition(":")[0], {}).get("online")):
            return self.async_abort(reason="unavailable")
        try:
            exposure.async_expose_entity(self.hass, self._assistant, target.entity, desired)
            verified = self._voice_targets().get(self._voice_key)
            if (
                verified and target.identity == verified.identity and target.entity == verified.entity
                and self._assistant in (verified.enabled if desired else verified.disabled)
            ):
                return self.async_abort(reason="assistant_saved")
        except (HomeAssistantError, KeyError, ValueError):
            pass
        return self.async_abort(reason="assistant_check")
