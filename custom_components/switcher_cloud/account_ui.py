"""Local views of account devices, inbox monitoring and saved invitations."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import voluptuous as vol
from aioswitcher.api import SWITCHER_TCP_PORT_TYPE1, SWITCHER_TCP_PORT_TYPE2
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig
from homeassistant.util import dt as dt_util

from .account import members, valid_nickname
from .api import SwitcherApiError
from .const import DOMAIN
from .devices import PRODUCTS, model_code
from .firmware import display_version
from .lan_config import MODELS
from .lan_discovery import _mac


def local_time(epoch: int | None) -> str:
    if not epoch:
        return "—"
    return dt_util.as_local(datetime.fromtimestamp(epoch, UTC)).strftime("%Y-%m-%d %H:%M:%S")


def _connection_note(row, lan):
    """Static requirements and saved restart expiry only. Never probe a destination."""
    code = model_code(row.get("device_type"))
    if code not in PRODUCTS:
        return ""
    model = MODELS.get(code)
    if not model or code == "0321":
        return " · UDP"
    port = SWITCHER_TCP_PORT_TYPE1 if model.protocol_type == 1 else SWITCHER_TCP_PORT_TYPE2
    credential = " · Key" if model.protocol_type == 1 else " · Token" if model.token_needed else ""
    note = f" · TCP {port}{credential}"
    if not _mac(row.get("dmac")):
        note += " · MAC?"
    if row.get("owner") and (expires := lan.restart_expiry(str(row["did_int"]))):
        note += f" · ↻ {local_time(expires)}"
    return note


def _device_lines(rows: list[dict], lan) -> str:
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
            + _connection_note(row, lan)
        )
    return "\n".join(labels) or "—"


class AccountSteps:
    """A status page never refreshes the device list or consumes an inbox page."""

    async def async_step_roster(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_sharing()
        try:
            users = await self._job(members, self._device_id)
        except (SwitcherApiError, OSError):
            return self.async_abort(reason="account_failed")

        def names(owner: bool) -> str:
            # Remote names and addresses must not be interpreted as Markdown.
            lines = []
            for user in users:
                if (user.role == 1) == owner:
                    label = re.sub(r"[^\w .@+-]", " ", f"{user.nickname} {user.account}")
                    lines.append(f"- `{label.strip()}` · #{user.uid}")
            return "\n".join(lines) or "—"

        return self.async_show_form(
            step_id="roster",
            description_placeholders={
                "did": str(self._device_id), "owner": names(True), "others": names(False),
            },
            data_schema=vol.Schema({}),
            last_step=False,
        )

    async def _account_action(self, service: str, **fields) -> ConfigFlowResult:
        entry = self.config_entry
        if (entry.state is not ConfigEntryState.LOADED or not self._access_uid
                or entry.runtime_data.client.uid != self._access_uid):
            return self.async_abort(reason="stale")
        try:
            result = await self.hass.services.async_call(
                DOMAIN, service, {"config_entry_id": entry.entry_id, **fields},
                blocking=True, return_response=True,
            )
        except HomeAssistantError as err:
            return self.async_abort(
                reason="stale" if err.translation_key == "account_selection" else "account_failed"
            )
        if service == "leave_shared_device" and result.get("removed") is not True:
            return self.async_abort(reason="leave_unverified")
        return self.async_create_entry(title="", data=dict(entry.options))

    async def async_step_nickname(self, user_input=None) -> ConfigFlowResult:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        errors = {}
        if user_input is None:
            self._access_uid = self.config_entry.runtime_data.client.uid
        else:
            name = user_input["nickname"].strip()
            if not valid_nickname(name):
                errors["nickname"] = "nickname"
            elif user_input.get("confirm") is not True:
                errors["confirm"] = "account_confirm"
            else:
                return await self._account_action("set_nickname", nickname=name, confirm=True)
        return self.async_show_form(
            step_id="nickname",
            data_schema=vol.Schema({
                vol.Required("nickname"): str, vol.Required("confirm", default=False): bool,
            }),
            errors=errors,
        )

    async def async_step_leave_shared(self, user_input=None) -> ConfigFlowResult:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        co = self.config_entry.runtime_data
        rows = list((co.data or {}).values())
        targets = {
            str(st["did_int"]): f"{st.get('name') or 'Switcher'} (#{st['did_int']})"
            for st in rows if st.get("owner") is False
        }
        for st in rows:
            if st.get("owner") is not False:
                targets.pop(str(st["did_int"]), None)
        if user_input is not None:
            did = user_input["device"]
            if did not in targets or targets[did] != self._leave_targets.get(did):
                return self.async_abort(reason="stale")
            if user_input.get("confirm") is True and user_input.get("confirm_did") == did:
                return await self._account_action(
                    "leave_shared_device", did=did, confirm_did=did, confirm=True,
                )
        else:
            self._access_uid = co.client.uid
            self._leave_targets = targets
        if not targets:
            return self.async_abort(reason="no_shared")
        return self.async_show_form(
            step_id="leave_shared",
            errors={"base": "leave_confirm"} if user_input is not None else {},
            data_schema=vol.Schema({
                vol.Required("device"): vol.In(self._leave_targets),
                vol.Required("confirm_did"): str,
                vol.Required("confirm", default=False): bool,
            }),
        )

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
                "owned": _device_lines([r for r in rows if r.get("owner")], co.lan),
                "shared": _device_lines([r for r in rows if not r.get("owner")], co.lan),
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
