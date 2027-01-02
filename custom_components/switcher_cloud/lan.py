"""Route explicitly paired devices over unicast TCP without replaying writes."""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from aioswitcher.api import SwitcherApi
from aioswitcher.device import DeviceType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from . import lan_api
from .api import SwitcherApiError, SwitcherClient
from .const import DOMAIN
from .devices import Family, model_code
from .lan_cache import OwnerCache
from .lan_config import SL04, valid_config
from .lan_sl04 import SL04Client

if TYPE_CHECKING:
    from .coordinator import SwitcherCloudCoordinator

_LOGGER = logging.getLogger(__name__)
# Protocol parsers can reject truncated fields and unknown enum values. Keep
# third-party exception messages, packet contents and credentials out of logs.
_LAN_ERRORS = (ValueError, RuntimeError, LookupError, OSError, TypeError, struct.error, OverflowError)
READ_TIMEOUT = 4
WRITE_TIMEOUT = 8
VERIFY_DELAYS = (0.25, 0.6, 1.2)
_TIMER_FIELDS = {"autoclosing", "remaining", "secs_on", "isdelay"}
Row = dict[str, Any]
Confirm = Callable[[Row, Row, float], bool]


def _error(key: str = "lan_failed") -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


def _bound(st: Row, cfg: Row) -> bool:
    return (
        valid_config(cfg)
        and cfg["model"] == model_code(st.get("device_type"))
        and cfg["dmac"] == str(st.get("dmac") or "")
        and lan_api.model_for(st) is not None
    )


def _same(st: Row, current: Row) -> bool:
    return all(
        st.get(field) == current.get(field)
        for field in (
            "did_int", "dmac", "family", "device_type", "device_pwd", "owner",
            "line_no", "line_type", "remote_id",
        )
    )


def _connection(st: Row, cfg: Row) -> SwitcherApi | SL04Client:
    model = lan_api.model_for(st)
    if model is SL04:
        return SL04Client(cfg["host"], cfg["device_id"], cfg.get("token"))
    if not isinstance(model, DeviceType):
        raise TypeError("Unsupported Switcher LAN model or line")
    return SwitcherApi(model, cfg["host"], cfg["device_id"], cfg["device_key"], cfg.get("token"))


async def _observe(st: Row, cfg: Row) -> Row:
    async with asyncio.timeout(READ_TIMEOUT), _connection(st, cfg) as api:
        return await lan_api.read(api, st)


def _observed(st: Row, readings: Row) -> Row:
    merged = {**st, **readings, "online": True, "state_source": "lan"}
    if not st.get("cloud_online", True) or st.get("on") != readings.get("on"):
        # A relay reading cannot make unrelated old cloud measurements current.
        for field in (
            "power_raw", "energy_kwh", "remaining", "lasttime", "secs_on", "isdelay", "wifi",
        ):
            if field not in readings:
                merged[field] = None
    return merged


