"""Operate a reviewed vendor group via authorized HA entities, never a raw target string."""
from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from .api import SwitcherApiError
from .const import DOMAIN
from .devices import CURTAIN_LINE, LIGHT_LINE, Family
from .groups import _integer, _manage
from .management import coordinator_for

GROUP_SCHEMA = vol.Schema({
    vol.Required("config_entry_id"): str,
    vol.Required("group_id"): vol.All(_integer, vol.Range(min=1, max=65535)),
    vol.Required("command"): vol.In(("turn_on", "turn_off", "open", "close", "stop")),
    vol.Required("members"): vol.All([{
        vol.Required("did"): vol.All(_integer, vol.Range(min=1, max=0xFFFFFFFF)),
        vol.Required("line_no"): vol.All(_integer, vol.Range(min=0, max=4)),
    }], vol.Length(min=1)),
    vol.Required("confirm"): bool,
})


def _reject():
    return ServiceValidationError(translation_domain=DOMAIN, translation_key="group_changed")


def _target(hass, co, entry_id, key, command):
    st = co.require_device(key)
    family = Family(st["family"])
    line = st.get("line_type")
    service = command
    if family == Family.CURTAIN or (family == Family.MIX and line == CURTAIN_LINE):
        if command not in ("open", "close", "stop"):
            raise _reject()
        kind = domain = suffix = "cover"
        service += "_cover"
    elif command not in ("turn_on", "turn_off"):
        raise _reject()
    elif family == Family.MIX and line == LIGHT_LINE:
        kind = domain = suffix = "light"
    elif family == Family.AIRCON:
        kind = domain = suffix = "climate"
    elif st.get("boiler") or family in (Family.PLUG, Family.BATH_HEATER):
        kind = "boiler" if st.get("boiler") else family.value
        domain, suffix = "switch", "power"
    else:
        raise _reject()
    reg = er.async_get(hass)
    entity_id = reg.async_get_entity_id(domain, DOMAIN, f"{DOMAIN}_{key}_{suffix}")
    entity = reg.async_get(entity_id) if entity_id else None
    state = hass.states.get(entity_id) if entity_id else None
    if (not entity or entity.config_entry_id != entry_id or entity.disabled or not state
            or state.state in ("unavailable", "unknown")):
        raise _reject()
    return kind, domain, service, entity_id, st.get("dmac"), st.get("device_type")


async def _operate(hass, co, call):
    data = call.data
    if not data["confirm"]:
        raise _reject()
    entry_id, command = data["config_entry_id"], data["command"]
    result = await hass.async_add_executor_job(_manage, co.client, {"action": "list"})
    group = next((g for g in result["groups"] if g["group_id"] == data["group_id"]), None)
    if not group:
        raise _reject()
    expected = sorted((m["did"], m["line_no"]) for m in data["members"])
    if (len(set(expected)) != len(expected)
            or sorted((m["did"], m["line_no"]) for m in group["members"]) != expected):
        raise _reject()
    targets = {}
    for did, line in expected:
        key = f"{did}_L{line}" if line else str(did)
        targets[key] = _target(hass, co, entry_id, key, command)
    if len({target[0] for target in targets.values()}) != 1:
        raise _reject()

    # Let unrelated devices run concurrently. The coordinator serializes its writes.
    capacity = asyncio.Semaphore(4)

    async def send(key, target):
        async with capacity:
            try:
                if (coordinator_for(hass, entry_id) is not co
                        or _target(hass, co, entry_id, key, command) != target):
                    return {"key": key, "result": "skipped"}
                _, domain, service, entity_id, *_ = target
                await hass.services.async_call(
                    domain, service, {"entity_id": entity_id}, blocking=True, context=call.context
                )
                return {"key": key, "result": "completed"}
            except (HomeAssistantError, OSError, ValueError, SwitcherApiError):
                return {"key": key, "result": "unconfirmed"}

    results = await asyncio.gather(*(send(k, target) for k, target in targets.items()))
    if not call.return_response and any(r["result"] != "completed" for r in results):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="group_partial")
    return {"results": results}


@callback
def register_group_control(hass: HomeAssistant, locks):
    async def handle(call: ServiceCall):
        entry_id = call.data["config_entry_id"]
        async with locks.setdefault(entry_id, asyncio.Lock()):
            try:
                return await _operate(hass, coordinator_for(hass, entry_id), call)
            except (SwitcherApiError, OSError) as exc:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="account_failed"
                ) from exc

    async_register_admin_service(
        hass, DOMAIN, "control_group", handle, GROUP_SCHEMA, SupportsResponse.OPTIONAL
    )
