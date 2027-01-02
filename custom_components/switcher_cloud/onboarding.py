"""Label-based onboarding for an authorized account and passive S216 diagnostics."""

from __future__ import annotations

from time import monotonic
from urllib.parse import parse_qsl, urlsplit

import voluptuous as vol
from aioswitcher.bridge import DatagramParser
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .account import StaleSelection
from .api import SwitcherApiError
from .devices import PRODUCTS, Family, classify_line, model_code, parse_onwall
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


def match_label(rows, mac):
    """Validate all rows of a physical unit, including shared subsets of a panel."""
    if not mac or _mac(mac) != mac:
        return None
    matching = [st for st in rows.values() if _mac(st.get("dmac")) == mac]
    if not matching:
        return None
    first = matching[0]
    did = first.get("did_int")
    code = model_code(first.get("device_type"))
    owner = first.get("owner")
    if (type(did) is not int or not 0 < did <= 0xFFFFFFFF or code not in PRODUCTS
            or type(owner) is not bool):
        return None
    keys = []
    for key, st in rows.items():
        if (st.get("did_int") != did and _mac(st.get("dmac")) != mac
                and key != str(did) and not key.startswith(f"{did}_L")):
            continue
        line, kind = st.get("line_no", 0), st.get("line_type", 0)
        if type(line) is not int or type(kind) is not int:
            return None
        family = classify_line(code, line, kind)[0]
        if (
            st.get("_lan_restored") or st.get("did_int") != did or _mac(st.get("dmac")) != mac
            or model_code(st.get("device_type")) != code or st.get("owner") is not owner
            or family is Family.UNKNOWN or st.get("family") != family
            or family is not Family.MIX and (line or kind)
            or key != (f"{did}_L{line}" if line else str(did))
        ):
            return None
        keys.append(key)
    return str(did), code, owner, tuple(sorted(keys))


def label_status(entry, mac):
    """Read only the selected HA account. The caller receives no MAC or QR data."""
    if entry is None or entry.state is not ConfigEntryState.LOADED or not _mac(mac):
        return {"status": "unavailable"}
    co = entry.runtime_data
    if not co.last_update_success or not co.lan.cloud_available:
        return {"status": "unavailable"}
    rows = co.data or {}
    if not any(_mac(st.get("dmac")) == mac for st in rows.values()):
        return {"status": "waiting"}
    if not (match := match_label(rows, mac)):
        return {"status": "ambiguous"}
    _, code, owner, keys = match
    return {"status": "matched", "model": PRODUCTS[code], "owner": owner, "keys": list(keys)}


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


async def observe(mac, *, include_source=False):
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
    if len(found) != 1:
        return None
    source, values = next(iter(found.items()))
    return (source, values) if include_source else values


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
        return match_label(self._setup_rows(), self._label)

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
        key, code, _owner, _keys = self._matched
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
                step_id="onwall_listen", last_step=False,
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In({k: f"On Wall · #{k}" for k in choices}),
                    vol.Required("listen", default=False): bool,
                    vol.Optional("monitor", default=False): bool,
                }),
            )
        if user_input["listen"] is not True:
            return self.async_abort(reason="cancelled")
        key = user_input["device"]
        if key not in choices or choices[key] != self._onwall_choices.get(key):
            return self.async_abort(reason="stale")
        mac, owner = choices[key]
        self._monitors = dict(self.config_entry.options.get("onwall_monitor", {}))
        observed = await observe(mac, include_source=True)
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
        if observed is None:
            return self.async_abort(reason="onwall_missing")
        (host, local_id), result = observed
        if user_input.get("monitor") is True:
            self._monitor_key = key
            self._monitor_until = monotonic() + 180
            self._source = {"host": host, "device_id": local_id, "owner": owner, "dmac": mac}
            return await self.async_step_confirm_monitor()
        return self.async_abort(
            reason="onwall_on" if result[0] else "onwall_off",
            description_placeholders={"power": str(result[1])},
        )

    def _save_monitors(self, updated):
        opts = dict(self.config_entry.options)
        if self._monitors != opts.pop("onwall_monitor", {}):
            return self.async_abort(reason="stale")
        if updated:
            opts["onwall_monitor"] = updated
        return self.async_create_entry(title="", data=opts)

    async def async_step_confirm_monitor(self, user_input=None):
        key, source = self._monitor_key, self._source
        try:
            match = match_label(self._setup_rows(), source["dmac"])
        except StaleSelection:
            return self.async_abort(reason="unavailable")
        if (
            match != (key, "0321", source["owner"], (key,))
            or monotonic() > self._monitor_until
            or source["device_id"] in ("000000", "ffffff")
            or any(other != key and (cfg.get("host") == source["host"]
                   or cfg.get("device_id") == source["device_id"])
                   for other, cfg in self._monitors.items())
        ):
            return self.async_abort(reason="stale")
        if user_input is None:
            return self.async_show_form(
                step_id="confirm_monitor", last_step=True,
                description_placeholders={
                    "device": key, "host": source["host"], "local_id": source["device_id"],
                },
                data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            )
        if user_input["confirm"] is not True:
            return self.async_abort(reason="cancelled")
        return self._save_monitors({**self._monitors, key: source})

    async def async_step_stop_monitor(self, user_input=None):
        if user_input is None:
            self._monitors = dict(self.config_entry.options.get("onwall_monitor", {}))
            if not self._monitors:
                return self.async_abort(reason="onwall_none")
            return self.async_show_form(
                step_id="stop_monitor", last_step=True,
                data_schema=vol.Schema({
                    vol.Required("device"): vol.In({k: f"On Wall · #{k}" for k in self._monitors}),
                    vol.Required("confirm", default=False): bool,
                }),
            )
        if user_input["confirm"] is not True:
            return self.async_abort(reason="cancelled")
        return self._save_monitors({
            k: cfg for k, cfg in self._monitors.items() if k != user_input["device"]
        })
