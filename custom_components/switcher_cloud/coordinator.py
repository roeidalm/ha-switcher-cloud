"""DataUpdateCoordinator for Switcher Cloud."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any, NoReturn

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient, SwitcherConnectionError
from .const import CONF_ACCOUNT, CONF_PASSWORD, DEFAULT_SCAN_INTERVAL, DOMAIN
from .devices import (
    AUTO_SHUTDOWN_WRITABLE,
    CURTAIN_LINE,
    LIGHT_LINE,
    Family,
    auto_shutdown_valid,
    body_auto_shutdown,
    body_bath_heater,
    body_light_toggle,
    body_onwall,
    body_plug,
    body_plug_auto_shutdown,
    body_plug_single,
    body_switch,
)
from .inbox import Inbox
from .lan import LanRouter

_LOGGER = logging.getLogger(__name__)

CONFIRM_INTERVAL = 0.4     # s between confirm polls while the device is about to change.
                           # Measured on the On Wall: the server acks a command in ~0.4 s
                           # (0x0201 push), but its status still shows the old state for
                           # up to ~2 s after, and no second push comes when it changes.
                           # Waiting 2 s per poll made a toggle take ~2.6 s; polling at
                           # 0.4 s catches the change within one interval of it happening.
CONFIRM_FAST_FOR = 8.0     # s of fast polling; after that, CONFIRM_SLOW_INTERVAL
CONFIRM_SLOW_INTERVAL = 2.0
POWER_WAIT = 8.0           # s of fast polling after a confirmed switch-on for the first
                           # power reading (On Wall: it lands ~3.5 s after the confirm)
CONFIRM_TIMEOUT = 30.0     # s before giving up and letting the regular poll catch up
PUSH_SETTLE = 2.25         # Allow for the ~2 s cloud snapshot lag after a device ack
RESET_AFTER_FAILURES = 3   # consecutive failed polls before a hard client reset
LOGIN_ISSUE_AFTER = 300    # s of refused logins before a Repairs entry says so
ACTIVE_SCAN_INTERVAL = 15  # s while any boiler is on: catches the self-off promptly and
                           # re-syncs the countdown seed (the cloud updates it rarely)

type SwitcherCloudConfigEntry = ConfigEntry["SwitcherCloudCoordinator"]


def _timer_confirmed(before: dict | None, current: dict, seconds: int, started: float) -> bool:
    """Look for a fresh countdown, not just an already-on relay or its old timer."""
    remaining = current.get("remaining")
    # The command can take time to arrive and the cloud can repeat its first
    # sample. Allow elapsed time and the same 3 s skew as the local clock.
    window = int(time.monotonic() - started) + 3
    if type(remaining) is not int or not max(1, seconds - window) <= remaining <= seconds:
        return False
    if before is None:
        return True  # Already confirmed, still checking the timer during the power wait.
    previous = before.get("remaining")
    if not before.get("on") or previous is None or not 0 <= previous - remaining <= window:
        return True
    # An existing countdown could have reached this value by itself. Only
    # accept that overlap if the run restarted or delay mode just activated.
    elapsed, old_elapsed = current.get("secs_on"), before.get("secs_on")
    return (
        before.get("isdelay") == 0 and current.get("isdelay") == 1
        or elapsed is not None and old_elapsed is not None and 0 <= elapsed < old_elapsed
    )


class SwitcherCloudCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the cloud for device list + WorkStatus; pushes trigger refreshes.

    Data: {did_str: state dict from SwitcherClient.device_state + device_pwd}
    """

    config_entry: SwitcherCloudConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SwitcherCloudConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} coordinator",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = SwitcherClient(entry.data[CONF_ACCOUNT], entry.data[CONF_PASSWORD])
        self.inbox = Inbox(hass, entry, self.client)
        self.lan = LanRouter(self)
        self.firmware_catalog: dict[str, tuple[str, float]] = {}
        self._command_locks: dict[str, asyncio.Lock] = {}
        # did -> event set by any 0x0103 push while a confirm loop waits on it
        self._push_events: dict[str, asyncio.Event] = {}
        self._failures = 0
        # First observed (remaining seconds, monotonic time) of a confirmed
        # timed run. Allows clocks to accept extensions without guessing.
        self.run_hint: dict[str, tuple[int, float]] = {}
        # Only the command holding the per-device lock can claim a matching
        # switch transition. Its context may come from a different HA entity.
        self.command_context: dict[str, tuple[Context, float, int, bool]] = {}
        # Latest requested target per line, kept separate from reported state.
        self.pending: dict[tuple[str, int], bool] = {}
        self._pending_commands: dict[tuple[str, int], object] = {}
        self._poll_future: asyncio.Future[dict[str, dict[str, Any]]] | None = None
        self._push_dirty = False
        self._stopped = False
        self._refresh_debounce_task: asyncio.Task | None = None
        self._realtime_started = False

    # -- realtime (push) channel, aux-cloud style ---------------------------------
    @callback
    def start_realtime(self) -> None:
        """Start the persistent connection listener after platforms are set up."""
        if self._realtime_started:
            return
        self._realtime_started = True
        loop = self.hass.loop
        self.client.start_listener(
            on_push=lambda push: loop.call_soon_threadsafe(self._handle_push, push),
            on_reconnect=lambda: loop.call_soon_threadsafe(self._handle_reconnect),
        )

    @callback
    def stop_realtime(self) -> None:
        self._stopped = True
        self.inbox.close()
        self._realtime_started = False
        for event in self._push_events.values():
            event.set()
        if self._refresh_debounce_task:
            self._refresh_debounce_task.cancel()
            self._refresh_debounce_task = None
        self.client.stop_listener()

    @callback
    def _handle_reconnect(self) -> None:
        _LOGGER.debug("switcher connection re-established")
        self._schedule_push_debounced_refresh()

    @callback
    def _handle_push(self, push: dict) -> None:
        """0x0103 push from the server (device ack / status relay)."""
        if self._stopped:
            return
        _LOGGER.debug("Received Switcher push for command %s", push.get("cmd"))
        if push.get("cmd") == 0x1402:
            self.inbox.push(push["unread"])
            self.hass.bus.async_fire(
                f"{DOMAIN}_inbox_changed",
                {"config_entry_id": self.config_entry.entry_id, "unread": push["unread"]},
            )
            return
        # the push body carries no DID, so wake every waiting confirm loop;
        # each one polls and checks its own device
        for ev in self._push_events.values():
            ev.set()
        self._schedule_push_debounced_refresh()

    @callback
    def _schedule_push_debounced_refresh(self) -> None:
        """Collapse bursts but retain pushes received during a refresh."""
        if self._stopped:
            return
        self._push_dirty = True
        if self._refresh_debounce_task and not self._refresh_debounce_task.done():
            return
        self._refresh_debounce_task = self.config_entry.async_create_task(
            self.hass, self._push_debounced_refresh(), "switcher_cloud_push_refresh")

    async def _push_debounced_refresh(self) -> None:
        while self._push_dirty and not self._stopped:
            await asyncio.sleep(PUSH_SETTLE)
            self._push_dirty = False
            await self.async_refresh()

    async def _poll(self) -> dict[str, dict[str, Any]]:
        """Share the account-wide read across pushes, confirms and scheduled polls."""
        if self._stopped:
            raise SwitcherApiError("client is stopped")
        if self._poll_future is None or self._poll_future.done():
            if self.lan.bindings:
                self._poll_future = self.hass.async_create_task(self._poll_both())
            else:
                self.lan.account = None
                self.lan.cloud_available = True
                self._poll_future = self.hass.async_add_executor_job(self.client.poll)
        data = await asyncio.shield(self._poll_future)
        if self._stopped:
            raise SwitcherApiError("client is stopped")
        for did in (self.data or {}).keys() - data.keys():
            self.run_hint.pop(did, None)
            self.command_context.pop(did, None)
        return data

    async def _poll_both(self) -> dict[str, dict[str, Any]]:
        account = await self.hass.async_add_executor_job(self.client.poll)
        if self._stopped:
            raise SwitcherApiError("client is stopped")
        return await self.lan.refresh(account)

    def require_device(self, did: str, *, curtain: bool = False,
                       allow_restored: bool = False) -> dict[str, Any]:
        """Recheck access after waiting for any previous command on this device."""
        st = (self.data or {}).get(did)
        if (self._stopped or not self.last_update_success or not st
                or not st.get("online", True)
                or (not st.get("device_pwd") and not (allow_restored and self.lan.restored(did, st)))
                or st.get("family", "unknown") == Family.UNKNOWN.value):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_unavailable")
        if curtain and not (
            st["family"] == Family.CURTAIN.value
            or (st["family"] == Family.MIX.value and st.get("line_type") == CURTAIN_LINE)
        ):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_unavailable")
        return st

    # -- commands (confirmed, non-optimistic) ------------------------------------
    def _raise_command_error(self, err: Exception) -> NoReturn:
        if isinstance(err, SwitcherAuthError):
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(translation_domain=DOMAIN,
                                     translation_key="invalid_auth") from err
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="command_failed",
                                 translation_placeholders={"error": str(err)}) from err

    def _control_target(self, row: dict) -> tuple:
        """Snapshot identity and route independently of a mutable account row."""
        fields = (
            "did_int", "family", "line_type", "device_pwd", "dmac", "device_type",
            "line_no", "remote_id", "owner", "_lan_restored", "control_mode",
        )
        binding = self.lan.bindings.get(str(row.get("did_int")))
        return tuple(row.get(field) for field in fields), dict(binding) if binding else None

    async def async_set_switch(self, did: str, on: bool, gang: int | None = None,
                               run_seconds: int = 0, context: Context | None = None) -> None:
        """Send on/off for the device's family, then poll until the device
        reports the new state. Pending targets are diagnostic attributes only.
        `gang` selects a line on multi-gang wall switches (0/None = all).
        `run_seconds` > 0 = timed run (boost): the device turns itself off after
        that many seconds (S216/bath heater isdelay/delayTime; plug isdelay).
        `context` is the HA context of the calling service, see command_context."""
        target = self._control_target(self.require_device(did, allow_restored=True))
        key = (did, gang or 0)
        self._pending_commands[key] = token = object()
        self.pending[key] = on
        self.async_update_listeners()
        try:
            async with self._command_locks.setdefault(did, asyncio.Lock()):
                if target != self._control_target(self.require_device(did, allow_restored=True)):
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="stale")
                if context is not None:
                    self.command_context[did] = (context, time.monotonic(), key[1], on)
                try:
                    await self._set_switch(did, on, gang, run_seconds)
                finally:
                    self.command_context.pop(did, None)
        finally:
            # A newer command queued behind this one keeps its own pending state.
            if self._pending_commands.get(key) is token:
                del self._pending_commands[key]
                del self.pending[key]
                self.async_update_listeners()

    async def _set_switch(self, did: str, on: bool, gang: int | None, run_seconds: int) -> None:
        st = self.require_device(did, allow_restored=True)
        fam = Family(st.get("family", "unknown"))
        secs = max(0, int(run_seconds)) if on else 0
        if secs and (
            not st.get("timed")
            or fam not in (Family.ON_WALL, Family.BATH_HEATER, Family.PLUG, Family.MIX)
            or (fam in (Family.PLUG, Family.MIX) and st.get("line_type") and not st.get("line_no"))
        ):
            # A line-type-only plug command encodes auto-shutdown, not a timer.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_timed")
        limit = st.get("auto_shutdown_s") or st.get("autoclosing")
        if (
            (st.get("boiler") or fam is Family.BATH_HEATER)
            and type(limit) is int and 0 < limit < secs
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="timer_limit",
                translation_placeholders={"seconds": str(limit)},
            )

        def local_confirm(before: dict, current: dict, started: float) -> bool:
            if current.get("on") is not on:
                return False
            if secs:
                if not _timer_confirmed(before, current, secs, started):
                    return False
                self.run_hint[did] = (current["remaining"], time.monotonic())
            return True

        self.run_hint.pop(did, None)
        if await self.lan.attempt(
            did, st, "power", {"on": on, "seconds": secs}, local_confirm
        ):
            return
        if not st.get("device_pwd"):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="lan_failed")
        pwd_plain = st["device_pwd"]
        pwd = self.client.pwd_block(pwd_plain)
        uid = self.client.uid
        d = st["did_int"]
        single = None
        if fam is Family.ON_WALL:
            body = body_onwall(d, uid, pwd, on, isdelay=secs)
        elif fam is Family.BATH_HEATER:
            body = body_bath_heater(d, uid, pwd, on, delay=secs)
        elif fam in (Family.PLUG, Family.MIX):
            ln, lt = st.get("line_no", 0), st.get("line_type", 0)
            if fam is Family.MIX and lt != LIGHT_LINE:
                raise HomeAssistantError(translation_domain=DOMAIN,
                                         translation_key="device_unavailable")
            if ln == 0 and lt == 0:
                # single-line plug: app uses the key2_50-wrapped body
                body = body_plug_single(d, uid, pwd_plain, on, isdelay=secs)
                single = d
            else:
                body = body_plug(d, uid, pwd, on, ln, lt, isdelay=secs,
                                 autoclosing=st.get("autoclosing") or 0)
        elif fam is Family.SWITCH:
            body = body_switch(d, uid, pwd, gang or 0, on)
        elif fam is Family.LIGHT:
            body = body_light_toggle(d, uid, pwd, on)
        else:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unsupported",
                                     translation_placeholders={"family": fam.value})

        started = time.monotonic()

        def confirmed(current: dict[str, Any]) -> bool:
            if self._gang_state(current, gang) != on:
                return False
            if not secs:
                return True
            if not _timer_confirmed(None if did in self.run_hint else st, current, secs, started):
                return False
            self.run_hint.setdefault(did, (current["remaining"], time.monotonic()))
            return True

        try:
            await self._send_and_confirm(
                did, body, confirmed,
                single_did=single, relation_did=d if fam is Family.MIX else None,
            )
        except (HomeAssistantError, asyncio.CancelledError):
            self.run_hint.pop(did, None)
            raise

    async def async_set_auto_shutdown(self, did: str, seconds: int) -> None:
        """Set the device's auto-shutdown limit.
        S216: parameter 0x0C14 via 0x0E01 (capture-verified).
        V2/Touch/V4/Mini (PLUG family boilers): sub 0x04 on the single-plug path
        (OgeSPlugModel.getAutoTimeCMD, same tail as aioswitcher set_auto_shutdown)."""
        async with self._command_locks.setdefault(did, asyncio.Lock()):
            st = self.require_device(did)
            pwd_plain = st.get("device_pwd") or ""
            fam = Family(st.get("family", "unknown"))
            if fam not in AUTO_SHUTDOWN_WRITABLE or not st.get("boiler"):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_auto_off")
            if not auto_shutdown_valid(fam, seconds):
                raise ServiceValidationError(translation_domain=DOMAIN,
                                             translation_key="auto_off_range")
            if await self.lan.attempt(
                did, st, "shutdown", {"seconds": seconds},
                lambda _old, cur, _at: cur.get("auto_shutdown_s") == seconds,
            ):
                return
            if fam is Family.PLUG:
                body = body_plug_auto_shutdown(st["did_int"], self.client.uid, pwd_plain, seconds)
                job, args = self.client.send_control_single, (st["did_int"], body)
            else:
                body = body_auto_shutdown(st["did_int"], self.client.uid,
                                          self.client.pwd_block(pwd_plain), seconds)
                job, args = self.client.send_write_params, (body,)
            try:
                await self.hass.async_add_executor_job(job, *args)
            except (SwitcherApiError, OSError, TimeoutError) as err:
                self._raise_command_error(err)

    async def async_write_breeze_params(self, did: str, body: bytes) -> None:
        """Write a setting only while the same Breeze is still controllable."""
        before = self.require_device(did)
        async with self._command_locks.setdefault(did, asyncio.Lock()):
            st = self.require_device(did)
            if (st["family"] != Family.AIRCON.value or
                    any(st.get(k) != before.get(k) for k in ("did_int", "device_pwd", "family"))):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_unavailable")
            try:
                await self.hass.async_add_executor_job(
                    self.client.send_write_params, body, st["did_int"]
                )
            except (SwitcherApiError, OSError) as err:
                self._raise_command_error(err)
        await self.async_request_refresh()

    def _check_setup(self, key: str, before: dict, *, shutter=False, cloud=True) -> None:
        st = self.require_device(key, curtain=shutter)
        if st.get("owner") is not True or any(st.get(k) != before.get(k) for k in (
            "did_int", "dmac", "device_type", "line_no", "line_type", "device_pwd",
            "locked", "moving_up", "moving_down", "calibrated", "shutter_mode", "position",
        )):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="stale")
        if cloud and (st.get("control_mode") == "local" or not self.lan.cloud_available
                      or st.get("cloud_online") is False):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="lan_failed")

    async def async_single_setting(self, key, before, body, field, expected) -> None:
        """Write once, then wait for an independent state update."""
        async with self._command_locks.setdefault(key, asyncio.Lock()):
            self._check_setup(key, before, cloud=False)
            if (
                before["device_type"] == "0317"
                and field == "mounting_direction"
                and await self.lan.attempt(
                    key, before, field, {"direction": expected},
                    lambda _old, cur, _at: cur.get(field) == expected,
                )
            ):
                return
            if (
                before["device_type"] == "01A8"
                and field == "autoclosing"
                and await self.lan.attempt(
                    key, before, "plug_auto_off", {"seconds": expected},
                    lambda _old, cur, _at: cur.get("autoclosing") == expected,
                )
            ):
                return
            self._check_setup(key, before)
            await self._send_and_confirm(
                key, body, lambda row: row.get(field) == expected,
                single_did=before["did_int"], single_version=b"\x02\x32",
            )

    async def async_begin_calibration(self, key, before, body) -> None:
        """Do not block a subsequent emergency stop waiting for a full travel cycle."""
        async with self._command_locks.setdefault(key, asyncio.Lock()):
            self._check_setup(key, before, shutter=True)
            await self.hass.async_add_executor_job(
                self.client.send_control, body, before["did_int"]
            )

    async def async_control(self, did: str, body: bytes | None,
                            done: Callable[[dict[str, Any]], bool] | None = None, *,
                            relation_did: int | None = None,
                            local: tuple[str, dict] | None = None,
                            setup_state: dict | None = None) -> None:
        """Generic control (covers, lights): send + confirm via `done(state)`."""
        local_only = body is None and local is not None and done is not None and setup_state is None
        target = self._control_target(self.require_device(did, allow_restored=local_only))
        async with self._command_locks.setdefault(did, asyncio.Lock()):
            st = self.require_device(did, allow_restored=local_only)
            if body is None and (not local_only or not self.lan.restored(did, st)):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="lan_failed")
            if setup_state is not None:
                self._check_setup(did, setup_state, shutter=True)
            # The caller built this command using the pre-lock device row.
            if self._control_target(st) != target:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_unavailable")
            if relation_did is not None and relation_did != st["did_int"]:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="device_unavailable")
            if local is not None and done is not None:
                op, args = local
                def confirmed(previous: dict, current: dict, _started: float) -> bool:
                    if not done(current):
                        return False
                    if op != "position" or current.get("position") == args["position"]:
                        return True
                    return any(
                        previous.get(k) != current.get(k)
                        for k in ("position", "moving_down", "moving_up")
                    )

                if await self.lan.attempt(did, st, op, args, confirmed):
                    return
            elif st.get("control_mode") == "local" or not self.lan.cloud_available:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="lan_failed")
            if body is None:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="lan_failed")
            await self._send_and_confirm(did, body, done, relation_did=relation_did)

    @staticmethod
    def _gang_state(st: dict, gang: int | None) -> bool | None:
        if gang:
            g = st.get("gangs") or ()
            return g[gang] if 0 < gang < len(g) else None
        return st.get("on")

    async def _send_and_confirm(self, did: str, body: bytes,
                                done: Callable[[dict[str, Any]], bool] | None,
                                single_did: int | None = None, *,
                                relation_did: int | None = None,
                                single_version: bytes | None = None) -> None:
        self._push_events[did] = event = asyncio.Event()
        try:
            if single_did is not None:
                await self.hass.async_add_executor_job(
                    (self.client.send_control_single if single_version is None else
                     partial(self.client.send_control_single, version=single_version)), single_did, body)
            elif relation_did is not None:
                await self.hass.async_add_executor_job(self.client.send_control, body, relation_did)
            else:
                await self.hass.async_add_executor_job(self.client.send_control, body)
            await self._confirm(did, event, done)
        except (SwitcherApiError, OSError, TimeoutError) as err:
            self._raise_command_error(err)
        finally:
            self._push_events.pop(did, None)

    async def _confirm(self, did: str, event: asyncio.Event,
                       done: Callable[[dict[str, Any]], bool] | None) -> None:
        # Confirm with a private fetch (does not touch last_update_success or
        # the scheduled poll), publishing once when the requested state shows.
        # The device ack arrives as a 0x0103 push, so wait for that and fall
        # back to a poll every CONFIRM_INTERVAL if it does not come.
        # An account poll already running when send returned may describe
        # the device before this command. Let its existing waiters finish it.
        pre_send_poll = self._poll_future
        start = self.hass.loop.time()
        deadline = start + CONFIRM_TIMEOUT
        power_wait = False
        while not self._stopped and self.hass.loop.time() < deadline:
            fast = self.hass.loop.time() - start < CONFIRM_FAST_FOR
            with contextlib.suppress(TimeoutError):
                delay = CONFIRM_INTERVAL if fast else CONFIRM_SLOW_INTERVAL
                await asyncio.wait_for(event.wait(), min(delay, deadline - self.hass.loop.time()))
            event.clear()
            if pre_send_poll is not None and not pre_send_poll.done():
                continue
            try:
                async with asyncio.timeout_at(deadline):
                    data = await self._poll()
            except SwitcherAuthError:
                raise
            except (SwitcherApiError, OSError, TimeoutError) as err:  # transient; keep trying
                _LOGGER.debug("confirm poll failed: %s", err)
                continue
            if self.data is not data:
                self._apply_scan_interval(data)
                self.async_set_updated_data(data)
            st = self.require_device(did)
            if done is None or done(st):
                # Switched on, but the snapshot that confirmed it was taken before
                # the device measured anything (power 0). The reading follows a few
                # seconds later; keep the fast polls going until it shows rather
                # than leave it to the regular poll. Capped: 0 can also be real,
                # when the boiler's thermostat is open.
                if self.pending.get((did, 0)) is False:
                    return  # Don't delay a queued switch-off for a power reading
                if st.get("on") and st.get("power_raw") == 0 and not power_wait:
                    power_wait = True
                    deadline = min(deadline, self.hass.loop.time() + POWER_WAIT)
                    continue
                if power_wait and st.get("power_raw") == 0:
                    continue
                return
            # A newer status contradicts the earlier zero-power confirmation.
            power_wait = False
        if power_wait and not self._stopped:
            st = self.require_device(did)
            if done is None or done(st):
                return
        raise SwitcherApiError("No confirmation from the device. Check its state before retrying.")

    @callback
    def _login_issue(self, rejected: tuple[int, float] | None) -> None:
        """A Repairs entry while the cloud refuses the login for more than a few
        minutes, so an outage says why instead of only greying the entities out."""
        issue_id = f"login_rejected_{self.config_entry.entry_id}"
        if rejected is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if time.time() - rejected[1] < LOGIN_ISSUE_AFTER:
            return
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.WARNING, translation_key="login_rejected",
            translation_placeholders={
                "errcode": str(rejected[0]),
                "since": time.strftime("%H:%M", time.localtime(rejected[1])),
            })

    # -- scheduled poll ------------------------------------------------------------
    @callback
    def _apply_scan_interval(self, data: dict[str, dict[str, Any]]) -> None:
        active = any(st.get("on") and st.get("timed") for st in data.values())
        self.update_interval = timedelta(
            seconds=ACTIVE_SCAN_INTERVAL if active else DEFAULT_SCAN_INTERVAL)

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            data = await self._poll()
            # Poll fast while a boiler is running so the remaining-time countdown
            # ticks; drop back to the slow interval once everything is off.
            self._apply_scan_interval(data)
            self._failures = 0
            self._login_issue(None)
            return data
        except SwitcherAuthError as err:
            await self.lan.invalidate()
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            self._failures += 1
            rejected = self.client.login_rejected
            if rejected or self.client.auth_error:
                await self.lan.invalidate()
            if rejected:
                # The server is up and answering, it refuses the login. A reset
                # would only cost another refused login; the client backs off
                # on its own and logs in again when the server lets it.
                self._login_issue(rejected)
                raise UpdateFailed(f"Switcher cloud refuses the login (errcode {rejected[0]})") from err
            # Reconnecting is the client's listener's job alone; a reset from
            # here used to close the socket under it and cost another login.
            # A listener thread that died is restarted, and a logged-in session
            # that keeps failing polls (alive on TCP, dead on the server) is
            # dropped so the listener logs in again.
            if self._failures % RESET_AFTER_FAILURES == 0:
                await self.hass.async_add_executor_job(self.client.ensure_listener)
                await self.hass.async_add_executor_job(self.client.drop_session)
            connection_lost = isinstance(err, (OSError, SwitcherConnectionError))
            if (connection_lost and self.lan.bindings and self.lan.account is None
                    and not self._stopped and not self.client.auth_error):
                await self.lan.restore()
            if (
                self.lan.bindings and connection_lost and self.lan.account
                and not self._stopped and not self.client.auth_error
            ):
                # Only previously paired owners can use the in-memory snapshot
                # during an outage. Shared devices need current authorization.
                data = await self.lan.refresh(self.lan.account, offline=True)
                if any(row.get("online") for row in data.values()):
                    self._apply_scan_interval(data)
                    return data
            raise UpdateFailed(str(err)) from err
