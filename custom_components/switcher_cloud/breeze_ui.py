"""Breeze candidate matching. A test and a binding are distinct user decisions."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig

from .account import StaleSelection, _uid
from .api import SwitcherApiError
from .breeze_match import apply, check_target, cloud_candidates, identity, search

_ERRORS = (ValueError, TypeError, LookupError, OSError, HomeAssistantError,
           SwitcherApiError, AttributeError, RecursionError, OverflowError)
_CATALOG = "catalog"


class BreezeSteps:
    """Match decoded samples offline or explicitly submit a vendor IRValueV2 recording."""

    def _breeze_target(self):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED or self._breeze_key == _CATALOG:
            raise StaleSelection
        co = entry.runtime_data
        if co is not self._breeze_co or _uid(co.client) != self._breeze_uid:
            raise StaleSelection
        check_target(co, self._breeze_key, self._breeze_identity)
        return co

    async def async_step_breeze_match(self, user_input=None):
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        co = self.config_entry.runtime_data
        hebrew = self.hass.config.language in ("he", "iw")
        if user_input is None:
            self._breeze_choices = {}
            self._breeze_co = co
            labels = {_CATALOG: "חיפוש מקומי בלבד" if hebrew else "Offline catalog only"}
            for key, st in (co.data or {}).items():
                try:
                    target = identity(st)
                    check_target(co, key, target)
                except _ERRORS:
                    continue
                self._breeze_choices[key] = target
                labels[key] = f"{st.get('name') or 'Breeze'} · {key} · {target[2] or '—'}"
            return self.async_show_form(
                step_id="breeze_match", last_step=False,
                data_schema=vol.Schema({
                    vol.Required("device", default=_CATALOG): vol.In(labels),
                    vol.Optional("query"): str,
                    vol.Optional("hex_code"): str,
                    vol.Optional("vendor_sample"): str,
                    vol.Required("share_sample", default=False): bool,
                }),
            )
        self._breeze_key = key = user_input["device"]
        sample = user_input.get("vendor_sample", "").strip()
        code = user_input.get("hex_code", "").strip()
        query = user_input.get("query", "").strip()
        if sample and (code or key == _CATALOG or user_input.get("share_sample") is not True):
            return self.async_abort(reason="breeze_consent")
        try:
            if key != _CATALOG:
                self._breeze_identity = self._breeze_choices[key]
                self._breeze_uid = _uid(co.client)
                self._breeze_target()
            vendor = None
            if sample:
                vendor = await self.hass.async_add_executor_job(
                    cloud_candidates, co.client, self._breeze_identity[0], sample
                )
            self._breeze_results = await self.hass.async_add_executor_job(search, query, code, vendor)
            if key != _CATALOG:
                self._breeze_target()
        except _ERRORS:
            return self.async_abort(reason="breeze_search_failed")
        if not self._breeze_results:
            return self.async_abort(reason="breeze_no_match")
        return await self.async_step_breeze_select()

    async def async_step_breeze_select(self, user_input=None):
        catalog = self._breeze_key == _CATALOG
        current = "—" if catalog else self._breeze_identity[2] or "—"
        if user_input is None:
            options = [
                {"value": code, "label": f"{code} · {', '.join(profile['modes'])}"}
                for code, profile in self._breeze_results.items()
            ]
            return self.async_show_form(
                step_id="breeze_select", last_step=False,
                description_placeholders={"count": str(len(options)), "current": current},
                data_schema=vol.Schema({
                    vol.Required("profile"): SelectSelector(SelectSelectorConfig(
                        options=options, mode="dropdown"
                    )),
                }),
            )
        selected = user_input["profile"]
        if selected not in self._breeze_results:
            return self.async_abort(reason="stale")
        self._breeze_code = selected
        return await self.async_step_breeze_detail()

    async def async_step_breeze_detail(self, user_input=None):
        code = self._breeze_code
        data = self._breeze_results[code]
        options = ["back", "done"]
        if self._breeze_key != _CATALOG and not data["power_toggle"]:
            options.append("test")
            if self._breeze_identity[2] != code:
                options.append("bind")
        if user_input is not None:
            action = user_input["action"]
            if action not in options:
                return self.async_abort(reason="stale")
            if action == "back":
                return await self.async_step_breeze_select()
            if action == "done":
                return self.async_abort(reason="cancelled")
            self._breeze_operation = action
            return await self.async_step_breeze_confirm()
        hebrew = self.hass.config.language in ("he", "iw")
        modes = []
        for mode, features in data["modes"].items():
            fan = ", ".join(features["fan_levels"])
            swing = ("נדנוד" if hebrew else "swing") if features["swing"] else ""
            modes.append(" · ".join(filter(None, (mode, fan, swing))))
        temp = "—"
        if data["min_celsius"] is not None:
            temp = f"{data['min_celsius']}–{data['max_celsius']} °C"
        power = ("נפרד", "משותף") if hebrew else ("separate", "toggle")
        return self.async_show_form(
            step_id="breeze_detail", last_step=False,
            description_placeholders={
                "profile": code, "power": power[bool(data["power_toggle"])],
                "temperature": temp, "modes": "\n\n".join(modes),
            },
            data_schema=vol.Schema({
                vol.Required("action"): SelectSelector(SelectSelectorConfig(
                    options=options, translation_key="breeze_operation"
                ))
            }),
        )

    async def async_step_breeze_confirm(self, user_input=None):
        try:
            co = self._breeze_target()
        except _ERRORS:
            return self.async_abort(reason="stale")
        key = self._breeze_key
        target = self._breeze_identity
        code = self._breeze_code
        test = self._breeze_operation == "test"
        if user_input is None:
            self._breeze_deadline = self.hass.loop.time() + 120
            if self.hass.config.language in ("he", "iw"):
                action = "שידור אות כיבוי למזגן" if test else "החלפת פרופיל השלט בבקר"
            else:
                action = "Transmit an AC OFF signal" if test else "Replace the controller profile"
            return self.async_show_form(
                step_id="breeze_confirm", last_step=True,
                description_placeholders={
                    "action": action, "device": key, "profile": code, "current": target[2] or "—"
                },
                data_schema=vol.Schema({
                    vol.Required("confirm_device"): str,
                    vol.Required("confirm_profile"): str,
                    vol.Required("present", default=False): bool,
                    vol.Required("confirm", default=False): bool,
                }),
            )
        if (
            user_input.get("present") is not True or user_input.get("confirm") is not True
            or user_input.get("confirm_device") != key or user_input.get("confirm_profile") != code
            or self.hass.loop.time() >= self._breeze_deadline
        ):
            return self.async_abort(reason="cancelled")
        deadline, self._breeze_deadline = self._breeze_deadline, 0
        try:
            await apply(
                co, key, target, code, self._breeze_operation, self._breeze_uid, deadline=deadline
            )
        except _ERRORS:
            return self.async_abort(reason="breeze_unconfirmed")
        return self.async_abort(reason="breeze_test_sent" if test else "breeze_bound")
