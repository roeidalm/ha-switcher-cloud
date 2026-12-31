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

_SERVICES = ["get_history", "get_cost_report", "get_monthly_costs", "firmware_info"]


def _number(minimum: int, maximum: int, step: float | str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(min=minimum, max=maximum, step=step, mode=NumberSelectorMode.BOX)
    )


def _time(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")


def _record(row: dict) -> str:
    """Produce plain text using only typed fields. Exclude device and user labels."""
    if "changed_at" in row:
        state = re.sub(r"[^a-zA-Z0-9 -]", " ", row["state"])[:32]
        line = f"{_time(row['changed_at'])} · {state}"
    else:
        values = []
        for field, label in (("opened_at", "ON"), ("closed_at", "OFF"), ("operated_at", "")):
            if field in row:
                values.append(f"{_time(row[field])} {label}".strip())
        line = " → ".join(values)
    for field, unit in (("current_position", "%"), ("open_percent", "%"), ("temperature", "°C")):
        if type(v := row.get(field)) in (int, float):
            line += f" · {v}{unit}"
    return line


def _amount(value: float | None, unit: str) -> str:
    return "—" if value is None else f"{value:.2f} {unit}"


def _cost(row: dict) -> str:
    if "cost_ils" in row:
        return _amount(row["cost_ils"], "₪")
    return " · ".join(
        [
            _amount(row["estimated_cost_ils"], "₪"),
            _amount(row["estimated_kwh"], "kWh"),
            _amount(row["missing_seconds"] / 3600, "h"),
        ]
    )


def _summary(service: str, result: dict) -> tuple[str, dict[str, str]]:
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
        rows = [_record(row) for row in result["records"]]
        step = "events"
    else:
        rows = (
            [f"{item['month']} · {_cost(item)}" for item in result["months"]]
            if (service == "get_monthly_costs")
            else [_cost(result)]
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
            step, placeholders = _summary(self._service, result)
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
            elif self._source == "home_assistant":
                tariff = self.config_entry.options.get(CONF_TARIFF, vol.UNDEFINED)
                fields[vol.Required("tariff_ils_per_kwh", default=tariff)] = _number(0, 1000, "any")
        return self.async_show_form(
            step_id="period", data_schema=vol.Schema(fields), last_step=False
        )

    async def async_step_events(self, user_input=None) -> ConfigFlowResult:
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    async_step_charges = async_step_estimate = async_step_version = async_step_events
