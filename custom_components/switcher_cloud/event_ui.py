"""Opt in to reading the shared unread feed on a Switcher notification."""
from __future__ import annotations

import voluptuous as vol

from .const import CONF_DEVICE_EVENTS


class EventSteps:
    async def async_step_event_options(self, user_input=None):
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})
        return self.async_show_form(
            step_id="event_options",
            data_schema=vol.Schema(
                {vol.Required(CONF_DEVICE_EVENTS, default=options.get(CONF_DEVICE_EVENTS, False)): bool}
            ),
        )
