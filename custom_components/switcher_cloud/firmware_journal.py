"""Opt-in installed-version history based solely on existing inventory updates."""

from __future__ import annotations

import asyncio
import hashlib
import time

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .devices import PRODUCTS, model_code
from .firmware import _parts, display_version
from .management import coordinator_for

_MAX_CHANGES = 100


def _limit(value):
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not 1 <= value <= _MAX_CHANGES:
        raise vol.Invalid("Expected 1 to 100 records")
    return value


_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): vol.All(str, vol.Length(min=1)),
        vol.Optional("action", default="list"): vol.In(["list", "start", "stop"]),
        vol.Optional("confirm", default=False): bool,
        vol.Optional("limit", default=20): _limit,
    }
)


def journal_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.firmware.{entry_id}", private=True, atomic_writes=True)


def _digest(*parts) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def _snapshot(co) -> dict | None:
    """Group by HA device. Reject stale accounts, synthetic LAN rows and conflicts."""
    uid = co.client.uid
    entry = co.config_entry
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
        return None
    registry = dr.async_get(co.hass)
    devices = {}
    for row in co.data.values():
        if not isinstance(row, dict):
            return None
        code = model_code(row.get("device_type"))
        did = row.get("did_int")
        if (
            code not in PRODUCTS
            or type(did) is not int
            or not 0 < did <= 0xFFFFFFFF
            or row.get("_lan_restored")
        ):
            continue
        device = registry.async_get_device(identifiers={(DOMAIN, str(did))})
        if not device or entry.entry_id not in device.config_entries:
            continue
        identity = _digest(entry.entry_id, did, row.get("dmac"), code, row.get("owner"))
        observed = (identity, code, display_version(row.get("firmware")))
        if devices.setdefault(device.id, observed) != observed:
            return None
    return devices


def _valid_version(value) -> bool:
    return isinstance(value, str) and display_version(value) == value


def _valid_time(value) -> bool:
    return type(value) is int and 0 < value < 10**11


def _change(device_id, code, previous, current, observed_at):
    """Rebuild an allowlisted event for both storage reads and new observations."""
    return {
        "device_id": device_id,
        "device_type": code,
        "previous": previous,
        "current": current,
        "observed_at": observed_at,
        "direction": "higher" if _parts(current) > _parts(previous) else "lower",
    }


def _reconcile(saved, snapshot, account):
    now = int(time.time())
    baseline, changes, added = {}, [], []
    old = saved.get("baseline", {})
    for device_id, (identity, code, current) in snapshot.items():
        previous = old.get(device_id)
        if (
            isinstance(previous, dict)
            and previous.get("identity") == identity
            and _valid_version(version := previous.get("version"))
            and _valid_time(observed := previous.get("observed_at"))
        ):
            if not current or _parts(current) == _parts(version):
                current = version
            else:
                added.append(_change(device_id, code, version, current, now))
                observed = now
        else:
            observed = now
        if current:
            baseline[device_id] = {
                "identity": identity,
                "device_type": code,
                "version": current,
                "observed_at": observed,
            }
    for item in saved.get("changes", [])[-_MAX_CHANGES:]:
        if not isinstance(item, dict):
            continue
        device_id = item.get("device_id")
        if (
            isinstance(device_id, str)
            and device_id in baseline
            and isinstance(prior := old.get(device_id), dict)
            and prior.get("identity") == baseline[device_id]["identity"]
            and _valid_version(previous := item.get("previous"))
            and _valid_version(current := item.get("current"))
            and _parts(previous) != _parts(current)
            and _valid_time(observed := item.get("observed_at"))
        ):
            changes.append(
                _change(device_id, baseline[device_id]["device_type"], previous, current, observed)
            )
    return {
        "account": account,
        "baseline": baseline,
        "changes": (changes + added)[-_MAX_CHANGES:],
    }, added


