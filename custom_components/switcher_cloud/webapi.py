"""The iOS client's IL endpoints for reports and *metadata only* firmware checks.

Only model/slot are public catalog parameters. The report API is a separate
host and requires explicit per-account consent before sending a session token.
Never trust an unauthenticated redirect, catalog URL or a dynamic region list.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import SwitcherApiError
from .const import CONF_HTTP_REPORTS, DOMAIN

if TYPE_CHECKING:
    from .coordinator import SwitcherCloudCoordinator

_REPORTS = "http://il-papi.ogemray-server.com/"
_CATALOG = "http://appapi.switcher.co.il/Switcher/rest/getFirmwareVersion"
_JSON = frozenset(
    {
        "PlugApi/Plug/ILSwitchRecord",
        "PlugApi/Plug/SwitchRecord",
        "PlugApi/Plug/SubSwitchRecord",
        "PlugApi/Plug/PowerStatisByDate",
        "PlugApi/Plug/PowerStatisByMonth",
    }
)
_FORM = frozenset(
    {
        "WindowCurtains/SwitchRecord",
        "WindowCurtains/SubSwitchRecord",
        "IRApi/ControlRecord",
    }
)


async def _request(hass, method: str, url: str, limit: int, **kwargs: Any) -> dict:
    """Bound time and decoded payload. No retries, redirects, cookies or echoed errors."""
    session = async_create_clientsession(
        hass, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False
    )
    try:
        async with session.request(
            method,
            url,
            **kwargs,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=12, connect=5),
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
        ) as response:
            if response.status != 200 or (response.content_length or 0) > limit:
                raise SwitcherApiError("Switcher web request failed")
            raw = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                if len(raw) + len(chunk) > limit:
                    raise SwitcherApiError("Switcher response too large")
                raw.extend(chunk)
        result = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(result, dict):
            raise SwitcherApiError("Unexpected Switcher web response")
        return result
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError, RecursionError):
        raise SwitcherApiError("Switcher web request failed") from None
    finally:
        session.detach()


async def post(coordinator: SwitcherCloudCoordinator, path: str, data: dict) -> dict | list:
    """Perform one read from a fixed Switcher report endpoint with the active session."""
    if path not in _JSON | _FORM or {"UID", "Token"}.intersection(data):
        raise SwitcherApiError("Unsupported report request")
    if coordinator.config_entry.options.get(CONF_HTTP_REPORTS) is not True:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="http_reports_disabled"
        )
    uid, token = coordinator.client.web_credentials()
    body = {**data, "UID": uid, "Token": token}
    payload = {"json": body} if path in _JSON else {"data": body}
    reply = await _request(coordinator.hass, "POST", _REPORTS + path, 1024 * 1024, **payload)
    code = reply.get("errorCode")
    result = reply.get("data")
    if type(code) not in (int, str) or code not in (0, "0") or not isinstance(result, (dict, list)):
        raise SwitcherApiError("Switcher report unavailable")
    return result


async def get_catalog(coordinator: SwitcherCloudCoordinator, firm_key: str, firm_type: int) -> dict:
    """Query only the four primary and three secondary slots used by the app."""
    from .firmware import CATALOG, SECONDARY_CATALOG

    pair = (firm_key, firm_type)
    if type(firm_type) is not int or (
        pair not in CATALOG.values() and pair not in SECONDARY_CATALOG.values()
    ):
        raise SwitcherApiError("Unsupported firmware catalog")
    record = await _request(
        coordinator.hass,
        "GET",
        _CATALOG,
        16384,
        params={"version": "0", "firmKey": firm_key, "firmType": str(firm_type), "Status": "1"},
    )
    fields = {key: record.get(key) for key in ("version", "hashValue")}
    if "size" in record:
        fields["size"] = record["size"]
    return fields
