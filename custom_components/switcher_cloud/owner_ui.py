"""Supervised owner removal. No service, automatic retry, or guest path."""

from __future__ import annotations

import asyncio
import base64
import struct
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState

from .account import StaleSelection, _roster, _uid, checked_request
from .api import SwitcherApiError, SwitcherClient
from .const import DOMAIN
from .devices import CURTAIN_LINE, PANEL_LINES, PRODUCTS, Family, classify_line, model_code
from .lan_discovery import _mac

_RESET = 0x0F11
_RELEASE = 0x1307
_RELEASE_S201 = 0x1306
_S201 = frozenset({"01A1", "01A7", "01A8", "030B", "030F", "0317"})
_ERRORS = (SwitcherApiError, OSError, KeyError, ValueError, TypeError, OverflowError)


@dataclass(frozen=True)
class _Target:
    uid: int
    did: int
    code: str
    mac: str
    lines: tuple[tuple[int, int], ...]

    @property
    def label(self):
        return f"{PRODUCTS[self.code]} · #{self.did} · ×{len(self.lines)}"


def _identity(uid, did, rows):
    """All lines must be recognized and owned, including every panel circuit."""
    if not rows or type(did) is not int or not 0 < did <= 0xFFFFFFFF:
        raise StaleSelection
    code = model_code(rows[0].get("device_type"))
    mac = _mac(rows[0].get("dmac"))
    if not mac or code not in PRODUCTS:
        raise StaleSelection
    lines = []
    for row in rows:
        line, kind = row.get("line_no", 0), row.get("line_type", 0)
        if (
            row.get("owner") is not True or row.get("did_int") != did
            or model_code(row.get("device_type")) != code or _mac(row.get("dmac")) != mac
            or type(line) is not int or type(kind) is not int
            or classify_line(code, line, kind)[0] == Family.UNKNOWN
        ):
            raise StaleSelection
        lines.append((line, kind))
    expected = list(enumerate(PANEL_LINES.get(code, ()), 1)) or [(0, 0)]
    if sorted(lines) != expected:
        raise StaleSelection
    return _Target(uid, did, code, mac, tuple(expected))


def _check_idle(row, device):
    raw = base64.b64decode(device["WorkStatus"], validate=True)
    if row.get("power_raw") not in (None, 0):
        raise StaleSelection
    family = row["family"]
    if family == Family.PLUG and (not 28 <= len(raw) < 65 or raw[:2] != bytes(2)):
        raise StaleSelection
    if family in (Family.BATH_HEATER, Family.ON_WALL) and (
        len(raw) not in (32, 33) or raw[1] != 0
    ):
        raise StaleSelection
    if family == Family.AIRCON and len(raw) not in (30, 32):
        raise StaleSelection
    if family == Family.MIX and len(raw) not in (65, 69, 75):
        raise StaleSelection
    if row["family"] == Family.CURTAIN or row["line_type"] == CURTAIN_LINE:
        if (row.get("moving_up") is False and row.get("moving_down") is False
                and row.get("locked") is False and type(row.get("position")) is int):
            return
    elif row.get("on") is False:
        return
    raise StaleSelection


def _inventory(client, target):
    result = []
    for row in client.get_devices():
        if not isinstance(row, dict) or type(row.get("DID")) not in (int, str):
            raise StaleSelection
        did = int(row["DID"])
        if not 0 < did <= 0xFFFFFFFF or str(did) != str(row["DID"]):
            raise StaleSelection
        if did == target.did:
            for field in ("LineNo", "LineType"):
                value = row.get(field, 0)
                if type(value) not in (int, str) or str(int(value)) != str(value):
                    raise StaleSelection
            result.append(row)
        elif _mac(row.get("DMAC")) == target.mac:
            raise StaleSelection
    if _uid(client) != target.uid:
        raise StaleSelection
    return result


def _fresh(client, target, *, reset):
    """Check the roster and then inventory again immediately before either write."""
    if _uid(client) != target.uid:
        raise StaleSelection
    users = _roster(client, target.uid, target.did)
    if len(users) != 1 or users[0].uid != target.uid or users[0].role != 1:
        raise StaleSelection
    devices = _inventory(client, target)
    rows = [client.device_state(r) for r in devices]
    if _identity(_uid(client), target.did, rows) != target:
        raise StaleSelection
    if any(str(r.get("OnlineStatus")) != ("1" if reset else "0") for r in devices):
        raise StaleSelection
    if not reset:
        return None
    for row, device in zip(rows, devices, strict=True):
        _check_idle(row, device)
    credentials = {client.device_password(row) for row in devices}
    if len(credentials) != 1:
        raise StaleSelection
    password = credentials.pop()
    if not password or "\0" in password or "\ufffd" in password or len(password.encode()) > 32:
        raise StaleSelection
    return password


