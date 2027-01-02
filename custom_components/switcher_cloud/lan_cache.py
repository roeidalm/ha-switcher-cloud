"""Short-lived, explicit owner enrollment for local controls during an HA restart."""

from __future__ import annotations

import asyncio
import logging
import re
import time

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .devices import (
    LIGHT_LINE,
    PANEL_LINES,
    Family,
    classify,
    classify_line,
    is_timed,
    is_water_heater,
    model_code,
    product_name,
)
from .lan_config import valid_config
from .lan_discovery import _mac

_LOGGER = logging.getLogger(__name__)
_TTL = 3600
_RENEW = 300


def lan_store(hass, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.owner_lan.{entry_id}", private=True, atomic_writes=True)


def eligible(config: dict) -> bool:
    """Only support models with a local state and basic control path."""
    return (
        valid_config(config)
        and _mac(config["dmac"]) is not None
        and classify(config["model"])[0] in (
            Family.PLUG, Family.BATH_HEATER, Family.CURTAIN, Family.MIX, Family.AIRCON,
        )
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


def _remote(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[A-Za-z0-9]{1,8}", value) is not None


def _enroll(did: str, cfg: dict, ident: str, account: dict) -> dict:
    """Save only exact cloud-confirmed owner circuits. Exclude ambiguous panels."""
    code = cfg["model"]
    entries = {}
    for key, row in account.items():
        if row.get("did_int") != int(did) and key != did and not key.startswith(did + "_L"):
            continue
        line, kind = row.get("line_no", 0), row.get("line_type", 0)
        if type(line) is not int or type(kind) is not int:
            return {}
        family = classify_line(code, line, kind)[0]
        if (
            row.get("owner") is not True or row.get("did_int") != int(did)
            or row.get("dmac") != cfg["dmac"] or model_code(row.get("device_type")) != code
            or row.get("family") != family or family is Family.UNKNOWN
            or not row.get("device_pwd") or (family is not Family.MIX and (line or kind))
            or key != (f"{did}_L{line}" if line else did)
        ):
            return {}
        if family is Family.AIRCON:
            if not _remote(row.get("remote_id")):
                return {}
            entries[key] = {"pair": ident, "remote": row["remote_id"]}
        else:
            entries[key] = ident
    return entries


class OwnerCache:
    """Persist the entry revision, time, authorized circuits and Breeze profile numbers."""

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
        owners = {}
        for did, ident in choices.items():
            owners.update(_enroll(did, configs[did], ident, account))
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

    def restart_expiry(self, did: str, configs: dict) -> int | None:
        """Inspect an existing enrollment without extending it or restoring a device."""
        if not self._fresh() or not (pair := _pairings(configs).get(did)):
            return None
        for key, stored in self.snapshot["owners"].items():
            if key == did or key.startswith(f"{did}_L"):
                revision = stored.get("pair") if isinstance(stored, dict) else stored
                if revision == pair:
                    return self.snapshot["checked"] + _TTL
        return None

    def active(self, key: str, row: dict, configs: dict) -> bool:
        return bool(
            row.get("_lan_restored") is True
            and row.get("owner") is True
            and not row.get("device_pwd")
            and self._fresh()
            and key in self.restored_configs
            and configs.get(str(row.get("did_int"))) == self.restored_configs[key]
            and self.snapshot["owners"].get(key) == (
                {"pair": self.restored_configs[key]["restart_id"], "remote": row.get("remote_id")}
                if row.get("family") == Family.AIRCON else self.restored_configs[key]["restart_id"]
            )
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
            self.restored_configs.clear()
            for did, ident in choices.items():
                cfg = configs[did]
                code = cfg["model"]
                family = classify(code)[0]
                # Enumerate only valid keys and require a distinct enrollment
                # for every restored line. A panel grant is never inferred.
                lines = PANEL_LINES.get(code)
                for line, kind in enumerate(lines or (0,), 1 if lines else 0):
                    key = f"{did}_L{line}" if line else did
                    saved = self.snapshot["owners"].get(key)
                    extra = {}
                    if family is Family.AIRCON:
                        if (not isinstance(saved, dict) or saved.get("pair") != ident
                                or not _remote(saved.get("remote"))):
                            continue
                        extra["remote_id"] = saved["remote"]
                    elif saved != ident:
                        continue
                    self.restored_configs[key] = dict(cfg)
                    rows[key] = {
                        "_lan_restored": True,
                        "did": did,
                        "did_int": int(did),
                        "dmac": cfg["dmac"],
                        "device_type": code,
                        "family": family.value,
                        "model": product_name(code, family),
                        "line_no": line,
                        "line_type": kind,
                        "owner": True,
                        "boiler": is_water_heater(code),
                        "timed": is_timed(code) or kind == LIGHT_LINE,
                        "online": False,
                        "cloud_online": False,
                        "control_mode": "local",
                        **extra,
                    }
            return rows