class LanRouter:
    """Serialize all local traffic per physical device, including multiple lines."""

    def __init__(self, coordinator: SwitcherCloudCoordinator) -> None:
        self.co = coordinator
        self._locks: dict[int, asyncio.Lock] = {}
        self._limit = asyncio.Semaphore(4)
        self.account: dict[str, Row] | None = None
        self.cloud_available = True
        self._latest: dict[str, Row] = {}
        self._owners = OwnerCache(coordinator)

    async def invalidate(self) -> None:
        """Forget a prior owner's eligibility on account rejection or unpairing."""
        await self._owners.invalidate()

    async def restore(self) -> None:
        """Try an explicitly enrolled owner inventory only before the first poll."""
        if self.account is not None or self.co.data is not None or self.co._stopped:
            return
        rows = await self._owners.restore(self.bindings)
        if rows and self.account is None and not self.co._stopped:
            self.account = rows
            self.cloud_available = False

    def restart_expiry(self, did: str) -> int | None:
        return self._owners.restart_expiry(did, self.bindings)

    def restored(self, key: str, st: Row) -> bool:
        return not self.cloud_available and self._owners.active(key, st, self.bindings)

    @property
    def bindings(self) -> dict[str, Row]:
        return self.co.config_entry.options.get("lan", {})

    def _lock(self, st: Row) -> asyncio.Lock:
        return self._locks.setdefault(st["did_int"], asyncio.Lock())

    async def schedules(self, key: str, st: Row, data: Mapping[str, Any]) -> dict:
        """Schedule IDs are scoped to an explicitly selected local transport."""
        # The schedule service imports the coordinator, which imports this module.
        from .lan_schedules import manage

        return await manage(self, key, st, data)

    async def rename(self, key: str, row: Row, name: str) -> dict:
        """Send one local rename and verify it against the refreshed owner inventory."""
        st = dict(row)
        model = lan_api.model_for(st)
        binding = self.bindings.get(key)
        # aioswitcher 6.8/6.9 pad names by character count, not UTF-8 byte count.
        # Route multi-byte or single-character names through a byte-counted field.
        if (
            st.get("owner") is not True or key != str(st["did_int"])
            or model is None or model.protocol_type != 1
            or not binding or not _bound(st, binding)
            or not isinstance(name, str) or not name.isprintable()
            or not 1 <= len(name.encode()) <= 32 or name != name.strip()
        ):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="settings_target")
        cfg = dict(binding)

        def check() -> Row:
            current = self.co.require_device(key)
            if (
                not self.cloud_available or not current.get("cloud_online", True)
                or not self._active(key, st, cfg) or not _same(st, current)
            ):
                raise _error()
            return current

        result = {"name": name, "verified": True, "transport": "local"}
        async with self._lock(st):
            if check().get("name") == name:
                return result
            sent = False
            try:
                await _observe(st, cfg)
                check()
                async with asyncio.timeout(WRITE_TIMEOUT), _connection(st, cfg) as api:
                    if check().get("name") != st.get("name"):
                        raise _error()
                    sent = True
                    if name.isascii() and len(name) >= 2:
                        response = await api.set_device_name(name)
                    else:
                        response = await lan_api.s201_extra(api, cfg["device_id"], check, name=name)
                    if getattr(response, "successful", False) is not True:
                        raise RuntimeError("Missing local rename acknowledgement")
            except _LAN_ERRORS:
                raise _error("lan_uncertain" if sent else "lan_failed") from None

        # Polling acquires this device's lock. Release it before refreshing.
        # The ordinary local state reply does not include a verifiable name.
        for delay in VERIFY_DELAYS:
            await asyncio.sleep(delay)
            try:
                check()
                await self.co.async_refresh()
                if check().get("name") == name:
                    return result
            except HomeAssistantError:
                break
        raise _error("lan_uncertain")

    def _active(self, key: str, st: Row, config: Row) -> bool:
        current = (self.account if self.account is not None else self.co.data) or {}
        return (
            not self.co._stopped
            and (not st.get("_lan_restored") or self.restored(key, st))
            and (self.cloud_available or st.get("owner") is True)
            and not self.co.client.login_rejected
            and not self.co.client.auth_error
            and (st.get("owner") is True or self.co.client.session_ready())
            and self.bindings.get(str(st["did_int"])) == config
            and key in current
            and _same(st, current[key])
        )

    async def refresh(
        self, account: dict[str, Row], *, offline: bool = False
    ) -> dict[str, Row]:
        """Overlay readings only on authorized rows. Forget removed rows immediately."""
        self.cloud_available = not offline
        if not offline:
            self.account = account
            await self._owners.remember(self.bindings, account)
        self._latest = {k: v for k, v in self._latest.items() if k in account}
        baseline = self._latest.copy()
        if not self.bindings and not offline:
            return account
        result = dict(account)
        pending: dict[int, list[tuple[str, Row, Row]]] = {}

        async def observe(lines: list[tuple[str, Row, Row]]) -> None:
            for key, st, config in lines:
                # Release the device between circuits so an OFF or STOP can run.
                async with self._limit, self._lock(st):
                    if not self._active(key, st, config):
                        continue
                    try:
                        readings = await _observe(st, config)
                    except OSError:
                        return  # One unreachable host, even on a four-line panel.
                    except _LAN_ERRORS:
                        _LOGGER.debug("Unable to decode a local Switcher reading")
                        continue
                    if self._active(key, st, config):
                        result[key] = _observed(result[key], readings)
                        baseline[key] = self._latest.get(key)

        for key, st in account.items():
            config = self.bindings.get(str(st["did_int"]))
            if not config and not offline:
                continue
            prior_online = not offline and st.get("online", True)
            row = {**st, "cloud_online": prior_online, "online": False, "state_source": "unavailable"}
            result[key] = row
            if not config or not _bound(st, config):
                continue
            row["control_mode"] = config["mode"]
            if config["mode"] == "prefer_local" and prior_online:
                row.update(online=True, state_source="cloud")
            if not offline or st.get("owner") is True:
                pending.setdefault(st["did_int"], []).append((key, dict(st), dict(config)))
        await asyncio.gather(*(observe(lines) for lines in pending.values()))
        if self.co._stopped:
            raise ConnectionError("Integration stopped")
        # A command can finish while a different device is still being read.
        # Merge only its measured fields. Preserve fresh account membership,
        # permissions, firmware and cloud availability for every row.
        for key, readings in self._latest.items():
            if key not in result or baseline.get(key) is readings:
                continue
            row = result[key]
            cfg = self.bindings.get(str(row["did_int"]))
            if (
                cfg and _bound(row, cfg) and self._active(key, row, cfg)
                and _same(row, (self.co.data or {}).get(key, {}))
            ):
                result[key] = _observed(row, readings)
        return result

    async def _check_guest(self, key: str, state: Row) -> None:
        """A paired endpoint does not itself authorize a guest to send commands."""
        if state.get("owner") is True:
            return
        try:
            devices = await self.co.hass.async_add_executor_job(self.co.client.get_devices)
            matches = [d for d in devices if SwitcherClient.state_key(d) == key]
            if len(matches) == 1:
                row = matches[0]
                if (
                    int(row["DID"]) == state["did_int"]
                    and row.get("DMAC") == state.get("dmac")
                    and row.get("DeviceType") == state.get("device_type")
                    and int(row.get("LineNo") or 0) == state.get("line_no", 0)
                    and int(row.get("LineType") or 0) == state.get("line_type", 0)
                    and str(row.get("UserType")) == "2"
                ):
                    return
        except (SwitcherApiError, OSError, TypeError, ValueError, LookupError, AttributeError):
            _LOGGER.debug("Unable to refresh Switcher guest permissions")
        raise _error()

    async def attempt(
        self, key: str, st: Row, op: str, args: Row, confirm: Confirm,
    ) -> bool:
        """Return False only if cloud routing is safe and explicitly allowed."""
        if st.get("_lan_restored") and (
            op not in ("power", "position", "stop", "lock", "breeze")
            or not self.restored(key, st)
        ):
            raise _error()
        cfg = self.bindings.get(str(st["did_int"]))
        if cfg is None:
            if not self.cloud_available or st.get("cloud_online") is False or st.get("control_mode"):
                raise _error()
            return False
        if not _bound(st, cfg):
            raise _error()
        # Retain the reviewed binding and identity even if a later refresh or
        # options update mutates one of the dictionaries while we wait.
        st, cfg = dict(st), dict(cfg)
        async with self._lock(st):
            def check() -> None:
                if not self._active(key, st, cfg):
                    raise _error()

            def fallback() -> bool:
                check()
                if (
                    cfg["mode"] != "prefer_local"
                    or not self.cloud_available
                    or not st.get("cloud_online", st.get("online"))
                ):
                    raise _error()
                return False

            check()
            await self._check_guest(key, st)
            check()
            if not lan_api.can_write(st, op, args):
                return fallback()
            try:
                fresh = await _observe(st, cfg)
                before = _observed(st, fresh)
            except OSError:
                return fallback()
            except _LAN_ERRORS:
                raise _error() from None
            check()
            panel_timer = op == "light_auto_off" or (
                st["family"] == Family.MIX and op == "power" and args.get("seconds")
            )
            if panel_timer:
                if not _TIMER_FIELDS <= fresh.keys():
                    return fallback()
                if op == "light_auto_off" and fresh["autoclosing"] != st.get("autoclosing"):
                    self._publish(key, before, fresh)
                    raise _error()
            if op == "power" and args.get("on") and args.get("seconds"):
                limit = fresh.get("auto_shutdown_s") or fresh.get("autoclosing")
                if type(limit) is int and 0 < limit < args["seconds"]:
                    self._publish(key, before, fresh)
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="timer_limit",
                        translation_placeholders={"seconds": str(limit)},
                    )
            if op == "mounting_direction":
                if "mounting_direction" not in fresh:
                    return fallback()
                if fresh["mounting_direction"] != st.get("mounting_direction"):
                    self._publish(key, before, fresh)
                    raise _error()
            if op == "breeze" and any(
                before.get(k) != st.get(k)
                for k in ("on", "mode", "fan", "target_temp", "swing", "remote_id")
            ):
                # IR commands encode multiple settings, sometimes even a power toggle.
                self._publish(key, before, fresh)
                raise _error()
            started = time.monotonic()
            attempted = False
            try:
                async with asyncio.timeout(WRITE_TIMEOUT), _connection(st, cfg) as api:
                    check()
                    attempted = True
                    if op == "mounting_direction":
                        await lan_api.set_direction(api, before, cfg["device_id"], args, check)
                    elif panel_timer:
                        await lan_api.set_light_timer(api, before, op, args, check)
                    else:
                        await lan_api.write(api, before, op, args)
            except OSError:
                if not attempted:
                    return fallback()
                raise _error("lan_uncertain") from None
            except _LAN_ERRORS:
                raise _error("lan_uncertain" if attempted else "lan_failed") from None
            # A positive acknowledgement is not a state confirmation. Only read
            # after this point, even if verification or disconnect times out.
            for delay in VERIFY_DELAYS:
                await asyncio.sleep(delay)
                check()
                try:
                    fresh = await _observe(st, cfg)
                    current = _observed(st, fresh)
                except _LAN_ERRORS:
                    _LOGGER.debug("Local verification read failed")
                    continue
                check()
                if op == "mounting_direction" and "mounting_direction" not in fresh:
                    continue
                if panel_timer and (
                    not _TIMER_FIELDS <= fresh.keys()
                    or (op == "power" and fresh["isdelay"] != 1)
                ):
                    continue
                matched = confirm(before, current, started)
                self._publish(key, current, fresh)
                if matched:
                    return True
            raise _error("lan_uncertain")

    def _publish(self, key: str, state: Row, readings: Row) -> None:
        self._latest[key] = dict(readings)
        data = {**self.co.data, key: state}
        if self.account is not None:
            data = {k: v for k, v in data.items() if k in self.account}
        self.co._apply_scan_interval(data)
        self.co.async_set_updated_data(data)
