"""Device picker for read-only reports in the integration's Configure menu."""

from __future__ import annotations

import re
from datetime import datetime

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
)

from .const import CONF_HTTP_REPORTS, CONF_TARIFF, DOMAIN
from .local_reports import display_name

_SERVICES = ["get_history", "get_cost_report", "get_monthly_costs", "firmware_info"]


def _number(minimum: int, maximum: int, step: float | str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=minimum, max=maximum, step=step, mode=NumberSelectorMode.BOX)
    )


def _time(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")


_SOURCES = {
    "app": ("App", "אפליקציה"),
    "manual": ("Manual", "ידני"),
    "schedule": ("Schedule", "תוכנית"),
    "auto_shutdown": ("Auto shutdown", "כיבוי אוטומטי"),
    "timer": ("Timer", "טיימר"),
    "overload": ("Overload", "עומס יתר"),
    "scene": ("Scene", "תרחיש"),
    "linked": ("Linked device", "מכשיר מקושר"),
    "ha_user": ("HA user", "משתמש במערכת"),
    "remote": ("Remote", "שלט"),
}
_SWITCH_SOURCES = {
    1: "manual", 2: "app", 3: "schedule", 4: "timer", 5: "overload",
    6: "scene", 7: "linked", 8: "timer", 9: "timer", 10: "linked",
}
_BREEZE_SOURCES = {1: "remote", 3: "timer", 4: "schedule", 5: "manual"}


def _duration(seconds: float) -> str:
    hours, remainder = divmod(round(seconds), 3600)
    minutes, sec = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{sec:02}"


def _record(row: dict, he: bool = False) -> str:
    """Render only fixed labels, measurements and validated display names."""
    if "changed_at" in row:
        state = re.sub(r"[^a-zA-Z0-9 -]", " ", row["state"])[:32]
        line = f"{_time(row['changed_at'])} · {state}"
        if row.get("actor") == "ha_user":
            line += " · " + _SOURCES["ha_user"][he]
            if name := display_name(row.get("actor_name")):
                line += f" · {name}"
    else:
        values = []
        for field, prefix, label in (
            ("opened_at", "open", "ON"), ("closed_at", "close", "OFF"),
            ("operated_at", "operation", ""),
        ):
            if field not in row:
                continue
            codes = _BREEZE_SOURCES if "run_mode" in row else _SWITCH_SOURCES
            kind = row.get(f"{prefix}_source") or codes.get(row.get(f"{prefix}_type"))
            value = f"{_time(row[field])} {label}".strip()
            if kind in _SOURCES:
                value += " · " + _SOURCES[kind][he]
            if name := display_name(row.get(f"{prefix}_actor_name")):
                value += f" · {name}"
            values.append(value)
        line = " → ".join(values)
        if "opening_seconds" in row:
            line += " · " + _duration(row["opening_seconds"])
    for field, unit in (("current_position", "%"), ("open_percent", "%"), ("temperature", "°C")):
        if type(v := row.get(field)) in (int, float):
            line += f" · {v}{unit}"
    return line


def _amount(value: float | None, unit: str) -> str:
    return "—" if value is None else f"{value:.2f} {unit}"


def _cost(row: dict, he: bool = False) -> str:
    if "cost_ils" in row:
        parts = [_amount(row["cost_ils"], "₪")]
    else:
        parts = [
            _amount(row["estimated_cost_ils"], "₪"),
            _amount(row["estimated_kwh"], "kWh"),
            _amount(row["missing_seconds"] / 3600, "h"),
        ]
    for key, en, hebrew in (
        ("opening_seconds", "On", "זמן הפעלה"),
        ("on_seconds", "On", "זמן הפעלה"),
        ("drawing_seconds", "Drawing power", "זמן צריכה"),
        ("state_missing_seconds", "State gaps", "חסר מצב"),
    ):
        if key in row:
            value = _duration(row[key]) if row[key] is not None else "—"
            parts.append(f"{hebrew if he else en} {value}")
    return " · ".join(parts)


def _summary(service: str, result: dict, he: bool = False) -> tuple[str, dict[str, str]]:
    """The UI localizes headings. All dates are in HA local time."""
    if service == "firmware_info":
        return "version", {
            "installed": result["installed_version"] or "—",
            "latest": result["latest_version"] or "—",
            "status": result["catalog_status"],
            "secondary": result.get("secondary_version") or "—",
            "secondary_status": result.get("secondary_status", "unsupported"),
            "consistent": {True: "✓", False: "✗", None: "—"}[result.get("catalog_consistent")],
        }
    period = f"{result['start_date']} – {result['end_date']}"
    if service == "get_history":
        rows = [_record(row, he) for row in result["records"]]
        step = "events"
    else:
        rows = (
            [f"{item['month']} · {_cost(item, he)}" for item in result["months"]]
            if (service == "get_monthly_costs")
            else [_cost(result, he)]
        )
        step = "estimate" if result["source"] == "home_assistant" else "charges"
    return step, {
        "period": period,
        "rows": "\n\n".join(rows) or "—",
        "source": "Home Assistant" if result["source"] == "home_assistant" else "Switcher",
    }


class ReportSteps:
    """Offer only current account devices, and keep per-report inputs transient."""

    _devices: dict[str, tuple[int, int]]
    _picked: str
    _service: str
    _source: str

    async def async_step_browse(self, user_input=None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="unavailable")
        if user_input is not None:
            self._picked = user_input["device"]
            self._service = user_input["report"]
            self._source = user_input.get("source", "home_assistant")
            if self._picked not in self._devices or self._service not in _SERVICES:
                return self.async_abort(reason="stale")
            return await self.async_step_period()
        data = entry.runtime_data.data or {}
        self._devices = {
            key: (row["did_int"], int(row.get("line_no") or 0))
            for key, row in data.items()
            if row.get("did_int")
        }
        if not self._devices:
            return self.async_abort(reason="no_report_devices")
        options = {
            key: f"{data[key].get('name') or 'Switcher'} (#{did}{f' / {line}' if line else ''})"
            for key, (did, line) in self._devices.items()
        }
        fields = {
            vol.Required("device"): vol.In(options),
            vol.Required("report", default="get_history"): SelectSelector(
                SelectSelectorConfig(options=_SERVICES, translation_key="report_type")
            ),
        }
        if entry.options.get(CONF_HTTP_REPORTS) is True:
            fields[vol.Required("source", default="home_assistant")] = SelectSelector(
                SelectSelectorConfig(
                    options=["home_assistant", "switcher"], translation_key="history_source"
                )
            )
        return self.async_show_form(
            step_id="browse", data_schema=vol.Schema(fields), last_step=False
        )

    async def async_step_period(self, user_input=None) -> ConfigFlowResult:
        firmware = self._service == "firmware_info"
        if user_input is not None:
            entry = self.config_entry
            did, line = self._devices[self._picked]
            if entry.state is not ConfigEntryState.LOADED:
                return self.async_abort(reason="unavailable")
            current = (entry.runtime_data.data or {}).get(self._picked, {})
            if (current.get("did_int"), int(current.get("line_no") or 0)) != (did, line):
                return self.async_abort(reason="stale")
            data = {"config_entry_id": entry.entry_id, "did": str(did), **user_input}
            if not firmware:
                data.update(source=self._source, line_no=line)
            elif data.get("check_secondary"):
                data["check_latest"] = True
            try:
                result = await self.hass.services.async_call(
                    DOMAIN, self._service, data, blocking=True, return_response=True
                )
            except (HomeAssistantError, vol.Invalid) as err:
                reason = getattr(err, "translation_key", None)
                if reason not in {
                    "history_recorder",
                    "history_device",
                    "history_dates",
                    "history_months",
                    "history_no_cost",
                    "http_reports_disabled",
                    "stale",
                }:
                    reason = "report_failed"
                return self.async_abort(reason=reason)
            step, placeholders = _summary(
                self._service, result, self.hass.config.language in ("he", "iw")
            )
            return self.async_show_form(
                step_id=step,
                description_placeholders=placeholders,
                data_schema=vol.Schema({}),
                last_step=True,
            )
        if firmware:
            fields = {
                vol.Required("check_latest", default=False): bool,
                vol.Optional("check_secondary", default=False): bool,
            }
        else:
            fields = {
                vol.Optional("start_date"): DateSelector(),
                vol.Optional("end_date"): DateSelector(),
            }
            if self._service == "get_history":
                fields[vol.Required("page", default=1)] = _number(1, 10000, 1)
                fields[vol.Optional("include_actor_names", default=False)] = bool
            elif self._source == "home_assistant":
                tariff = self.config_entry.options.get(CONF_TARIFF, vol.UNDEFINED)
                fields[vol.Required("tariff_ils_per_kwh", default=tariff)] = _number(0, 1000, "any")
        return self.async_show_form(
            step_id="period", data_schema=vol.Schema(fields), last_step=False
        )

    async def async_step_events(self, user_input=None) -> ConfigFlowResult:
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    async_step_charges = async_step_estimate = async_step_version = async_step_events
