"""Opt in to reading the shared unread feed on a Switcher notification."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState

from .account import StaleSelection
from .account_ui import local_time
from .const import CONF_DEVICE_EVENTS

_ALERTS = {
    "on": ("On", "הפעלה"),
    "off": ("Off", "כיבוי"),
    "peak_temperature": ("Peak temperature", "טמפרטורה מרבית"),
    "zero_current": ("Zero current", "הפסקת צריכה"),
    "up": ("Shutter up", "עליית תריס"),
    "down": ("Shutter down", "ירידת תריס"),
}


def _render_alerts(alerts: list[dict], hebrew: bool) -> str:
    return "\n\n".join(
        f"{local_time(item['created'] or item['received'])} · {_ALERTS[item['event']][hebrew]}"
        for item in alerts if item.get("event") in _ALERTS
    ) or "—"


class EventSteps:
    async def async_step_event_options(self, user_input=None):
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})
        rows = "—"
        if self.config_entry.state is ConfigEntryState.LOADED:
            try:
                recent = await self.config_entry.runtime_data.inbox.async_recent_events(6)
            except StaleSelection:
                pass
            else:
                rows = _render_alerts(recent["events"], self.hass.config.language in ("he", "iw"))
        return self.async_show_form(
            step_id="event_options",
            description_placeholders={"event_rows": rows},
            data_schema=vol.Schema(
                {vol.Required(CONF_DEVICE_EVENTS, default=options.get(CONF_DEVICE_EVENTS, False)): bool}
            ),
        )
