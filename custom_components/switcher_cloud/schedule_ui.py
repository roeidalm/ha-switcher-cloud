"""Weekly editor. Until the user picks a device, only consult the cached inventory."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    DateTimeSelector,
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
)
from homeassistant.util import dt as dt_util

from .api import SwitcherApiError
from .const import DOMAIN
from .devices import CURTAIN_LINE, Family
from .schedules import AC_FANS, AC_MODES, DAYS, OPCODES, SCHEMA, _manage


def _choice(options, key, *, multiple=False):
    return SelectSelector(SelectSelectorConfig(
        options=list(options), translation_key=key, multiple=multiple
    ))


def _iso(value: str) -> str:
    """Refuse ambiguous or missing wall times instead of shifting an hour."""
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
        if stamp.utcoffset() != stamp.replace(fold=1).utcoffset():
            raise ValueError
    return stamp.isoformat()


def _display(value, *, form=False):
    local = dt_util.as_local(datetime.fromisoformat(value))
    return local.strftime("%Y-%m-%d %H:%M:%S" if form or local.second else "%Y-%m-%d %H:%M")


def _summary(row, *, hebrew=False, cover=False):
    labels = dict(zip(DAYS, ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"), strict=True))
    days = ", ".join(labels.get(day, day) if hebrew else day.title() for day in row["days"]) or "1×"
    end = " → " + _display(row["end"]) if row.get("end") else ""
    value = row.get("value")
    suffix = ""
    if value is not None and not end:
        if cover:
            suffix = f" · {value}%"
        elif value in (0, 1):
            power = ("כיבוי", "הפעלה") if hebrew else ("Off", "On")
            suffix = f" · {power[value]}"
    return f"{'✓' if row['enabled'] else '–'}  {_display(row['start'])}{end} · {days}{suffix}"


class ScheduleSteps:
    """Bind transport, entry, physical device, circuit and reviewed schedule together."""

    def _identity(self, key):
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return None
        st = (self.config_entry.runtime_data.data or {}).get(key, {})
        return tuple(st.get(k) for k in
                     ("did_int", "line_no", "device_type", "line_type", "dmac", "owner", "remote_id"))

    async def _schedule_call(self, action, **details):
        if self._identity(self._schedule_key) != self._schedule_identity:
            raise ValueError
        raw = {**self._schedule_target, "action": action, **details}
        data = SCHEMA(raw)
        entry = self.config_entry
        locks = self.hass.data[f"{DOMAIN}_schedule_locks"]
        async with locks.setdefault((entry.entry_id, data["did"]), asyncio.Lock()):
            if self._identity(self._schedule_key) != self._schedule_identity:
                raise ValueError
            return await _manage(
                entry.runtime_data, data,
                reviewed=self._timer_row if action in ("delete", "update") else None,
            )

    async def async_step_schedule_devices(self, user_input=None):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        co = entry.runtime_data
        if user_input is None:
            choices = {
                key: f"{st.get('name') or st.get('model') or key} · {key}"
                for key, st in (co.data or {}).items()
                if st.get("family") in OPCODES and st.get("online")
            }
            if not choices:
                return self.async_abort(reason="no_schedule_devices")
            self._schedule_choices = {k: self._identity(k) for k in choices}
            return self.async_show_form(
                step_id="schedule_devices",
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In(choices),
                    vol.Required("transport", default="cloud"):
                        _choice(("cloud", "local"), "schedule_transport"),
                }), last_step=False,
            )
        key = self._schedule_key = user_input["device"]
        self._schedule_identity = self._schedule_choices.get(key)
        if not self._schedule_identity or self._identity(key) != self._schedule_identity:
            return self.async_abort(reason="stale")
        did, line, *_ = self._schedule_identity
        st = co.data[key]
        self._schedule_target = {
            "config_entry_id": entry.entry_id, "did": did, "line_no": line or 0,
            "transport": user_input["transport"],
        }
        self._schedule_type = Family(st["family"])
        label = "".join(c if c.isalnum() or c in " .-" else " " for c in
                        str(st.get("name") or st.get("model") or key)[:64])
        self._schedule_label = f"{label} · {key}"
        self._boiler = bool(st.get("boiler") or self._schedule_type == Family.BATH_HEATER)
        self._cover = self._schedule_type == Family.CURTAIN or st.get("line_type") == CURTAIN_LINE
        try:
            reply = await self._schedule_call("list")
        except (HomeAssistantError, SwitcherApiError, OSError, vol.Invalid, ValueError):
            return self.async_abort(reason="schedule_read_error")
        self._timer_rows = {str(r["timer_id"]): r for r in reply["schedules"]}
        return await self.async_step_schedule_list()

    async def async_step_schedule_list(self, user_input=None):
        if user_input is not None:
            action = self._timer_action = user_input["action"]
            self._timer_row = self._timer_rows.get(user_input.get("timer_id"))
            if action == "create":
                self._timer_row = None
                if len(self._timer_rows) >= 8:
                    return self.async_abort(reason="schedule_full")
            elif not self._timer_row:
                return self.async_abort(reason="stale")
            if action == "delete":
                self._timer_change = {"timer_id": self._timer_row["timer_id"]}
                return await self.async_step_schedule_review()
            return await self.async_step_schedule_edit()
        hebrew = self.hass.config.language in ("he", "iw")
        rows = {
            key: f"#{key} · {_summary(r, hebrew=hebrew, cover=self._cover)}"
            for key, r in self._timer_rows.items()
        }
        actions = []
        local = self._schedule_target["transport"] == "local"
        if len(rows) < 8 and (not local or self._boiler):
            actions.append("create")
        if rows:
            actions.extend(["delete"] if local else ["update", "delete"])
        if not actions:
            return self.async_abort(reason="no_schedules")
        fields = {vol.Required("action"): _choice(actions, "schedule_action")}
        if rows:
            fields[vol.Optional("timer_id")] = vol.In(rows)
        return self.async_show_form(
            step_id="schedule_list", data_schema=vol.Schema(fields), last_step=False,
            description_placeholders={
                "device": self._schedule_label, "rows": "\n\n".join(rows.values()) or "—"
            },
        )

    async def async_step_schedule_edit(self, user_input=None):
        old = self._timer_row or {}
        air = self._schedule_type == Family.AIRCON
        now = dt_util.now().replace(second=0, microsecond=0) + timedelta(hours=1)
        start = old.get("start") or now.isoformat()
        fields = {
            vol.Required("start", default=_display(start, form=True)): DateTimeSelector(),
            vol.Required("days", default=old.get("days", [])):
                _choice(DAYS, "schedule_day", multiple=True),
            vol.Required("enabled", default=old.get("enabled", True)): bool,
        }
        if self._boiler:
            end = old.get("end") or (now + timedelta(minutes=30)).isoformat()
            fields[vol.Required("end", default=_display(end, form=True))] = DateTimeSelector()
        elif self._cover:
            fields[vol.Required("value", default=old.get("value") or 0)] = NumberSelector(
                NumberSelectorConfig(min=0, max=100, step=1, unit_of_measurement="%")
            )
        else:
            fields[vol.Required("power", default=old.get("value") == 1)] = bool
            if air:
                for name, values in (("ac_mode", AC_MODES), ("ac_fan", AC_FANS)):
                    args = {"default": old[name]} if old.get(name) in values else {}
                    fields[vol.Optional(name, **args)] = vol.In(list(values))
                args = {"default": old["ac_temperature"]} if old.get("ac_temperature") else {}
                fields[vol.Optional("ac_temperature", **args)] = NumberSelector(
                    NumberSelectorConfig(min=1, max=50, step=1, unit_of_measurement="°C")
                )
        errors = {}
        if user_input is not None:
            change = dict(user_input)
            try:
                for key in ("start", "end"):
                    if key in change:
                        change[key] = _iso(change[key])
                        if old.get(key) and datetime.fromisoformat(change[key]) == datetime.fromisoformat(old[key]):
                            del change[key]
                for key in ("ac_temperature", "value"):
                    if key in change:
                        if not float(change[key]).is_integer():
                            raise ValueError
                        change[key] = int(change[key])
                if "power" in change:
                    change["value"] = int(change.pop("power"))
                    controls = ("value", "ac_temperature", "ac_fan", "ac_mode")
                    if not change["value"]:
                        for key in controls[1:]:
                            change.pop(key, None)
                    if air and change["value"]:
                        state = self.config_entry.runtime_data.data[self._schedule_key]
                        for field, values, key in (
                            ("ac_mode", AC_MODES, "mode"), ("ac_fan", AC_FANS, "fan")
                        ):
                            if field not in change:
                                change[field] = next((n for n, v in values.items() if v == state.get(key)), None)
                        change.setdefault("ac_temperature", state.get("target_temp"))
                    if air and old and all(change.get(k) == old.get(k) for k in controls):
                        for key in controls:
                            change.pop(key, None)
                if old:
                    change["timer_id"] = old["timer_id"]
                SCHEMA({**self._schedule_target, "action": self._timer_action, **change})
                self._timer_change = change
                return await self.async_step_schedule_review()
            except (ValueError, vol.Invalid, TypeError, KeyError):
                errors["base"] = "schedule_input"
        return self.async_show_form(
            step_id="schedule_edit", data_schema=vol.Schema(fields), errors=errors,
            description_placeholders={"zone": str(dt_util.DEFAULT_TIME_ZONE)}, last_step=False
        )

    async def async_step_schedule_review(self, user_input=None):
        if user_input is not None:
            if user_input.get("confirm") is not True:
                return self.async_abort(reason="cancelled")
            try:
                result = await self._schedule_call(
                    self._timer_action, **self._timer_change, confirm=True
                )
            except (HomeAssistantError, SwitcherApiError, OSError, vol.Invalid, ValueError) as exc:
                key = getattr(exc, "translation_key", None)
                if key not in {"stale", "schedule_full", "schedule_fields", "schedule_local"}:
                    key = "schedule_write_error"
                return self.async_abort(reason=key)
            return self.async_abort(
                reason="schedule_saved" if result.get("verified") else "schedule_write_error"
            )
        review = {**(self._timer_row or {}), **self._timer_change}
        hebrew = self.hass.config.language in ("he", "iw")
        summary = _summary(review, hebrew=hebrew, cover=self._cover)
        action = self._timer_action
        route = self._schedule_target["transport"]
        if hebrew:
            action = {"create": "יצירה", "update": "עדכון", "delete": "מחיקה"}[action]
            route = {"cloud": "ענן", "local": "רשת מקומית"}[route]
        if self._schedule_type == Family.AIRCON and review.get("value"):
            summary += " · " + " / ".join(str(review.get(k, "—")) for k in
                                            ("ac_mode", "ac_temperature", "ac_fan"))
        return self.async_show_form(
            step_id="schedule_review",
            description_placeholders={
                "device": self._schedule_label, "summary": summary,
                "action": action, "route": route,
            },
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}), last_step=True,
        )
