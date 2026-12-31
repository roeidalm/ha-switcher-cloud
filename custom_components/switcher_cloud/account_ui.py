"""Local views of account devices, inbox monitoring and saved invitations."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig
from homeassistant.util import dt as dt_util

from .api import SwitcherApiError
from .devices import PRODUCTS, model_code
from .firmware import display_version


def local_time(epoch: int | None) -> str:
    if not epoch:
        return "—"
    return dt_util.as_local(datetime.fromtimestamp(epoch, UTC)).strftime("%Y-%m-%d %H:%M:%S")


def _device_lines(rows: list[dict]) -> str:
    """One line per physical device. Strip Markdown and links from remote names."""
    devices: dict[int, list] = {}
    for state in rows:
        devices.setdefault(state["did_int"], []).append(state)
    labels = []
    for circuits in devices.values():
        row = circuits[0]
        name = re.sub(r"[^\w .-]", " ", str(row.get("name") or ""))[:64].strip()
        code = model_code(row.get("device_type")) or "—"
        model = PRODUCTS.get(code, code)
        version = display_version(row.get("firmware")) or "—"
        online = "●" if any(item.get("online") for item in circuits) else "○"
        source = "LAN" if row.get("state_source") == "lan" else "Cloud"
        if row.get("state_source") == "unavailable":
            source = "—"
        labels.append(
            f"- {online} `{name or 'Switcher'}` · {model} · v{version} · ×{len(circuits)} · {source}"
        )
    return "\n".join(labels) or "—"


class AccountSteps:
    """A status page never refreshes the device list or consumes an inbox page."""

    async def async_step_inventory(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_init()
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        co = entry.runtime_data
        rows = [r for r in (co.data or {}).values() if r.get("did_int")]
        return self.async_show_form(
            step_id="inventory",
            description_placeholders={
                "success": "✓" if co.last_update_success and co.lan.cloud_available else "✗",
                "owned": _device_lines([r for r in rows if r.get("owner")]),
                "shared": _device_lines([r for r in rows if not r.get("owner")]),
            },
            data_schema=vol.Schema({}),
            last_step=False,
        )

    async def async_step_inbox_status(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        action = (user_input or {}).get("action", "status")
        if action == "back":
            return await self.async_step_init()
        if action == "saved":
            return await self._show_inbox(cached_only=True)
        if action not in ("status", "start", "stop"):
            return self.async_abort(reason="stale")
        try:
            state = await entry.runtime_data.inbox.async_watch(action)
        except (SwitcherApiError, OSError):
            return self.async_abort(reason="account_failed")
        last = state["last_read"]
        choices = ["status", "saved", "stop" if state["armed"] else "start", "back"]
        return self.async_show_form(
            step_id="inbox_status",
            description_placeholders={
                "watch": local_time(state["armed_until"]) if state["armed"] else "—",
                "signal": local_time(state["last_signal"]),
                "saved": str(state["saved_count"]),
                "storage": "✗" if state["storage_failed"] else "✓",
                "checked": local_time(last.get("attempted_at")),
                "success": ("✓" if last["success"] else "✗") if last else "—",
                **{
                    field: str(last.get(field, "—"))
                    for field in (
                        "rows", "first_rows", "shares", "actionable", "resolved",
                        "expired", "other", "remaining",
                    )
                },
            },
            data_schema=vol.Schema({
                vol.Required("action", default="status"): SelectSelector(
                    SelectSelectorConfig(options=choices, translation_key="watch_action")
                ),
            }),
            last_step=False,
        )
