"""Label-based onboarding for an authorized account and passive S216 diagnostics."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import voluptuous as vol
from aioswitcher.bridge import DatagramParser
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .account import StaleSelection
from .api import SwitcherApiError
from .devices import PRODUCTS, model_code, parse_onwall
from .lan_config import valid_host
from .lan_discovery import _mac, listen_type2
from .lan_ui import _devices


def label_mac(label: str) -> str | None:
    """Read only the label's dmac field. Never follow the link or store its query."""
    if not isinstance(label, str) or len(label) > 1024 or not label.isprintable():
        return None
    text = label.strip()
    if plain := _mac(text):
        return plain
    try:
        parts = urlsplit(text)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username:
            return None
        params = parse_qsl(parts.query, errors="strict", keep_blank_values=True, max_num_fields=16)
    except ValueError:
        return None
    macs = [v for key, v in params if key.lower() == "dmac"]
    return _mac(macs[0]) if len(macs) == 1 else None


def _s216(data, host, mac):
    """Use the SDK's 94-byte prefix, two-byte length field and known status layout."""
    if (
        len(data) not in (170, 171) or data[:2] != b"\xfe\xf0" or data[38:40] != b"\xf0\xfe"
        or int.from_bytes(data[2:4], "little") != len(data)
        or data[74:76] != b"\x03\x21" or not valid_host(host)
        or not mac or _mac(DatagramParser(data).get_mac_type2()) != mac
    ):
        return None
    raw = data[134:-4]
    if int.from_bytes(data[132:134], "little") != len(raw) or raw[1] not in (0, 1):
        return None
    state = parse_onwall(raw)
    return (host, DatagramParser(data).get_device_id()), state.on, state.power_raw


async def observe(mac):
    """Telemetry is advisory only and can never authorize an address or a command."""
    found = {}

    def receive(data, host):
        # Bound memory even in the presence of conflicting sources.
        if len(found) < 2 and (result := _s216(data, host, mac)):
            found[result[0]] = result[1:]

    try:
        await listen_type2(receive)
    except OSError:
        return None
    return next(iter(found.values())) if len(found) == 1 else None


class OnboardingSteps:
    """No inventory lookup by untrusted MAC outside the selected account."""

    def _setup_rows(self):
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            raise StaleSelection
        co = entry.runtime_data
        if not co.last_update_success or not co.lan.cloud_available:
            raise StaleSelection
        return co.data or {}

    def _match_label(self):
        rows = self._setup_rows()
        ids = {str(st.get("did_int")) for st in rows.values() if _mac(st.get("dmac")) == self._label}
        if len(ids) != 1:
            return None
        key = ids.pop()
        row = _devices(rows).get(key) or rows.get(key)
        if not row or _mac(row.get("dmac")) != self._label:
            return None
        if model_code(row.get("device_type")) not in PRODUCTS:
            return None
        return key, model_code(row["device_type"]), row.get("owner") is True

    async def async_step_label(self, user_input=None):
        errors = {}
        if user_input is not None:
            self._label = label_mac(user_input["label"])
            if self._label:
                try:
                    self._matched = self._match_label()
                    if self._matched is None:
                        return await self.async_step_label_wait()
                    return await self.async_step_label_found()
                except StaleSelection:
                    return self.async_abort(reason="unavailable")
            errors["label"] = "label_invalid"
        return self.async_show_form(
            step_id="label", data_schema=vol.Schema({
                vol.Required("label"): TextSelector(TextSelectorConfig(
                    type=TextSelectorType.PASSWORD, autocomplete="off"
                )),
            }), errors=errors, last_step=False,
        )

    async def async_step_label_wait(self, user_input=None):
        if user_input is not None:
            if user_input["refresh"] is not True:
                return self.async_abort(reason="cancelled")
            try:
                self._setup_rows()
                await self.config_entry.runtime_data.async_refresh()
                self._matched = self._match_label()
                if self._matched:
                    return await self.async_step_label_found()
            except (SwitcherApiError, OSError):
                return self.async_abort(reason="unavailable")
        return self.async_show_form(
            step_id="label_wait", last_step=False,
            data_schema=vol.Schema({vol.Required("refresh", default=False): bool}),
        )

    async def async_step_label_found(self, user_input=None):
        key, code, _owner = self._matched
        if user_input is None:
            return self.async_show_form(
                step_id="label_found", last_step=False,
                description_placeholders={"model": PRODUCTS[code], "device": key},
                data_schema=vol.Schema({vol.Required("local", default=False): bool}),
            )
        try:
            if self._match_label() != self._matched:
                return self.async_abort(reason="stale")
            if user_input["local"] is not True:
                return self.async_abort(reason="label_cloud")
            if code == "0321":
                return await self.async_step_onwall_listen()
            return self._lan_picker({key: _devices(self._setup_rows())[key]})
        except (StaleSelection, KeyError):
            return self.async_abort(reason="stale")

    async def async_step_onwall_listen(self, user_input=None):
        try:
            rows = self._setup_rows()
        except StaleSelection:
            return self.async_abort(reason="unavailable")
        matched = getattr(self, "_matched", None)
        by_mac = {}
        for row in rows.values():
            by_mac.setdefault(_mac(row.get("dmac")), set()).add(str(row.get("did_int")))
        choices = {
            k: (_mac(st.get("dmac")), st.get("owner") is True)
            for k, st in rows.items()
            if k == str(st.get("did_int")) and _mac(st.get("dmac"))
            and model_code(st.get("device_type")) == "0321"
            and by_mac[_mac(st.get("dmac"))] == {k}
            and (not matched or (k == matched[0] and _mac(st["dmac"]) == self._label
                                 and (st.get("owner") is True) == matched[2]))
        }
        if not choices:
            return self.async_abort(reason="onwall_none")
        if user_input is None:
            self._onwall_choices = choices
            return self.async_show_form(
                step_id="onwall_listen", last_step=True,
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In({k: f"On Wall · #{k}" for k in choices}),
                    vol.Required("listen", default=False): bool,
                }),
            )
        if user_input["listen"] is not True:
            return self.async_abort(reason="cancelled")
        key = user_input["device"]
        if key not in choices or choices[key] != self._onwall_choices.get(key):
            return self.async_abort(reason="stale")
        mac, owner = choices[key]
        result = await observe(mac)
        try:
            rows = self._setup_rows()
            if any(_mac(v.get("dmac")) == mac and str(v.get("did_int")) != key for v in rows.values()):
                return self.async_abort(reason="stale")
            row = rows[key]
            if (model_code(row.get("device_type")) != "0321" or str(row.get("did_int")) != key
                    or _mac(row.get("dmac")) != mac or (row.get("owner") is True) != owner):
                return self.async_abort(reason="stale")
        except (StaleSelection, KeyError):
            return self.async_abort(reason="stale")
        if result is None:
            return self.async_abort(reason="onwall_missing")
        return self.async_abort(
            reason="onwall_on" if result[0] else "onwall_off",
            description_placeholders={"power": str(result[1])},
        )