def _submit(client: SwitcherClient, target: _Target, *, reset, password, deadline, session):
    relation = struct.pack("<I2x", target.did)
    if (
        _uid(client) != target.uid or time.monotonic() >= deadline
        or client.session != session or not client.session_ready()
    ):
        raise StaleSelection
    if reset:
        # The two controller branches use the same command and different envelopes.
        prefix = struct.pack("<II", target.did, target.uid)
        if target.code in _S201:
            checked_request(
                client, _RESET, prefix + password.encode().ljust(32, b"\0"),
                encrypted=True, version=b"\x02\x32", control=0x0100, relation_id=relation,
            )
        else:
            checked_request(client, _RESET, prefix + client.pwd_block(password), relation_id=relation)
        return
    # Require an independent confirmation after physical reset. Never chain writes.
    cmd = _RELEASE_S201 if target.code in _S201 else _RELEASE
    checked_request(client, cmd, struct.pack("<IBI", target.uid, 1, target.did), relation_id=relation)


class OwnerSteps:
    """Both operations are single-use and expire. Never save credentials in a flow."""

    def _owner_co(self):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            raise StaleSelection
        co = entry.runtime_data
        if (
            not co.last_update_success or not co.lan.cloud_available or co.client.auth_error
            or not co.client.session_ready() or not co.client.session
            or entry.unique_id != f"switcher_{_uid(co.client)}"
        ):
            raise StaleSelection
        return co

    def _owner_candidates(self):
        co = self._owner_co()
        uid = _uid(co.client)
        grouped = {}
        for row in (co.data or {}).values():
            grouped.setdefault(row.get("did_int"), []).append(row)
        candidates = {}
        for did, rows in grouped.items():
            if str(did) in self.config_entry.options.get("lan", {}):
                continue
            try:
                candidates[str(did)] = _identity(uid, did, rows)
            except StaleSelection:
                continue
        return candidates

    async def async_step_owner_device(self, user_input=None):
        try:
            choices = self._owner_candidates()
        except _ERRORS:
            return self.async_abort(reason="unavailable")
        if not choices:
            return self.async_abort(reason="owner_none")
        if user_input is None:
            self._owner_choices = choices
            return self.async_show_form(
                step_id="owner_device", last_step=False,
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In({k: v.label for k, v in choices.items()}),
                    vol.Required("already_reset", default=False): bool,
                }),
            )
        target = self._owner_choices.get(user_input["device"])
        if not target or choices.get(str(target.did)) != target:
            return self.async_abort(reason="stale")
        self._owner_selected = target
        self._owner_until = time.monotonic() + 180
        if user_input["already_reset"]:
            return await self.async_step_owner_release()
        return await self.async_step_owner_reset()

    async def async_step_owner_reset(self, user_input=None):
        return await self._owner_confirm(True, user_input)

    async def async_step_owner_release(self, user_input=None):
        return await self._owner_confirm(False, user_input)

    async def _owner_confirm(self, reset, user_input):
        target = self._owner_selected
        if not target or time.monotonic() >= self._owner_until:
            return self.async_abort(reason="stale")
        if user_input is None:
            return self.async_show_form(
                step_id="owner_reset" if reset else "owner_release",
                description_placeholders={"target": target.label},
                data_schema=vol.Schema({
                    vol.Required("device_mac"): str,
                    vol.Required("present", default=False): bool,
                    vol.Required("confirm", default=False): bool,
                }), last_step=True,
            )
        self._owner_selected = None
        if user_input["present"] is not True or user_input["confirm"] is not True:
            return self.async_abort(reason="cancelled")
        if _mac(user_input["device_mac"].strip()) != target.mac:
            return self.async_abort(reason="stale")
        submitting = False
        try:
            co = self._owner_co()
            lock = self.hass.data.setdefault(f"{DOMAIN}_owner_lock", asyncio.Lock())
            if lock.locked():
                raise StaleSelection
            async with lock, AsyncExitStack() as stack:
                client = co.client
                session = client.session
                for line, _ in target.lines:
                    key = f"{target.did}_L{line}" if line else str(target.did)
                    await stack.enter_async_context(co._command_locks.setdefault(key, asyncio.Lock()))
                # A timeout is ambiguous. Do not replay the same operation from a
                # second form. Physical release has a separate confirmation.
                used = self.hass.data.setdefault(f"{DOMAIN}_owner_submitted", {})
                attempted = (target.uid, target.did, reset)
                if used.get(attempted, 0) > time.monotonic():
                    raise StaleSelection
                if self._owner_candidates().get(str(target.did)) != target:
                    raise StaleSelection
                deadline = self._owner_until
                password = await self.hass.async_add_executor_job(
                    lambda: _fresh(client, target, reset=reset)
                )
                if (
                    self._owner_co() is not co or co.client is not client
                    or self._owner_candidates().get(str(target.did)) != target
                    or time.monotonic() >= deadline
                ):
                    raise StaleSelection
                used[attempted] = time.monotonic() + 600
                submitting = True
                await self.hass.async_add_executor_job(
                    lambda: _submit(client, target, reset=reset, password=password,
                                    deadline=deadline, session=session)
                )
                if reset:
                    return self.async_abort(reason="owner_reset_sent")
                if await self.hass.async_add_executor_job(_inventory, client, target):
                    return self.async_abort(reason="owner_uncertain")
                await co.async_refresh()
                if (
                    self._owner_co() is co and _uid(co.client) == target.uid
                    and not any(r.get("did_int") == target.did for r in (co.data or {}).values())
                ):
                    return self.async_abort(reason="owner_removed")
        except StaleSelection:
            return self.async_abort(reason="owner_uncertain" if submitting else "owner_blocked")
        except _ERRORS:
            pass
        return self.async_abort(reason="owner_uncertain")
