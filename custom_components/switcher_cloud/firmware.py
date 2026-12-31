"""Read Switcher firmware metadata without downloading or transmitting firmware."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from . import webapi
from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import DOMAIN
from .coordinator import SwitcherCloudCoordinator
from .devices import body_read_params, model_code
from .management import coordinator_for

# FirmwareInfoCache.checkFirmwareVersionWitType: and the settings view's
# compareVersion:to: use the first image's version for dual-image devices.
CATALOG = {
    "01A1": ("S201_2.5", 0),
    "01A7": ("S202_2.5", 1),
    "01A8": ("S203_2.5", 1),
    "030B": ("S204_2.5", 1),
}
CATALOG_TTL = 24 * 60 * 60
PUBLICATION_DATE = 0x0113
_VERSION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){1,3}")
_DATE = re.compile(
    r"(?P<day>[0-9]{8}|[0-9]{4}[-./][0-9]{1,2}[-./][0-9]{1,2}|"
    r"[0-9]{1,2}[-./][0-9]{1,2}[-./][0-9]{4}|"
    r"[A-Za-z]{3} +[0-9]{1,2} [0-9]{4})"
    r"(?:[ T](?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?Z?)?"
)
SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
        vol.Required("did"): vol.All(
            cv.string, vol.Match(r"^[1-9][0-9]{0,9}\Z"), vol.Coerce(int), vol.Range(max=0xFFFFFFFF)
        ),
        vol.Optional("check_latest", default=False): bool,
        vol.Optional("read_publication_date", default=False): bool,
    }
)


def display_version(raw: object) -> str | None:
    """Render the 0x1343 two-byte hex version like OGEDeviceModel."""
    if not isinstance(raw, str):
        return None
    if re.fullmatch("[0-9a-fA-F]{4}", raw) and raw.upper() not in ("0000", "FFFF"):
        major, minor = bytes.fromhex(raw)
        return f"{major}.{minor:02d}"
    if _VERSION.fullmatch(raw) and any(_parts(raw)):
        return raw
    return None


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(v) for v in version.split("."))


def is_newer(latest: str, installed: str) -> bool:
    """Match the app's numeric, dotted component comparison."""
    return _parts(latest) > _parts(installed)


def _catalog_version(record: object) -> str:
    # The app requires both version and hashValue. Only retain the version.
    if (
        isinstance(record, dict)
        and isinstance(version := record.get("version"), str)
        and _VERSION.fullmatch(version)
        and any(_parts(version))
        and isinstance(record.get("hashValue"), str)
        and record["hashValue"].strip()
    ):
        # The public catalog can pad the major version ("03.21"). Keep
        # HA's displayed form consistent with the installed version ("3.21").
        major, rest = version.split(".", 1)
        return f"{int(major)}.{rest}"
    raise SwitcherApiError("Incomplete firmware catalog entry")


def cached_version(co: SwitcherCloudCoordinator, code: str) -> str | None:
    """Never keep a positive or negative update decision after expiry."""
    cached = co.firmware_catalog.get(code)
    if cached and time.monotonic() - cached[1] < CATALOG_TTL:
        return cached[0]
    return None


def _publication_date(client: SwitcherClient, st: dict) -> str | None:
    """Read the installed firmware date only when explicitly requested."""
    did = st["did_int"]
    body = body_read_params(did, client.uid, client.pwd_block(st["device_pwd"]), [PUBLICATION_DATE])
    result = client.read_params(body, relation_did=did)
    if result.keys() != {PUBLICATION_DATE}:
        return None
    raw = result[PUBLICATION_DATE]
    if not isinstance(raw, bytes) or len(raw) > 64:
        return None
    value = raw.rstrip(b"\0").decode("utf-8", "replace").strip()
    if not (match := _DATE.fullmatch(value)):
        return None
    # Keep the device's spelling and avoid exposing arbitrary strings in a
    # response. This runs in the executor along with the parameter read.
    date = match["day"].replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%b %d %Y"):
        try:
            datetime.strptime(date, fmt)
        except ValueError:
            continue
        return value
    return None


async def _inspect(co: SwitcherCloudCoordinator, data: Mapping[str, Any]) -> dict:
    """Look up one physical device even when only one of its lines is shared."""
    did = data["did"]
    key = next((k for k, v in (co.data or {}).items() if v.get("did_int") == did), None)
    if key is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
    st = dict(co.require_device(key))
    code = model_code(st.get("device_type"))
    installed = display_version(st.get("firmware"))

    def recheck() -> None:
        current = co.require_device(key)
        if any(
            current.get(field) != st.get(field)
            for field in ("did_int", "device_type", "firmware", "owner", "device_pwd", "dmac")
        ):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")

    publication_date = None
    date_status = "not_requested"
    if data["read_publication_date"]:
        try:
            publication_date = await co.hass.async_add_executor_job(
                _publication_date, co.client, st
            )
            date_status = "reported" if publication_date else "unavailable"
        except SwitcherAuthError:
            raise
        except (SwitcherApiError, OSError):
            date_status = "failed"
        recheck()

    latest = None
    catalog_status = "unsupported"
    if code in CATALOG:
        latest = cached_version(co, code)
        catalog_status = "cached" if latest else "not_requested"
        if data["check_latest"]:
            try:
                latest = _catalog_version(await webapi.get_catalog(co, *CATALOG[code]))
            except SwitcherAuthError:
                raise
            except (SwitcherApiError, OSError):
                latest = None
            recheck()
            if latest:
                catalog_status = "checked"
                co.firmware_catalog[code] = (latest, time.monotonic())
            else:
                catalog_status = "failed"
                co.firmware_catalog.pop(code, None)
            co.async_update_listeners()

    return {
        "did": did,
        "device_type": code,
        "installed_version": installed,
        "publication_date": publication_date,
        "publication_date_status": date_status,
        "catalog_status": catalog_status,
        "catalog_authenticated": False if latest else None,
        "latest_version": latest,
        "update_available": is_newer(latest, installed) if latest and installed else None,
        "cloud_install_supported": False,
    }


@callback
def register_firmware(hass: HomeAssistant) -> None:
    """Register an admin-only version check. No automatic catalog traffic."""

    async def handle(call: ServiceCall) -> dict:
        co = coordinator_for(hass, call.data["config_entry_id"])
        try:
            return await _inspect(co, call.data)
        except SwitcherAuthError as exc:
            co.config_entry.async_start_reauth(hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from exc

    async_register_admin_service(
        hass, DOMAIN, "firmware_info", handle, SCHEMA, SupportsResponse.ONLY
    )
