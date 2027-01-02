"""Per-account invitation storage and an opt-in, time-limited inbox watch."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .account import (
    INBOX_HEADER,
    Invitation,
    Rejected,
    StaleSelection,
    fetch_page,
    parse_rows,
    send_decision,
)
from .api import SwitcherApiError, SwitcherAuthError, SwitcherClient
from .const import CONF_DEVICE_EVENTS, DOMAIN

_LOGGER = logging.getLogger(__name__)
TTL = 7 * 24 * 3600
POLL = 60
MAX_OFFERS = 100
MAX_ALERTS = 100


def inbox_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.inbox.{entry_id}", private=True, atomic_writes=True)


class SavedOnly(StaleSelection):
    """The exact reviewed offer survives only in the cache and needs new consent."""


class RelatedDecision(StaleSelection):
    """A decision on another ID with the same reference needs explicit review."""


@dataclass(frozen=True)
class InboxView:
    offers: list[Invitation]
    remaining: int
    saved: set[str]
    # Local use-until timestamps, bounded by both cache TTL and reported expiry.
    expires: dict[str, int] = field(default_factory=dict)
    # References are hints, not device identifiers. Never merge or answer by reference.
    related: dict[str, list[str]] = field(default_factory=dict)
    recent: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class _Read:
    """Accumulate one read in memory. Expanded pages may repeat earlier rows."""

    attempted_at: int
    categories: dict[str, str] = field(default_factory=dict)
    first_rows: int = 0
    pages: int = 0
    remaining: int = 0

    def summary(self, success: bool, actionable: int) -> dict[str, int | bool]:
        counts = list(self.categories.values())
        other = counts.count("other")
        return {
            "attempted_at": self.attempted_at,
            "success": success,
            "rows": len(counts),
            "shares": len(counts) - other,
            "actionable": actionable,
            "resolved": counts.count("resolved"),
            "expired": counts.count("expired"),
            "other": other,
            "remaining": self.remaining,
            "pages": self.pages,
            "first_rows": self.first_rows,
        }


class Inbox:
    """Serialize reads and decisions, including UI and service requests."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SwitcherClient):
        self.hass = hass
        self.entry = entry
        self.client = client
        self.store = inbox_store(hass, entry.entry_id)
        self.lock = asyncio.Lock()
        self.data: dict[str, Any] = {}
        self._cancel: CALLBACK_TYPE | None = None
        self._closed = False
        self._checked = 0
        self._failed = False
        self._last_read: dict[str, int | bool] = {}
        self._last_push = 0
        self._next_push = 0.0
        self._push_pending = False
        self._save_failed = False
        # Only the current session can deliver alerts. A restart must never
        # replay old messages into HA automations.
        self._pending_alerts: dict[str, dict] = {}

    @property
    def armed(self) -> bool:
        return not self._closed and self.data.get("until", 0) > time.time()

    @property
    def receive_events(self) -> bool:
        return not self._closed and getattr(self.entry, "options", {}).get(CONF_DEVICE_EVENTS) is True

    def _check_account(self, *, cached_only: bool = False) -> None:
        if (
            cached_only
            and not self._closed
            and not self.client.uid
            and self.entry.unique_id == f"switcher_{self.data.get('uid')}"
        ):
            return
        if self._closed or not self.client.uid or self.client.uid != self.data.get("uid"):
            raise StaleSelection
        if self.entry.unique_id and self.entry.unique_id != f"switcher_{self.client.uid}":
            raise StaleSelection

    async def async_load(self) -> None:
        previous = await self.store.async_load()
        # A reconnect can temporarily reset client.uid to zero. Never remove a
        # valid cache due to a transient disconnect during config entry setup.
        uid = self.client.uid
        if self.entry.unique_id and self.entry.unique_id.startswith("switcher_"):
            number = self.entry.unique_id.removeprefix("switcher_")
            if number.isdecimal():
                uid = int(number)
        if previous and previous.get("uid") == uid:
            self.data = previous
            await self._prune()
            # Recover after a crash between saving response bytes and indexing
            # the invitations. Replay only the uncommitted page, never old replies.
            pending = self.data["frames"].get("pending")
            if pending:
                try:
                    await self._index(pending, set(), True)
                except SwitcherApiError:
                    self.data["frames"].pop("pending", None)
                    await self._save()
        else:
            self.data = {"uid": uid, "offers": {}, "blocked": {}, "frames": {}}
            if previous:
                await self.store.async_remove()
        self._schedule(1 if self.armed else POLL)

    @callback
    def close(self) -> None:
        self._closed = True
        if self._cancel:
            self._cancel()
            self._cancel = None

    @callback
    def _schedule(self, delay: float) -> None:
        if not (self.armed or self.receive_events):
            self._push_pending = False
        elif self._push_pending and self._cancel and delay == POLL:
            # Saving an older in-flight page must not postpone a newer signal.
            return
        if self._cancel:
            self._cancel()
            self._cancel = None
        if self._closed:
            return
        if (self.armed or self._push_pending
                or any(self.data.get(k) for k in ("offers", "frames", "blocked", "events"))):
            self._cancel = async_call_later(self.hass, delay, self._tick)

    @callback
    def push(self, unread: int) -> None:
        """Coalesce incoming counters. Fallback polling covers a missing signal."""
        if self._closed or unread <= 0:
            return
        self._last_push = int(time.time())
        now = self.hass.loop.time()
        if (self.armed or self.receive_events) and now >= self._next_push:
            self._next_push = now + 5
            self._push_pending = True
            self._schedule(1)
        elif (self.armed or self.receive_events) and not self._push_pending:
            # Another signal arrived after the previous read, within the burst.
            # Read once more at the end of the debounce interval.
            self._push_pending = True
            self._schedule(max(1, self._next_push - now))
            self._next_push += 5

    async def _tick(self, _now: datetime) -> None:
        self._cancel = None
        signal = self._push_pending
        self._push_pending = False
        if self._closed:
            return
        previously_failed = self._failed
        try:
            async with self.lock:
                if self.armed or (signal and self.receive_events):
                    await self._refresh()
                elif not self._closed:
                    await self._prune()
        except SwitcherAuthError:
            self._failed = True
            if not self._closed:
                self.entry.async_start_reauth(self.hass)
        except (OSError, SwitcherApiError):
            if not previously_failed:
                _LOGGER.warning("Could not check the Switcher invitation inbox")
            self._failed = True
        finally:
            if not self._cancel:
                self._schedule(POLL)

    async def _save(self) -> None:
        # Store can log a write failure without raising. Check the durable
        # copy, retain the in-memory record and retry on the next tick.
        self._save_failed = True
        await self.store.async_save(self.data)
        self._save_failed = (
            await inbox_store(self.hass, self.entry.entry_id).async_load() != self.data
        )
        if self._save_failed:
            _LOGGER.warning("Switcher inbox storage could not be verified")
        elif self._pending_alerts:
            queued, self._pending_alerts = self._pending_alerts, {}
            if self.receive_events:
                try:
                    self._check_account(cached_only=True)
                except StaleSelection:
                    return
                now = time.time()
                for key, alert in queued.items():
                    if self.data.get("events", {}).get(key, 0) > now:
                        self.hass.bus.async_fire(f"{DOMAIN}_device_event", alert)

    async def async_close(self) -> None:
        """Drain any in-flight read before removing or reloading this account."""
        self.close()
        async with self.lock:
            if self._save_failed:
                await self._save()

    async def _prune(self) -> None:
        now = int(time.time())
        dirty = False
        for group in ("offers", "frames", "blocked"):
            records = self.data[group]
            for key, item in list(records.items()):
                if item["until"] <= now:
                    del records[key]
                    dirty = True
        for key, until in list(self.data.get("events", {}).items()):
            if until <= now:
                del self.data["events"][key]
                dirty = True
        for key in list(self.data.get("alert_log", {})):
            if key not in self.data.get("events", {}):
                del self.data["alert_log"][key]
                dirty = True
        if dirty or self._save_failed:
            await self._save()

    async def async_recent_events(self, limit: int = 20) -> dict:
        """Read cached device alerts without checking, acknowledging or pruning mail."""
        from .notifications import EVENTS

        async with self.lock:
            self._check_account(cached_only=True)
            now = time.time()
            seen = self.data.get("events", {})
            rows = []
            for key, item in self.data.get("alert_log", {}).items():
                if (
                    not isinstance(key, str) or not key.isascii() or not key.isdecimal()
                    or not 1 <= len(key) <= 10 or not 1 <= int(key) <= 0xFFFFFFFF
                    or seen.get(key, 0) <= now or not isinstance(item, dict)
                    or type(item.get("kind")) is not int or item["kind"] not in EVENTS
                    or any(
                        type(item.get(k)) is not int or not 0 <= item[k] <= 0xFFFFFFFF
                        for k in ("created", "received")
                    )
                ):
                    continue
                # Return only the explicit allowlist, even when loading a previous store.
                rows.append({
                    "message_id": key, "event": EVENTS[item["kind"]],
                    "created": item["created"], "received": item["received"],
                })
            rows.sort(key=lambda row: (row["created"] or row["received"], int(row["message_id"])),
                      reverse=True)
            return {
                "enabled": self.receive_events, "storage_failed": self._save_failed,
                "events": rows[:limit],
            }

    def status(self) -> dict:
        """No message text, account identifiers, or raw bytes in status."""
        return {
            "armed": self.armed,
            "armed_until": self.data.get("until", 0),
            "last_check": self._checked,
            "last_check_failed": self._failed,
            "last_read": self._last_read.copy(),
            "storage_failed": self._save_failed,
            "last_signal": self._last_push,
            "saved_count": len(self.data["offers"]),
            "captures": {
                name: {k: v for k, v in frame.items() if k != "body"}
                for name, frame in self.data["frames"].items()
            },
        }

    async def async_watch(self, action: str) -> dict:
        async with self.lock:
            await self._prune()
            if self._closed:
                raise StaleSelection
            if action == "start" and not self.armed:
                self._check_account()
                self.data["until"] = int(time.time()) + TTL
                self._next_push = 0.0
                self.data["frames"] = {}
                await self._save()
                self._schedule(1)
            elif action == "stop":
                self.data["until"] = 0
                await self._save()
                self._schedule(POLL)
            return self.status()

    async def _page(self, limit: int, live: set[str], read: _Read) -> int:
        """Keep first replies even if the list shrinks on a subsequent read."""
        self._check_account()
        watching = self.armed
        body = await self.hass.async_add_executor_job(fetch_page, self.client, limit)
        # An already received page remains useful if the socket dropped just
        # after the read. The entry identity must still match the sender.
        if self.client.uid and self.client.uid != self.data["uid"]:
            raise StaleSelection
        now = int(time.time())
        frames = self.data["frames"]
        count, remaining = (
            INBOX_HEADER.unpack_from(body) if len(body) >= INBOX_HEADER.size else (None, None)
        )
        # Save only the inbox response body, never headers or the session.
        frame = {
            "at": now,
            "until": now + TTL,
            "bytes": len(body),
            "count": count,
            "remaining": remaining,
            "body": base64.b64encode(body).decode("ascii"),
        }
        if watching:
            keys = ["first"]
            if count or len(body) > INBOX_HEADER.size:
                keys.append("first_nonempty")
            if any(key not in frames for key in keys) or count:
                for key in keys:
                    frames.setdefault(key, frame)
                # Persist before decoding variable-length rows, even for bad data.
                frames["pending"] = frame
                await self._save()
        try:
            return await self._index(frame, live, watching, read)
        except SwitcherApiError:
            if frames.pop("pending", None) is not None:
                await self._save()
            raise

    async def _index(
        self, frame: dict, live: set[str], watching: bool, read: _Read | None = None
    ) -> int:
        now = frame["at"]
        rows, remaining = parse_rows(base64.b64decode(frame["body"], validate=True))
        if read is not None:
            read.remaining = remaining
            if rows:
                read.pages += 1
        frames = self.data["frames"]
        offers, blocked = self.data["offers"], self.data["blocked"]
        dirty = frames.pop("pending", None) is not None
        for row in rows:
            item = row.offer
            key = str(item.message_id)
            old = offers.get(key)
            expires = row.expires_at or now + TTL
            expired = expires <= time.time()
            if read is not None and read.categories.get(key) not in ("resolved", "expired"):
                if not row.is_share:
                    read.categories[key] = "other"
                elif row.resolved:
                    read.categories[key] = "resolved"
                elif expired:
                    read.categories[key] = "expired"
                else:
                    read.categories[key] = "pending"
            if self.receive_events and read is not None and not expired and not row.is_share:
                from .notifications import EVENTS

                if row.kind in EVENTS and key not in self.data.get("events", {}):
                    seen = self.data.setdefault("events", {})
                    seen[key] = min(expires, now + TTL)
                    log = self.data.setdefault("alert_log", {})
                    log[key] = {"kind": row.kind, "created": item.created, "received": now}
                    while len(log) > MAX_ALERTS:
                        oldest = min(log, key=lambda k: (log[k]["received"], log[k]["created"], int(k)))
                        del log[oldest]
                    while len(seen) > 1024:
                        victim = next(iter(seen))
                        del seen[victim]
                        log.pop(victim, None)
                        self._pending_alerts.pop(victim, None)
                    dirty = True
                    # The reference is not proven to identify a particular device.
                    # Keep message text, UID, and access details off the event bus.
                    self._pending_alerts[key] = {
                        "config_entry_id": self.entry.entry_id, "event": EVENTS[row.kind],
                        "message_id": key, "created": item.created,
                    }
            if not row.actionable or expired:
                if old or (row.is_share and key not in blocked):
                    offers.pop(key, None)
                    blocked[key] = {"until": now + TTL}
                    dirty = True
                if (
                    row.is_share
                    and row.resolved
                    and item.reference
                    and not blocked[key].get("reference")
                ):
                    # Retain only enough metadata to warn about another recent
                    # decision. Never retain an answered invitation's text here.
                    blocked[key]["reference"] = item.reference
                    dirty = True
                live.discard(key)
                continue
            if key in blocked:
                continue
            if old and old["offer"] != asdict(item):
                # Never send a decision for a reused ID or altered message.
                del offers[key]
                blocked[key] = {"until": now + TTL}
                live.discard(key)
                dirty = True
                continue
            live.add(key)
            if old is None:
                offers[key] = {"offer": asdict(item), "until": min(expires, now + TTL)}
                dirty = True
                if watching:
                    # Record the page that actually supplied a new usable offer.
                    frames.setdefault("first_share", frame)
                    self.data["until"] = 0
            elif expires < old["until"]:
                old["until"] = expires
                dirty = True
        if dirty:
            while len(offers) > MAX_OFFERS:
                del offers[next(iter(offers))]
            while len(blocked) > MAX_OFFERS:
                # Resolve overflow without displacing our own recent decisions
                # with an entire page of expired or already-resolved messages.
                victim = next(
                    (k for k, v in blocked.items() if not v.get("local")), next(iter(blocked))
                )
                del blocked[victim]
            await self._save()
            self._schedule(POLL)
        return remaining

    def _view(self, live: set[str], remaining: int) -> InboxView:
        offers = self.data["offers"]
        items = [Invitation(**r["offer"]) for r in offers.values()]
        pending: dict[int, list[str]] = {}
        answered: dict[int, list[str]] = {}
        for item in items:
            if item.reference:
                pending.setdefault(item.reference, []).append(str(item.message_id))
        for key, record in self.data["blocked"].items():
            if ref := record.get("reference"):
                answered.setdefault(ref, []).append(key)
        related, recent = {}, {}
        for item in items:
            key = str(item.message_id)
            related[key] = [mid for mid in pending.get(item.reference, []) if mid != key]
            if item.reference in answered:
                recent[key] = answered[item.reference].copy()
        return InboxView(
            items,
            remaining,
            offers.keys() - live,
            {key: record["until"] for key, record in offers.items()},
            related,
            recent,
        )

    async def _refresh(self) -> InboxView:
        live: set[str] = set()
        read = _Read(int(time.time()))
        success = False
        try:
            self._check_account()
            await self._prune()
            remaining = await self._page(10, live, read)
            read.first_rows = len(read.categories)
            partial_failure = False
            if remaining and not self._closed:
                try:
                    remaining = await self._page(min(100, 10 + remaining), live, read)
                except Rejected:
                    # Retain the first page, but do not report a clean full read.
                    partial_failure = True
            await self._prune()
            success = not partial_failure
            return self._view(live, remaining)
        finally:
            self._failed = not success
            if success:
                self._checked = int(time.time())
            self._last_read = read.summary(success, len(live.intersection(self.data["offers"])))

    async def async_list(self, *, cached_only: bool = False) -> InboxView:
        async with self.lock:
            if cached_only:
                self._check_account(cached_only=True)
                await self._prune()
                return self._view(set(), 0)
            return await self._refresh()

    async def async_respond(
        self,
        key: str,
        *,
        accept: bool,
        selected: Invitation | None = None,
        allow_saved: bool = False,
        reviewed_related: frozenset[str] = frozenset(),
    ) -> None:
        """Act only on an explicit, previously displayed or freshly matched choice."""
        async with self.lock:
            view = await self._refresh()
            match = next((o for o in view.offers if str(o.message_id) == key), None)
            if match is None or (selected is not None and selected != match):
                raise StaleSelection
            self._check_account()
            # A missing row on an incomplete read may have been resolved or
            # replaced on an unseen page. Never offer or use saved consent here.
            if key in view.saved and (view.remaining or self._failed):
                raise StaleSelection
            if reviewed_related != frozenset(view.recent.get(key, [])):
                raise RelatedDecision
            if key in view.saved and not allow_saved:
                if selected == match and view.expires[key] > time.time():
                    raise SavedOnly
                raise StaleSelection
            # Mark pending before sending. Even an ambiguous socket failure
            # must not cause an automatic retry or a second concurrent answer.
            record = self.data["offers"].pop(key)
            self.data["blocked"][key] = {"until": int(time.time()) + TTL, "local": True}
            if match.reference:
                self.data["blocked"][key]["reference"] = match.reference
            await self._save()
            if self._save_failed:
                self.data["offers"][key] = record
                del self.data["blocked"][key]
                raise SwitcherApiError("Could not persist the pending decision")
            uid = self.data["uid"]

            def send() -> None:
                # Account and expiry can change while waiting for the executor.
                if self._closed or self.client.uid != uid or record["until"] <= time.time():
                    raise StaleSelection
                send_decision(self.client, match, accept=accept)

            try:
                self._check_account()
                await self.hass.async_add_executor_job(send)
            except (Rejected, StaleSelection):
                self.data["offers"][key] = record
                del self.data["blocked"][key]
                await self._save()
                raise
