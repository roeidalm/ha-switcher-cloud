"""Passive, opt-in On Wall diagnostics. These readings never enter control state."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import dataclass

from aioswitcher.bridge import DatagramParser
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN
from .devices import model_code
from .lan_config import valid_host
from .lan_discovery import _mac, listen_type2
from .onboarding import _s216

_MAX_AGE = 60
_PAUSE = 6
_RETRY = 60
_OPTION = "onwall_monitor"


@dataclass(frozen=True)
class _Target:
    mac: str
    owner: bool
    host: str
    local_id: str


def _targets(entry) -> dict[str, _Target]:
    """Require an unambiguous, online account record for every saved endpoint."""
    candidates = entry.options.get(_OPTION)
    if not isinstance(candidates, dict) or not candidates:
        return {}
    co = entry.runtime_data
    uid = co.client.uid
    if (
        co._stopped
        or not co.last_update_success
        or not co.lan.cloud_available
        or co.client.auth_error
        or type(uid) is not int
        or uid <= 0
        or entry.unique_id != f"switcher_{uid}"
        or not isinstance(co.data, dict)
    ):
        return {}

    rows = co.data
    if not all(isinstance(row, dict) for row in rows.values()):
        return {}
    macs = Counter(_mac(row.get("dmac")) for row in rows.values())
    dids = Counter(str(row.get("did_int")) for row in rows.values())
    matches = {}
    for key, config in candidates.items():
        if (
            not isinstance(key, str)
            or not isinstance(config, dict)
            or config.keys() != {"dmac", "owner", "host", "device_id"}
        ):
            continue
        row = rows.get(key, {})
        did, mac = row.get("did_int"), _mac(config["dmac"])
        host, local_id = config["host"], config["device_id"]
        if (
            type(did) is not int
            or not 0 < did <= 0xFFFFFFFF
            or key != str(did)
            or dids[key] != 1
            or model_code(row.get("device_type")) != "0321"
            or not mac
            or _mac(row.get("dmac")) != mac
            or macs[mac] != 1
            or type(config["owner"]) is not bool
            or row.get("owner") is not config["owner"]
            or row.get("online") is not True
            or row.get("cloud_online", True) is not True
            or row.get("_lan_restored")
            or not valid_host(host)
            or not isinstance(local_id, str)
            or not re.fullmatch(r"[0-9a-fA-F]{6}", local_id)
            or local_id.lower() in ("000000", "ffffff")
        ):
            continue
        matches[key] = _Target(mac, config["owner"], host, local_id.lower())
    hosts = Counter(t.host for t in matches.values())
    ids = Counter(t.local_id for t in matches.values())
    return {k: t for k, t in matches.items() if hosts[t.host] == ids[t.local_id] == 1}


class _Monitor:
    """One bounded listener per opted-in account, with no route to a command."""

    def __init__(self, hass, entry, add_entities):
        self.hass = hass
        self.entry = entry
        self.add_entities = add_entities
        self.targets: dict[str, _Target] = {}
        self.known: set[str] = set()
        self.entities: set[_Diagnostic] = set()
        self.samples = {}
        self.expiry = {}
        self.task = None
        self.configured = set()
        self.unsubscribe = None
        self.closed = False

    @callback
    def setup(self):
        self.entry.async_on_unload(self.close)
        self.entry.async_on_unload(self.entry.add_update_listener(self.options_changed))
        self.apply_options()

    async def options_changed(self, _hass, _entry):
        self.apply_options()

    @callback
    def apply_options(self):
        if self.closed:
            return
        config = self.entry.options.get(_OPTION, {})
        if not isinstance(config, dict):
            self.stop()
            return
        configured = {
            k for k in config if isinstance(k, str) and re.fullmatch(r"[1-9][0-9]{0,9}", k)
        }
        if configured and self.unsubscribe is None:
            self.unsubscribe = self.entry.runtime_data.async_add_listener(self.sync)
        elif not configured and self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        self.sync()
        # A removed option is distinct from a temporary outage or role change.
        # Use the registry to include disabled sensors absent from the platform.
        for key in self.configured - configured:
            self.known.discard(key)
            registry = er.async_get(self.hass)
            for suffix in ("watts", "relay"):
                uid = f"{DOMAIN}_{key}_onwall_lan_{suffix}"
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, uid)
                if (
                    entity_id
                    and registry.async_get(entity_id).config_entry_id == self.entry.entry_id
                ):
                    registry.async_remove(entity_id)
        self.configured = configured

    @callback
    def sync(self):
        if self.closed:
            return
        targets = {} if self.hass.is_stopping else _targets(self.entry)
        if self.targets == targets:
            return
        self.stop()
        self.targets = targets
        new = []
        for key in targets.keys() - self.known:
            new.extend((_Diagnostic(self, key, watts=True), _Diagnostic(self, key, watts=False)))
            self.known.add(key)
        if new:
            self.add_entities(new)
        if targets:
            self.task = self.entry.async_create_background_task(
                self.hass, self.run(targets), "switcher_cloud_passive_onwall", eager_start=False
            )

    @callback
    def close(self):
        self.closed = True
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        self.stop()

    @callback
    def stop(self):
        self.targets = {}
        if self.task:
            self.task.cancel()
            self.task = None
        for key in list(self.samples):
            self.clear(key)

    @callback
    def publish(self, key):
        if not self.closed:
            for entity in self.entities:
                if entity.key == key:
                    entity.async_write_ha_state()

    @callback
    def clear(self, key):
        if cancel := self.expiry.pop(key, None):
            cancel()
        if self.samples.pop(key, None) is not None:
            self.publish(key)

    @callback
    def record(self, key, sample):
        age = self.hass.loop.time() - sample[0]
        if age >= _MAX_AGE:
            self.clear(key)
            return
        if cancel := self.expiry.pop(key, None):
            cancel()
        self.samples[key] = sample

        @callback
        def expire(_now):
            if self.samples.get(key) is sample:
                self.clear(key)

        self.expiry[key] = async_call_later(self.hass, _MAX_AGE - age, expire)
        self.publish(key)

    async def run(self, targets):
        while self.targets is targets and not self.hass.is_stopping:
            if _targets(self.entry) != targets:
                self.sync()
                return
            try:
                await self.window(targets)
            except OSError:
                # Port already in use, bind timeout or unavailable interface.
                await asyncio.sleep(_RETRY)
            else:
                await asyncio.sleep(_PAUSE)

    async def window(self, targets):
        """Publish only after the entire window agrees on each source."""
        by_mac = {t.mac: key for key, t in targets.items()}
        by_host = {t.host: key for key, t in targets.items()}
        by_id = {t.local_id: key for key, t in targets.items()}
        reports, rejected = {}, set()
        active = True

        def receive(data, host):
            if (
                not active
                or self.targets is not targets
                or not isinstance(data, bytes)
                or len(data) not in (170, 171)
                or not valid_host(host)
            ):
                return
            mac = _mac(DatagramParser(data).get_mac_type2())
            report = _s216(data, host, mac)
            if not report:
                return
            (_, local_id), on, power = report
            keys = (by_mac.get(mac), by_host.get(host), by_id.get(local_id.lower()))
            key = keys[0]
            if key is not None and keys == (key, key, key):
                if key not in rejected:
                    reports[key] = (self.hass.loop.time(), on, power if on else 0)
                return
            for conflict in set(keys) - {None} - rejected:
                rejected.add(conflict)
                self.clear(conflict)

        try:
            await listen_type2(receive)
        finally:
            active = False
        if self.targets is not targets or self.hass.is_stopping:
            return
        if _targets(self.entry) != targets:
            self.sync()
            return
        for key in reports.keys() - rejected:
            self.record(key, reports[key])


class _Diagnostic(SensorEntity):
    """Independent advisory state, without access to any device command."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, monitor, key, *, watts):
        self.monitor = monitor
        self.key = key
        self.watts = watts
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, key)})
        self._attr_translation_key = "onwall_lan_watts" if watts else "onwall_lan_relay"
        self._attr_unique_id = f"switcher_cloud_{key}_{self._attr_translation_key}"
        if watts:
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
        else:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["on", "off"]

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.monitor.entities.add(self)
        self.async_on_remove(lambda: self.monitor.entities.discard(self))

    @property
    def available(self):
        sample = self.monitor.samples.get(self.key)
        return sample is not None and self.monitor.hass.loop.time() - sample[0] < _MAX_AGE

    @property
    def native_value(self):
        if not self.available:
            return None
        _, on, power = self.monitor.samples[self.key]
        return power if self.watts else ("on" if on else "off")


@callback
def setup_monitor(hass, entry, add_entities):
    _Monitor(hass, entry, add_entities).setup()
