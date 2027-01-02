"""Opt-in CarPlay/voice shortcut buttons using existing HA entity actions."""

from __future__ import annotations

from time import monotonic

from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .shortcuts import SHORTCUTS, invocation, ready

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    """Apply option changes without reloading the integration or polling devices."""
    known = set()

    @callback
    def sync():
        buttons = entry.options.get(SHORTCUTS, {})
        registry = er.async_get(hass)
        for uid in known.difference(buttons):
            entity = registry.async_get_entity_id("button", DOMAIN, uid)
            if entity and registry.async_get(entity).config_entry_id == entry.entry_id:
                registry.async_remove(entity)
            known.remove(uid)
        additions = []
        for uid, spec in buttons.items():
            if uid not in known:
                additions.append(ShortcutButton(entry, uid, spec))
                known.add(uid)
        if additions:
            async_add_entities(additions)

    async def updated(_hass, _entry):
        sync()

    sync()
    entry.async_on_unload(entry.add_update_listener(updated))


class ShortcutButton(CoordinatorEntity, ButtonEntity):
    """A press never forwards arbitrary input or retries a failed operation."""

    _attr_has_entity_name = True
    _busy = False
    _next_press = 0.0

    def __init__(self, entry, uid, spec):
        super().__init__(entry.runtime_data)
        self._entry = entry
        self._spec = spec
        self._attr_unique_id = uid
        self._attr_translation_key = spec["command"]
        self._attr_translation_placeholders = {"target": spec["entity"]}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self._entry.async_on_state_change(self.async_write_ha_state))
        targets = [self._spec["entity"]]
        if "timer" in self._spec:
            targets.append(self._spec["timer"])
        self.async_on_remove(async_track_state_change_event(
            self.hass, targets, self._target_changed,
        ))

    @callback
    def _target_changed(self, _event):
        self.async_write_ha_state()

    @property
    def available(self):
        return (
            self._entry.options.get(SHORTCUTS, {}).get(self.unique_id) == self._spec
            and ready(self.hass, self._entry, self._spec)
        )

    async def async_press(self):
        if not self.available or self._busy or monotonic() < self._next_press:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="shortcut_unavailable")
        self._busy = True
        try:
            domain, service, data = invocation(self._spec)
            await self.hass.services.async_call(
                domain, service, data, blocking=True, context=self._context,
            )
        finally:
            self._next_press = monotonic() + 2
            self._busy = False
