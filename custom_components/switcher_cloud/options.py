"""Interactive invitation and sharing management, with explicit confirmation."""

from __future__ import annotations

from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult, OptionsFlow
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .account import (
    Invitation,
    Member,
    Rejected,
    StaleSelection,
    members,
    revoke,
    share_many,
    valid_email,
)
from .account_ui import AccountSteps, local_time
from .api import SwitcherApiError, SwitcherAuthError
from .assistants_ui import AssistantSteps
from .breeze_ui import BreezeSteps
from .const import CONF_FIRMWARE_ALERTS, CONF_HTTP_REPORTS, CONF_TARIFF
from .event_ui import EventSteps
from .inbox import RelatedDecision, SavedOnly
from .lan_ui import LanSteps
from .onboarding import OnboardingSteps
from .owner_ui import OwnerSteps
from .reports_ui import ReportSteps, _number
from .schedule_ui import ScheduleSteps
from .shortcuts import ShortcutSteps


class ManagementFlow(
    AccountSteps, AssistantSteps, BreezeSteps, EventSteps, LanSteps, OnboardingSteps, OwnerSteps,
    ReportSteps, ScheduleSteps, ShortcutSteps, OptionsFlow,
):
    """Keep transient user lists and invitations in memory during the flow only."""

    _offers: dict[str, Invitation]
    _saved: set[str]
    _labels: dict[str, str]
    _recent: dict[str, list[str]]
    _related: dict[str, list[str]]
    _require_new_choice = False
    _members: dict[str, Member]
    _selection: str
    _operation: str
    _recipient: str
    _device_id: int
    _invite_ids: tuple[int, ...]
    _access_uid: int
    _device_name: str
    _targets: dict[str, str]

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "inventory", "lan", "firmware_alerts", "inbox", "inbox_status", "browse", "sharing", "leave_shared",
                "nickname", "schedule_devices", "event_options", "reports", "breeze_match",
                "label", "onwall_listen",
                *(["stop_monitor"] if self.config_entry.options.get("onwall_monitor") else []),
                "assistants", "shortcuts", "owner_device",
            ],
        )

    async def async_step_firmware_alerts(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        alerts = entry.runtime_data.firmware_alerts
        if user_input is not None:
            if not user_input["confirm"] or user_input["enabled"] == alerts.enabled:
                return self.async_abort(reason="cancelled")
            options = dict(entry.options)
            if user_input["enabled"]:
                options[CONF_FIRMWARE_ALERTS] = True
            else:
                options.pop(CONF_FIRMWARE_ALERTS, None)
            return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="firmware_alerts", last_step=True,
            description_placeholders={
                "checked": local_time(alerts.checked),
                "covered": str(alerts.covered),
                "ahead": str(alerts.ahead),
                "newer": str(alerts.newer),
                "unresolved": str(alerts.unresolved),
            },
            data_schema=vol.Schema({
                vol.Required("enabled", default=alerts.enabled): bool,
                vol.Required("confirm", default=False): bool,
            }),
        )

    async def async_step_reports(self, user_input=None) -> ConfigFlowResult:
        """Keep opt-in for the vendor's unencrypted report endpoint per account."""
        if user_input is not None:
            options = dict(self.config_entry.options)
            options[CONF_HTTP_REPORTS] = user_input[CONF_HTTP_REPORTS]
            options.pop(CONF_TARIFF, None)
            if user_input.get(CONF_TARIFF) is not None:
                options[CONF_TARIFF] = user_input[CONF_TARIFF]
            return self.async_create_entry(title="", data=options)
        enabled = self.config_entry.options.get(CONF_HTTP_REPORTS, False)
        tariff = self.config_entry.options.get(CONF_TARIFF)
        return self.async_show_form(
            step_id="reports",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_TARIFF, description={"suggested_value": tariff} if tariff is not None else {}
                ): _number(0, 1000, "any"),
                vol.Required(CONF_HTTP_REPORTS, default=enabled): bool,
            }),
        )

    async def _job(self, method, *args, **kwargs) -> Any:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            raise StaleSelection
        co = self.config_entry.runtime_data
        if not self._access_uid or co.client.uid != self._access_uid:
            raise StaleSelection
        try:
            return await self.hass.async_add_executor_job(
                partial(method, co.client, *args, **kwargs)
            )
        except SwitcherAuthError:
            co.config_entry.async_start_reauth(self.hass)
            raise

    async def async_step_inbox(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._selection = user_input["invitation"]
            self._operation = user_input["decision"]
            if self._selection not in self._offers or self._operation not in ("accept", "decline"):
                return self.async_abort(reason="stale")
            return await self.async_step_confirm()
        return await self._show_inbox(cached_only=False)

    async def _show_inbox(self, *, cached_only: bool) -> ConfigFlowResult:
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        try:
            view = await self.config_entry.runtime_data.inbox.async_list(cached_only=cached_only)
        except StaleSelection:
            return self.async_abort(reason="stale")
        except SwitcherAuthError:
            self.config_entry.async_start_reauth(self.hass)
            return self.async_abort(reason="account_failed")
        except (SwitcherApiError, OSError):
            return self.async_abort(reason="account_failed")
        if not view.offers:
            if cached_only:
                return self.async_abort(reason="empty_saved")
            return self.async_abort(reason="partial" if view.remaining else "empty")
        self._offers = {str(item.message_id): item for item in view.offers}
        self._saved = view.saved
        self._recent = view.recent
        self._related = view.related
        self._require_new_choice = False
        self._labels = {
            key: f"{item.label} · {local_time(view.expires.get(key))}"
            for key, item in self._offers.items()
        }
        return self.async_show_form(
            step_id="inbox",
            description_placeholders={
                "remaining": "—" if cached_only else str(view.remaining),
                "saved": ", ".join(f"#{key}" for key in sorted(view.saved)) or "—",
            },
            data_schema=vol.Schema(
                {
                    vol.Required("invitation"): vol.In(self._labels),
                    vol.Required("decision"): SelectSelector(
                        SelectSelectorConfig(
                            options=["accept", "decline"], translation_key="decision"
                        )
                    ),
                }
            ),
        )

    async def async_step_sharing(self, user_input=None) -> ConfigFlowResult:
        """Only offer devices Switcher reports as owned by this account."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        if user_input is not None:
            key = user_input["device"]
            if key not in self._targets:
                return self.async_abort(reason="stale")
            self._device_id = int(key)
            self._device_name = self._targets[key]
            self._operation = user_input["operation"]
            if self._operation == "invite":
                return await self.async_step_invite()
            if self._operation == "revoke":
                return await self.async_step_guests()
            if self._operation == "roster":
                return await self.async_step_roster()
            return self.async_abort(reason="stale")

        co = self.config_entry.runtime_data
        self._access_uid = co.client.uid
        self._targets = {
            str(st["did_int"]): f"{st.get('name') or 'Switcher'} (#{st['did_int']})"
            for st in (co.data or {}).values()
            if st.get("owner")
        }
        if not self._targets:
            return self.async_abort(reason="no_owned")
        return self.async_show_form(
            step_id="sharing",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(self._targets),
                    vol.Required("operation"): SelectSelector(
                        SelectSelectorConfig(
                            options=["roster", "invite", "revoke"], translation_key="operation"
                        )
                    ),
                }
            ),
        )

    async def async_step_invite(self, user_input=None) -> ConfigFlowResult:
        errors = {}
        others = {k: v for k, v in self._targets.items() if k != str(self._device_id)}
        if user_input is not None:
            self._recipient = user_input["email"].strip()
            additional = user_input.get("additional", [])
            if (
                len(additional) > 254 or len(set(additional)) != len(additional)
                or any(k not in others for k in additional)
            ):
                return self.async_abort(reason="stale")
            if valid_email(self._recipient):
                self._invite_ids = (self._device_id, *(int(k) for k in additional))
                self._device_name = ", ".join(self._targets[str(d)] for d in self._invite_ids)
                return await self.async_step_confirm()
            errors["email"] = "invalid_email"
        fields: dict[Any, Any] = {
            vol.Required("email"): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL))
        }
        if others:
            fields[vol.Optional("additional")] = SelectSelector(
                SelectSelectorConfig(
                    options=[{"value": k, "label": v} for k, v in others.items()], multiple=True,
                )
            )
        return self.async_show_form(
            step_id="invite",
            errors=errors,
            description_placeholders={"did": str(self._device_id)},
            data_schema=vol.Schema(fields),
        )

    async def async_step_guests(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            self._selection = user_input["guest"]
            if self._selection not in self._members:
                return self.async_abort(reason="stale")
            return await self.async_step_confirm()
        try:
            users = await self._job(members, self._device_id)
        except (SwitcherApiError, OSError):
            return self.async_abort(reason="account_failed")
        uid = self.config_entry.runtime_data.client.uid
        self._members = {str(u.uid): u for u in users if u.role != 1 and u.uid not in (0, uid)}
        if not self._members:
            return self.async_abort(reason="no_guests")
        choices = {key: f"{u.nickname} {u.account} (#{key})" for key, u in self._members.items()}
        return self.async_show_form(
            step_id="guests", data_schema=vol.Schema({vol.Required("guest"): vol.In(choices)})
        )

    async def async_step_confirm_saved(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_confirm(user_input)

    async def async_step_confirm_related(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_confirm(user_input)

    async def async_step_confirm(self, user_input=None) -> ConfigFlowResult:
        """Only display server text in a selector label, never as Markdown."""
        op = self._operation
        saved = op in ("accept", "decline") and self._selection in self._saved
        choice = f"saved_{op}" if self._require_new_choice else op
        recent = self._recent.get(self._selection, []) if op in ("accept", "decline") else []
        peers = self._related.get(self._selection, []) if op in ("accept", "decline") else []
        if recent or peers:
            choice = f"related_{choice}"
        if user_input is None:
            if op in ("accept", "decline"):
                label = self._labels[self._selection]
            elif op == "invite":
                label = f"{self._device_name} → {self._recipient}"
            else:
                guest = self._members[self._selection]
                label = f"{self._device_name} → {guest.account} (#{guest.uid})"
            if recent or peers:
                def ids(keys: list[str]) -> str:
                    return ", ".join(f"#{key}" for key in keys) or "—"

                return self.async_show_form(
                    step_id="confirm_related",
                    description_placeholders={
                        "id": self._selection, "pending": ids(peers),
                        "recent": ids(recent), "saved": ids([self._selection] if saved else []),
                    },
                    data_schema=vol.Schema({
                        vol.Required("confirm_action"): vol.In({choice: f"{op.upper()} · {label}"}),
                        vol.Required("reviewed", default=False): bool,
                    }),
                )
            return self.async_show_form(
                step_id="confirm_saved" if saved else "confirm",
                data_schema=vol.Schema(
                    {
                        vol.Required("confirm_action"): vol.In({choice: f"{op.upper()} · {label}"}),
                    }
                ),
            )
        if user_input.get("confirm_action") != choice:
            return self.async_abort(reason="stale")
        if (recent or peers) and user_input.get("reviewed") is not True:
            return self.async_abort(reason="related_unconfirmed")
        try:
            if op in ("accept", "decline"):
                if self.config_entry.state is not ConfigEntryState.LOADED:
                    raise StaleSelection
                await self.config_entry.runtime_data.inbox.async_respond(
                    self._selection, selected=self._offers[self._selection],
                    accept=op == "accept", allow_saved=saved,
                    reviewed_related=frozenset(recent),
                )
            elif op == "invite":
                await self._job(share_many, self._invite_ids, self._recipient)
            elif op == "revoke":
                await self._job(revoke, self._device_id, self._members[self._selection])
            else:
                return self.async_abort(reason="stale")
        except RelatedDecision:
            return self.async_abort(reason="related_changed")
        except SavedOnly:
            # The first consent was for a live offer. Require a different form
            # value so a duplicate submit cannot act on a saved copy.
            self._saved.add(self._selection)
            self._require_new_choice = True
            return await self.async_step_confirm()
        except StaleSelection:
            return self.async_abort(reason="stale")
        except SwitcherAuthError:
            if op in ("accept", "decline"):
                self.config_entry.async_start_reauth(self.hass)
            return self.async_abort(reason="account_failed")
        except Rejected as err:
            if op == "invite" and err.code == 5:
                return self.async_abort(reason="invite_unregistered")
            return self.async_abort(
                reason="rejected", description_placeholders={"code": str(err.code)}
            )
        except (SwitcherApiError, OSError):
            return self.async_abort(reason="account_failed")
        await self.config_entry.runtime_data.async_refresh()
        return self.async_create_entry(title="", data=dict(self.config_entry.options))
