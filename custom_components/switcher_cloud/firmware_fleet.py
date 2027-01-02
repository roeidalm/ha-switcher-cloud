"""Fleet review using a cached inventory and optional, deduplicated public lookups."""

from __future__ import annotations

import time

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from . import webapi
from .api import SwitcherApiError
from .const import DOMAIN
from .devices import PRODUCTS, model_code
from .firmware import (
    CATALOG,
    SECONDARY_CATALOG,
    _catalog_size,
    _catalog_version,
    _parts,
    cached_version,
    display_version,
    is_newer,
)
from .management import coordinator_for

_SCHEMA = vol.Schema({
    vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
    vol.Optional("check_latest", default=False): bool,
})


def _inventory(co):
    if not co.last_update_success or not co.lan.cloud_available:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
    snapshot = {}
    for row in (co.data or {}).values():
        code = model_code(row.get("device_type"))
        did = row.get("did_int")
        if code not in PRODUCTS or type(did) is not int or not 0 < did <= 0xFFFFFFFF:
            continue
        ident = (
            code, row.get("dmac"), row.get("owner") is True,
            display_version(row.get("firmware")), row.get("online") is True,
            row.get("control_mode", "cloud"),
        )
        if did in snapshot and snapshot[did] != ident:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
        snapshot[did] = ident
    return snapshot


def _review(code, installed, primary, second):
    if code not in CATALOG:
        return "no_catalog"
    if not installed:
        return "installed_unknown"
    if not primary or (code in SECONDARY_CATALOG and not second):
        return "incomplete"
    if second and _parts(primary) != _parts(second):
        return "versions_differ"
    return "newer_listed" if is_newer(primary, installed) else "no_newer_listed"


async def review(hass, entry_id, check_latest):
    """No device calls. Never mix a fresh primary and a stale secondary on refresh."""
    co = coordinator_for(hass, entry_id)
    uid = co.client.uid
    snapshot = _inventory(co)
    pending = {}
    sizes = {}
    if check_latest:
        for code in sorted({r[0] for r in snapshot.values()}):
            for suffix, catalog in (("", CATALOG), (":2", SECONDARY_CATALOG)):
                if code in catalog:
                    try:
                        record = await webapi.get_catalog(co, *catalog[code])
                        version = _catalog_version(record)
                        sizes[code + suffix] = _catalog_size(record)
                    except (SwitcherApiError, OSError):
                        version = None
                    pending[code + suffix] = version
                    if (coordinator_for(hass, entry_id) is not co or co.client.uid != uid
                            or _inventory(co) != snapshot):
                        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
        if pending:
            now = time.monotonic()
            for key, version in pending.items():
                if version:
                    co.firmware_catalog[key] = (version, now)
                else:
                    co.firmware_catalog.pop(key, None)
            co.async_update_listeners()
    devices = []
    for did, (code, _, owner, installed, online, route) in sorted(snapshot.items()):
        primary = cached_version(co, code)
        secondary = cached_version(co, f"{code}:2") if code in SECONDARY_CATALOG else None
        devices.append({
            "did": did, "model": PRODUCTS[code], "device_type": code,
            "owner": owner, "online": online, "route": route,
            "installed": installed, "primary": primary, "secondary": secondary,
            "primary_size_raw": sizes.get(code), "secondary_size_raw": sizes.get(f"{code}:2"),
            "image_slots": 2 if code in SECONDARY_CATALOG else int(code in CATALOG),
            "review": _review(code, installed, primary, secondary),
        })
    return {
        "devices": devices, "catalog_requests": len(pending),
        "catalog_authenticated": False, "installation_supported": False,
    }


@callback
def register_fleet(hass: HomeAssistant):
    async def handle(call: ServiceCall):
        return await review(hass, call.data["config_entry_id"], call.data["check_latest"])

    async_register_admin_service(hass, DOMAIN, "firmware_inventory", handle, _SCHEMA, SupportsResponse.ONLY)
