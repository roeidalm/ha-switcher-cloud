"""On-demand Switcher control history and official electricity cost reports."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .api import SwitcherApiError, SwitcherAuthError
from .const import DOMAIN
from .devices import CURTAIN_LINE, LIGHT_LINE, PANEL_LINES, Family, classify_line, model_code
from .local_reports import display_name, local_report
from .management import coordinator_for
from .webapi import post

PAGE_SIZE = 20
HISTORY = "get_history"
COST = "get_cost_report"
MONTHLY = "get_monthly_costs"
PLUG_PATH = "PlugApi/Plug/"
RECORD_PATHS = {
    Family.PLUG: PLUG_PATH + "ILSwitchRecord",
    Family.ON_WALL: PLUG_PATH + "SwitchRecord",
    Family.BATH_HEATER: PLUG_PATH + "SwitchRecord",
    Family.CURTAIN: "WindowCurtains/SwitchRecord",
    Family.AIRCON: "IRApi/ControlRecord",
}


def _integer(value: Any) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("Expected a decimal integer")


def _amount(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError("Expected an amount")
    try:
        amount = float(value)
    except OverflowError:
        raise ValueError("Invalid amount") from None
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("Invalid amount")
    return amount


def _page(value: Any) -> int:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return _integer(value)


FIELDS = {
    vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
    vol.Required("did"): vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF)),
    vol.Optional("line_no", default=0): vol.All(_integer, vol.Range(min=0, max=255)),
    vol.Optional("start_date"): cv.date,
    vol.Optional("end_date"): cv.date,
}
SOURCE = {vol.Optional("source", default="switcher"): vol.In(["switcher", "home_assistant"])}
COST_SCHEMA = vol.Schema(
    {
        **FIELDS,
        **SOURCE,
        vol.Optional("tariff_ils_per_kwh"): vol.All(
            vol.Coerce(_amount, msg="Expected a nonnegative tariff"), vol.Range(max=1000)
        ),
    }
)
SCHEMAS = {
    HISTORY: vol.Schema(
        {
            **FIELDS,
            **SOURCE,
            vol.Optional("include_actor_names", default=False): bool,
            vol.Optional("page", default=1): vol.All(_page, vol.Range(min=1, max=10000)),
        }
    ),
    COST: COST_SCHEMA,
    MONTHLY: COST_SCHEMA,
}


def _invalid(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _months(day: date, delta: int) -> date:
    year, month = divmod(day.month - 1 + delta, 12)
    return date(day.year + year, month + 1, 1)


def _period(service: str, data: Mapping, today: date) -> tuple[date, date]:
    end = data.get("end_date", today)
    if type(end) is not date or not date(1970, 1, 1) <= end <= today:
        raise _invalid("history_dates")
    default = (
        _months(end, -2)
        if service == MONTHLY
        else end - timedelta(days=89 if service == HISTORY else 6)
    )
    start = data.get("start_date", default)
    if type(start) is not date or not date(1970, 1, 1) <= start <= end:
        raise _invalid("history_dates")
    if service == MONTHLY:
        if _months(start, 12) <= end:
            raise _invalid("history_months")
        return start.replace(day=1), _months(end, 1) - timedelta(days=1)
    return start, end


def _cloud_path(rows: list[dict], did: int, line: int, service: str) -> tuple[str, bool]:
    """Resolve exact membership, including offline devices, before using the web API."""
    matches = {}
    try:
        for row in rows:
            if _integer(row["DID"]) != did:
                continue
            number = _integer(row.get("LineNo") or 0)
            kind = _integer(row.get("LineType") or 0)
            code = model_code(row.get("DeviceType"))
            if number in matches or code is None:
                raise ValueError
            matches[number] = (code, kind)
        if line not in matches and not line and len(matches) == 1:
            # Some single devices have a numbered account row but no panel line.
            only = next(iter(matches))
            if matches[only][0] not in PANEL_LINES:
                line = only
        code, kind = matches[line]
    except (KeyError, ValueError, TypeError):
        raise _invalid("history_device") from None
    family = classify_line(code, line, kind)[0]
    panel = family is Family.MIX
    if family is Family.UNKNOWN or (not panel and len(matches) != 1):
        raise _invalid("history_device")
    if service == HISTORY:
        if panel:
            prefix = "WindowCurtains/" if kind == CURTAIN_LINE else PLUG_PATH
            return prefix + "SubSwitchRecord", True
        return RECORD_PATHS[family], False
    if panel:
        # The app sends only DID for costs. A per-line user must not receive panel totals.
        expected = {i: (code, t) for i, t in enumerate(PANEL_LINES[code], start=1)}
        if kind != LIGHT_LINE or matches != expected:
            raise _invalid("history_no_cost")
    elif family not in {Family.PLUG, Family.ON_WALL, Family.BATH_HEATER}:
        raise _invalid("history_no_cost")
    return PLUG_PATH + ("PowerStatisByMonth" if service == MONTHLY else "PowerStatisByDate"), False


def _checked(row: Any, did: int, line: int = 0) -> dict:
    if not isinstance(row, dict) or _integer(row.get("DID", did)) != did:
        raise ValueError
    if line and _integer(row.get("LineNo", line)) != line:
        raise ValueError
    return row


def _record(row: dict, *, include_actor_names: bool = False) -> dict:
    """Include only explicitly requested nicknames. Never fall back to a login or UID."""
    result = {}
    for key, name in (
        ("OpenTime", "opened_at"),
        ("CloseTime", "closed_at"),
        ("OperationTime", "operated_at"),
    ):
        if row.get(key) is not None and (timestamp := _integer(row[key])):
            result[name] = dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).isoformat()
    if not result:
        raise ValueError
    for key, name in (
        ("RecordType", "record_type"),
        ("OperationType", "operation_type"),
        ("OpenType", "open_type"),
        ("CloseType", "close_type"),
        ("OpenNumber", "open_number"),
        ("CloseNumber", "close_number"),
        ("OpeningSecond", "opening_seconds"),
        ("Power", "power_raw"),
        ("TotalSwitchCount", "total_switch_count"),
        ("SwitchDirection", "switch_direction"),
        ("OpenPercent", "open_percent"),
    ):
        if row.get(key) is not None:
            result[name] = _integer(row[key])
    # Switcher can use the same fields for system labels and human nicknames.
    # Never turn an operation code, account or photo into a person's name.
    categories = {"AutoShutdown": "auto_shutdown", "Schedule": "schedule", "Manual": "manual"}
    for key, name in (
        ("OpenNick", "open_source"), ("CloseNick", "close_source"),
        ("OperationNick", "operation_source"),
    ):
        value = row.get(key)
        if isinstance(value, str) and value in categories:
            result[name] = categories[value]
        elif include_actor_names and (nickname := display_name(value)):
            prefix = key.removesuffix("Nick")
            event = {"Open": "opened_at", "Close": "closed_at", "Operation": "operated_at"}[prefix]
            # Ignore names without a corresponding operation and any echoed login.
            if event in result and not any(
                isinstance(account := row.get(field), str)
                and account.strip().casefold() == nickname.casefold()
                for field in ("OpenAccount", "CloseAccount", "OperationAccount")
            ):
                result[f"{prefix.lower()}_actor_name"] = nickname
    # OGEBreezeRecordModel encodes the last two controls as nibbles of byte 4.
    content = row.get("OperationContent")
    if isinstance(content, str) and re.fullmatch(r"[a-fA-F0-9]{8}", content):
        switch, mode, temperature, airflow = bytes.fromhex(content)
        result.update(
            switch_state=switch,
            run_mode=mode,
            temperature=temperature,
            air_volume=airflow >> 4,
            air_direction=airflow & 15,
        )
    return result


def _month_string(day: date) -> str:
    return f"{day.year}/{day.month}/1"


def _monthly(rows: list, did: int, start: date, end: date) -> list[dict]:
    """Keep month and year, including a comparison spanning December to January."""
    if not isinstance(rows, list):
        raise TypeError
    reports = {}
    for row in rows:
        _checked(row, did)
        match = re.match(r"^(\d{4})[-/](\d{1,2})(?:[-/T ]|$)", row["StatisMonth"])
        if not match:
            raise ValueError
        year, month = map(int, match.groups())
        day = date(year, month, 1)
        if day in reports:
            raise ValueError
        if start <= day <= end:
            reports[day] = _amount(row["TodayPrice"])
    return [{"month": day.isoformat()[:7], "cost_ils": reports[day]} for day in sorted(reports)]


async def _cloud_report(
    co, service: str, data: Mapping, start: date, end: date, until: datetime
) -> dict:
    did, line = data["did"], data["line_no"]
    devices = await co.hass.async_add_executor_job(co.client.get_devices)
    path, sub = _cloud_path(devices, did, line, service)
    body = {"DID": did}
    if sub:
        body["LineNo"] = line
    if service == HISTORY:
        body.update(
            StartTime=int(dt_util.start_of_local_day(start).timestamp()),
            EndTime=int(until.timestamp()),
            PageSize=PAGE_SIZE,
            PageNumber=data["page"],
        )
    elif service == MONTHLY:
        # The embedded cost chart uses an exclusive next-month boundary.
        body.update(StartTime=_month_string(start), EndTime=_month_string(_months(end, 1)))
    else:
        body.update(StartTime=start.isoformat(), EndTime=end.isoformat())
    reply = await post(co, path, body)
    try:
        if service == MONTHLY:
            return {"scope": "device", "months": _monthly(reply, did, start, end)}
        reply = _checked(reply, did, line if sub else 0)
        if service == COST:
            return {
                "scope": "device",
                "opening_seconds": _integer(reply["OpeningSecond"]),
                "cost_ils": _amount(reply["TotalCost"]),
            }
        key = "ControlRecordList" if path.startswith(PLUG_PATH) else "Rows"
        rows = reply[key]
        if rows is None:
            rows = []
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise TypeError
        return {
            "scope": "circuit" if sub else "device",
            "page": data["page"],
            "page_full": len(rows) == PAGE_SIZE,
            "records": [
                _record(
                    _checked(row, did, line if sub else 0),
                    include_actor_names=data.get("include_actor_names") is True,
                )
                for row in rows
            ],
        }
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="history_invalid_response"
        ) from None


@callback
def async_register_history_services(hass: HomeAssistant) -> None:
    """Register read-only actions. Only the selected source is ever queried."""

    async def handle(call: ServiceCall) -> dict:
        data = call.data
        co = coordinator_for(hass, data["config_entry_id"])
        source = data.get("source", "switcher")
        if ("tariff_ils_per_kwh" in data) != (
            call.service != HISTORY and source == "home_assistant"
        ):
            raise _invalid("history_tariff")
        now = dt_util.now()
        start, end = _period(call.service, data, now.date())
        until = min(now, dt_util.start_of_local_day(end + timedelta(days=1)))
        result = {
            "source": source,
            "did": data["did"],
            "line_no": data["line_no"],
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }
        if source == "home_assistant":
            return result | await local_report(
                hass,
                co,
                data,
                dt_util.start_of_local_day(start).astimezone(UTC),
                until.astimezone(UTC),
                PAGE_SIZE,
                monthly=call.service == MONTHLY,
            )
        # The server accepts history timestamps up to and including EndTime.
        if end < now.date():
            until -= timedelta(seconds=1)
        try:
            return result | await _cloud_report(co, call.service, data, start, end, until)
        except SwitcherAuthError:
            co.config_entry.async_start_reauth(hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from None
        except (SwitcherApiError, OSError):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="account_failed"
            ) from None

    for service, schema in SCHEMAS.items():
        async_register_admin_service(hass, DOMAIN, service, handle, schema, SupportsResponse.ONLY)
