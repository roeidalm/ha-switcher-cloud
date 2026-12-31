"""Per-account invitation storage and an opt-in, time-limited inbox watch."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict, dataclass
from datetime import datetime
import logging
import time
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
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
TTL = 7 * 24 * 3600
POLL = 60
MAX_OFFERS = 100


def inbox_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.inbox.{entry_id}", private=True, atomic_writes=True)


@dataclass(frozen=True)
class InboxView:
    offers: list[Invitation]
    remaining: int
    saved: set[str]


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
        self._last_push = 0
        self._save_failed = False

    @property
    def armed(self) -> bool:
        return not self._closed and self.data.get("until", 0) > time.time()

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
    def _schedule(self, delay: int) -> None:
        if self._cancel:
            self._cancel()
            self._cancel = None
        if self._closed:
            return
        if self.armed or any(self.data.get(k) for k in ("offers", "frames", "blocked")):
            self._cancel = async_call_later(self.hass, delay, self._tick)

    @callback
    def push(self, unread: int) -> None:
        """Coalesce incoming counters. Fallback polling covers a missing signal."""
        now = int(time.time())
        if self.armed and unread > 0 and now - self._last_push >= 5:
            self._last_push = now
            self._schedule(1)

    async def _tick(self, _now: datetime) -> None:
        self._cancel = None
        if self._closed:
            return
        try:
            async with self.lock:
                await self._prune()
                if self.armed:
                    await self._refresh()
        except SwitcherAuthError:
            self._failed = True
            if not self._closed:
                self.entry.async_start_reauth(self.hass)
        except (OSError, SwitcherApiError):
            if not self._failed:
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
        if dirty or self._save_failed:
            await self._save()

    def status(self) -> dict:
        """No message text, account identifiers, or raw bytes in status."""
        return {
            "armed": self.armed,
            "armed_until": self.data.get("until", 0),
            "last_check": self._checked,
            "last_check_failed": self._failed,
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
                self._checked = self._last_push = 0
                self._failed = False
                self.data["frames"] = {}
                await self._save()
                self._schedule(1)
            elif action == "stop":
                self.data["until"] = 0
                await self._save()
                self._schedule(POLL)
            return self.status()

    async def _page(self, limit: int, live: set[str]) -> int:
        """Keep first replies even if the list shrinks on a subsequent read."""
        self._check_account()
        watching = self.armed
        body = await self.hass.async_add_executor_job(fetch_page, self.client, limit)
        # An already received page remains useful if the socket dropped just
        # after the read. The entry identity must still match the sender.
        if self.client.uid and self.client.uid != self.data["uid"]:
            raise StaleSelection
        now = int(time.time())
        self._checked = now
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
            return await self._index(frame, live, watching)
        except SwitcherApiError:
            if frames.pop("pending", None) is not None:
                await self._save()
            raise

    async def _index(self, frame: dict, live: set[str], watching: bool) -> int:
        now = frame["at"]
        rows, remaining = parse_rows(base64.b64decode(frame["body"], validate=True))
        frames = self.data["frames"]
        offers, blocked = self.data["offers"], self.data["blocked"]
        dirty = frames.pop("pending", None) is not None
        for row in rows:
            item = row.offer
            key = str(item.message_id)
            old = offers.get(key)
            if watching and row.actionable and "first_share" not in frames:
                frames["first_share"] = frame
                dirty = True
            # Only a plausible absolute timestamp is usable as an upper bound.
            expires = row.expiry if row.expiry >= 1_000_000_000 else now + TTL
            if not row.actionable or expires <= time.time():
                if old or (row.is_share and row.resolved and key not in blocked):
                    offers.pop(key, None)
                    blocked[key] = {"until": now + TTL}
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
                    self.data["until"] = 0
            elif expires < old["until"]:
                old["until"] = expires
                dirty = True
        if dirty:
            for group in (offers, blocked):
                while len(group) > MAX_OFFERS:
                    del group[next(iter(group))]
            await self._save()
            self._schedule(POLL)
        return remaining

    def _view(self, live: set[str], remaining: int) -> InboxView:
        offers = self.data["offers"]
        return InboxView(
            [Invitation(**r["offer"]) for r in offers.values()], remaining, offers.keys() - live
        )

    async def _refresh(self) -> InboxView:
        live: set[str] = set()
        remaining = await self._page(10, live)
        if remaining and not self._closed:
            try:
                remaining = await self._page(min(100, 10 + remaining), live)
            except Rejected:
                pass
        await self._prune()
        self._failed = False
        return self._view(live, remaining)

    async def async_list(self, *, cached_only: bool = False) -> InboxView:
        async with self.lock:
            self._check_account(cached_only=cached_only)
            await self._prune()
            if cached_only:
                return self._view(set(), 0)
            return await self._refresh()

    async def async_respond(
        self,
        key: str,
        *,
        accept: bool,
        selected: Invitation | None = None,
        allow_saved: bool = False,
    ) -> None:
        """Act only on an explicit, previously displayed or freshly matched choice."""
        async with self.lock:
            self._check_account()
            await self._prune()
            view = await self._refresh()
            match = next((o for o in view.offers if str(o.message_id) == key), None)
            if (
                match is None
                or (selected is not None and selected != match)
                or (key in view.saved and not allow_saved)
            ):
                raise StaleSelection
            self._check_account()
            # Mark pending before sending. Even an ambiguous socket failure
            # must not cause an automatic retry or a second concurrent answer.
            record = self.data["offers"].pop(key)
            self.data["blocked"][key] = {"until": int(time.time()) + TTL}
            await self._save()
            self._check_account()
            if self._save_failed:
                self.data["offers"][key] = record
                del self.data["blocked"][key]
                raise SwitcherApiError("Could not persist the pending decision")
            if record["until"] <= time.time():
                raise StaleSelection
            try:
                await self.hass.async_add_executor_job(
                    lambda: send_decision(self.client, match, accept=accept)
                )
            except Rejected:
                self.data["offers"][key] = record
                del self.data["blocked"][key]
                await self._save()
                raise
