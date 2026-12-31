"""Short-lived, explicit owner enrollment for local power during an HA restart."""

from __future__ import annotations

import asyncio
import logging
import re
import time

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .devices import Family, classify, is_timed, is_water_heater, model_code
from .lan_config import valid_config
from .lan_discovery import _mac

_LOGGER = logging.getLogger(__name__)
_TTL = 3600
_RENEW = 300


def lan_store(hass, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.owner_lan.{entry_id}", private=True, atomic_writes=True)


def eligible(config: dict) -> bool:
    """Only support models with a complete independent LAN power path."""
    return (
        valid_config(config)
        and _mac(config["dmac"]) is not None
        and classify(config["model"])[0] in (Family.PLUG, Family.BATH_HEATER)
    )


def _pairings(configs: dict) -> dict:
    return {
        key: cfg["restart_id"]
        for key, cfg in configs.items()
        if isinstance(key, str)
        and re.fullmatch("[1-9][0-9]{0,9}", key)
        and int(key) <= 0xFFFFFFFF
        and isinstance(cfg, dict)
        and cfg.get("mode") == "local"
        and isinstance(cfg.get("restart_id"), str)
        and re.fullmatch("[0-9a-f]{32}", cfg["restart_id"])
        and eligible(cfg)
    }


class OwnerCache:
    """Persist only the entry revision, time and explicitly authorized pairing IDs."""

    def __init__(self, co) -> None:
        self.co = co
        self.lock = asyncio.Lock()
        self.snapshot: dict | None = None
        self.restored_configs: dict = {}

    @property
    def entry(self):
        return self.co.config_entry

    @property
    def store(self):
        return lan_store(self.co.hass, self.entry.entry_id)

    def _authenticated(self, *, require_session: bool) -> bool:
        client = self.co.client
        uid = self.entry.unique_id
        return bool(
            not self.co._stopped
            and uid
            and re.fullmatch("switcher_[1-9][0-9]*", uid)
            and not client.login_rejected
            and not client.auth_error
            and (not client.uid or uid == f"switcher_{client.uid}")
            and (not require_session or (client.uid and client.session_ready()))
        )

    def _fresh(self) -> bool:
        data = self.snapshot
        return bool(
            isinstance(data, dict)
            and data.get("revision") == self.entry.modified_at.isoformat()
            and type(data.get("checked")) is int
            and 0 <= time.time() - data["checked"] < _TTL
            and isinstance(data.get("owners"), dict)
            and self._authenticated(require_session=False)
        )

    async def invalidate(self) -> None:
        async with self.lock:
            self.snapshot = None
            self.restored_configs.clear()
            try:
                await self.store.async_remove()
            except (OSError, HomeAssistantError):
                _LOGGER.warning("Could not remove local owner enrollment")

    async def remember(self, configs: dict, account: dict) -> None:
        """Never renew owner eligibility from a local read or a failed account poll."""
        choices = _pairings(configs)
        if not choices and self.snapshot is None:
            return
        owners = {
            k: ident
            for k, ident in choices.items()
            if (row := account.get(k))
            and row.get("owner") is True
            and row.get("did_int") == int(k)
            and row.get("dmac") == configs[k]["dmac"]
            and model_code(row.get("device_type")) == configs[k]["model"]
            and row.get("family") == classify(configs[k]["model"])[0]
            and not row.get("line_no")
            and not row.get("line_type")
            and row.get("device_pwd")
        }
        if not owners or not self._authenticated(require_session=True):
            await self.invalidate()
            return
        async with self.lock:
            self.restored_configs.clear()
            now = int(time.time())
            if (
                self._fresh()
                and self.snapshot["owners"] == owners
                and now - self.snapshot["checked"] < _RENEW
            ):
                return
            data = {
                "revision": self.entry.modified_at.isoformat(),
                "checked": now,
                "owners": owners,
            }
            try:
                await self.store.async_save(data)
            except (OSError, HomeAssistantError):
                self.snapshot = None
                _LOGGER.warning("Could not save local owner enrollment")
                return
            self.snapshot = data

    def active(self, key: str, row: dict, configs: dict) -> bool:
        return bool(
            row.get("_lan_restored") is True
            and row.get("owner") is True
            and not row.get("device_pwd")
            and key in self.restored_configs
            and configs.get(key) == self.restored_configs[key]
            and self._fresh()
        )

    async def restore(self, configs: dict) -> dict:
        """Derive the inventory from previously authorized bindings only."""
        choices = _pairings(configs)
        if not choices or not self._authenticated(require_session=False):
            return {}
        async with self.lock:
            try:
                self.snapshot = await self.store.async_load()
            except (OSError, ValueError, HomeAssistantError):
                return {}
            if not self._fresh():
                return {}
            rows = {}
            for key, ident in choices.items():
                if self.snapshot["owners"].get(key) != ident:
                    continue
                cfg = configs[key]
                self.restored_configs[key] = dict(cfg)
                code = cfg["model"]
                rows[key] = {
                    "_lan_restored": True,
                    "did": key,
                    "did_int": int(key),
                    "dmac": cfg["dmac"],
                    "device_type": code,
                    "family": classify(code)[0].value,
                    "line_no": 0,
                    "line_type": 0,
                    "owner": True,
                    "boiler": is_water_heater(code),
                    "timed": is_timed(code),
                    "online": False,
                    "cloud_online": False,
                    "control_mode": "local",
                }
            return rows