class _Journal:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.co = entry.runtime_data
        self.account = _digest(entry.entry_id, entry.unique_id)
        self.store = journal_store(hass, entry.entry_id)
        self.lock = asyncio.Lock()
        self.saved = None
        self.last_snapshot = None
        self.failed = False
        self.unsubscribe = None

    @callback
    def listen(self):
        if not self.unsubscribe and not self.co._stopped:
            self.unsubscribe = self.co.async_add_listener(self.updated)

    @callback
    def close(self):
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None

    @callback
    def updated(self):
        if self.saved is not None and not self.co._stopped:
            self.entry.async_create_task(
                self.hass, self.observe(), "switcher_cloud_firmware_history"
            )

    async def observe(self):
        async with self.lock:
            if self.saved is not None:
                try:
                    await self.refresh()
                except ServiceValidationError:
                    # A failed cloud poll or ambiguous panel is not a storage error.
                    return
                except (OSError, HomeAssistantError):
                    self.failed = True

    def snapshot(self):
        current = _snapshot(self.co)
        if current is None or self.account != _digest(self.entry.entry_id, self.entry.unique_id):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
        return current

    async def refresh(self):
        snapshot = self.snapshot()
        if snapshot == self.last_snapshot and not self.failed:
            return
        restored = self.last_snapshot is None
        updated, added = _reconcile(self.saved or {}, snapshot, self.account)
        if self.saved != updated or self.failed:
            await self.store.async_save(updated)
            if await journal_store(self.hass, self.entry.entry_id).async_load() != updated:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="firmware_storage"
                )
            self.saved = updated
            # If the account changes during the write, require a fresh
            # comparison against the committed data before returning history.
            self.last_snapshot = None
            self.failed = False
            if self.snapshot() != snapshot:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
        # The first valid snapshot on startup or after opting in is silent.
        self.last_snapshot = snapshot
        if not restored:
            for item in added:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_firmware_changed", {"config_entry_id": self.entry.entry_id, **item}
                )

    async def run(self, action, limit):
        async with self.lock:
            if self.co._stopped:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
            if action == "stop":
                await self.store.async_remove()
                self.close()
                self.saved = None
                self.last_snapshot = None
                self.failed = False
            elif self.saved is not None or action == "start":
                try:
                    await self.refresh()
                finally:
                    if self.saved is not None:
                        self.listen()
            if self.failed:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="firmware_storage"
                )
            devices = [
                {
                    "device_id": key,
                    "device_type": row["device_type"],
                    "version": row["version"],
                    "observed_at": row["observed_at"],
                }
                for key, row in (self.saved or {}).get("baseline", {}).items()
            ]
            return {
                "enabled": self.saved is not None,
                "devices": devices,
                "changes": [dict(x) for x in (self.saved or {}).get("changes", [])[-limit:][::-1]],
            }


async def async_setup_journal(hass, entry):
    """Reconcile restored versions silently. No startup queries or replayed events."""
    journal = entry.runtime_data.firmware_journal = _Journal(hass, entry)
    entry.async_on_unload(journal.close)
    try:
        saved = await journal.store.async_load()
    except (OSError, HomeAssistantError):
        journal.failed = True
        return
    if saved is None:
        return
    if (
        not isinstance(saved, dict)
        or saved.get("account") != journal.account
        or not isinstance(saved.get("changes"), list)
        or not isinstance(saved.get("baseline"), dict)
    ):
        journal.failed = True
        return
    journal.saved = saved
    await journal.observe()
    journal.listen()


@callback
def register_journal(hass: HomeAssistant):
    async def handle(call: ServiceCall):
        data = call.data
        if data["action"] != "list" and not data["confirm"]:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="firmware_confirm"
            )
        co = coordinator_for(hass, data["config_entry_id"])
        try:
            return await co.firmware_journal.run(data["action"], data["limit"])
        except OSError as exc:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="firmware_storage"
            ) from exc

    async_register_admin_service(
        hass, DOMAIN, "firmware_history", handle, _SCHEMA, SupportsResponse.ONLY
    )
