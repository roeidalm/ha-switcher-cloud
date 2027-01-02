"""Opt-in HA notifications from the public firmware catalog and existing inventory."""

from __future__ import annotations

import asyncio
import time
from collections import Counter

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .const import CONF_FIRMWARE_ALERTS, DOMAIN
from .devices import PRODUCTS
from .firmware import CATALOG, is_newer
from .firmware_fleet import _inventory, review

_INTERVAL = 12 * 3600
_RETRY = 3600


class FirmwareAlerts:
    """One timer and one advisory per account, independent of invitation monitoring."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.co = entry.runtime_data
        self.notification_id = f"{DOMAIN}_updates_{entry.entry_id}"
        self.cancel = None
        self.task = None
        self.enabled = False
        self.checked = None
        self.covered = self.unresolved = self.newer = self.ahead = 0
        self._offers = {}
        self._shown = ()

    @callback
    def setup(self):
        self.entry.async_on_unload(self.stop)
        self.entry.async_on_unload(self.entry.add_update_listener(self.updated))
        self.entry.async_on_unload(self.co.async_add_listener(self.reconcile))
        self.sync()

    async def updated(self, _hass, _entry):
        self.sync()

    @callback
    def sync(self):
        requested = self.entry.options.get(CONF_FIRMWARE_ALERTS) is True
        if requested == self.enabled:
            return
        if requested:
            self.enabled = True
            # The initial account inventory must be loaded before review().
            self.cancel = async_call_later(self.hass, 5, self.tick)
        else:
            self.stop()

    @callback
    def stop(self):
        self.enabled = False
        if self.cancel:
            self.cancel()
            self.cancel = None
        if self.task:
            self.task.cancel()
            self.task = None
        self.checked = None
        self.covered = self.unresolved = self.newer = self.ahead = 0
        self._offers.clear()
        self._render()

    @callback
    def tick(self, _now):
        self.cancel = None
        if not self.enabled or self.task or self.hass.is_stopping:
            return
        self.task = self.entry.async_create_background_task(
            self.hass, self.check(), "switcher_cloud_firmware_alerts", eager_start=False,
        )

    def _valid(self):
        uid = self.co.client.uid
        return (
            self.enabled and self.entry.options.get(CONF_FIRMWARE_ALERTS) is True
            and not self.hass.is_stopping and self.entry.state is ConfigEntryState.LOADED
            and self.entry.runtime_data is self.co and not self.co._stopped
            and not self.co.client.auth_error and type(uid) is int and uid > 0
            and self.entry.unique_id == f"switcher_{uid}"
            and self.co.last_update_success and self.co.lan.cloud_available
        )

    async def check(self):
        """Perform one bounded public review. No device read, download or install."""
        delay = _RETRY
        try:
            if not self._valid():
                return
            result = await review(self.hass, self.entry.entry_id, True)
            if not self._valid() or self.task is not asyncio.current_task():
                return
            rows = [d for d in result["devices"] if d["device_type"] in CATALOG]
            current = _inventory(self.co)
            self.checked = int(time.time())
            self.covered = len(rows)
            self.ahead = sum(
                d["review"] == "no_newer_listed" and is_newer(d["installed"], d["primary"])
                for d in rows
            )
            self.unresolved = sum(
                d["review"] not in ("newer_listed", "no_newer_listed") for d in rows
            )
            # Ignore missing, malformed or differing catalog slots, even if one is newer.
            self._offers = {
                d["did"]: (current[d["did"]][:4], d["primary"]) for d in rows
                if d["review"] == "newer_listed"
            }
            self._render()
            if not self.unresolved:
                delay = _INTERVAL
        except (HomeAssistantError, OSError):
            # An inventory change during a request cancels the entire comparison.
            self.reconcile()
        finally:
            if self.task is asyncio.current_task():
                self.task = None
                if self.enabled and not self.hass.is_stopping:
                    self.cancel = async_call_later(self.hass, delay, self.tick)

    @callback
    def reconcile(self):
        """Withdraw a notice promptly on access loss or installed version change."""
        if not self._offers:
            return
        try:
            current = _inventory(self.co) if self._valid() else {}
        except HomeAssistantError:
            current = {}
        self._offers = {
            did: offer for did, offer in self._offers.items()
            if current.get(did, ())[:4] == offer[0]
        }
        self._render()

    @callback
    def _render(self):
        self.newer = len(self._offers)
        groups = Counter(
            (PRODUCTS[identity[0]], identity[3], latest)
            for identity, latest in self._offers.values()
        )
        shown = tuple(sorted(groups.items()))
        if shown == self._shown:
            return
        self._shown = shown
        if not shown:
            persistent_notification.async_dismiss(self.hass, self.notification_id)
            return
        # Only fixed model names, counts and validated numeric version strings.
        hebrew = self.hass.config.language in ("he", "iw")
        message = "\n".join(
            f"- {model} × {count} · `{installed}` → `{latest}`"
            for (model, installed, latest), count in shown
        )
        if hebrew:
            title = "Switcher · זמינה גרסת קושחה חדשה"
            note = "לפי הקטלוג הציבורי של היצרן. יש לוודא התאמה לדגם. לא בוצעה התקנה."
        else:
            title = "Switcher firmware update available"
            note = "The public catalog lists a newer version. Verify compatibility. No installation occurred."
        persistent_notification.async_create(
            self.hass, f"{message}\n\n{note}", title, self.notification_id,
        )
