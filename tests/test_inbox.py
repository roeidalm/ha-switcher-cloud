"""Offline invitation capture, persistence and explicit-decision tests."""

from __future__ import annotations

import asyncio
import base64
import struct
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, call, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.switcher_cloud import inbox
from custom_components.switcher_cloud.account import Rejected, StaleSelection
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

NOW = 1_800_000_000
EMPTY = struct.pack("<HI", 0, 0)


def page(*, kind=108, state=2, result=0, expiry=0, text=b"private text", remaining=0):
    row = bytearray(100)
    struct.pack_into("<IHBBI", row, 0, 73, kind, 0, 0, 123)
    row[12:17] = b"offer"
    struct.pack_into("<BBIIIB", row, 62, state, 1, expiry, NOW, NOW, result)
    struct.pack_into("<H", row, 98, len(text))
    return struct.pack("<HI", 1, remaining) + row + text


@pytest.fixture
def open_inbox(hass, hass_storage):
    instances = []

    async def create(entry_id="test", uid=42):
        entry = MockConfigEntry(domain=DOMAIN, entry_id=entry_id, unique_id=f"switcher_{uid}")
        client = MagicMock(spec=SwitcherClient)
        client.uid = uid
        box = inbox.Inbox(hass, entry, client)
        instances.append(box)
        await box.async_load()
        return box

    yield create
    for box in instances:
        box.close()
        box.client.request.assert_not_called()
        box.client.get_devices.assert_not_called()


@pytest.fixture
def fetch():
    with patch.object(inbox, "fetch_page", return_value=EMPTY) as mock:
        yield mock


@pytest.fixture(autouse=True)
def send():
    with patch.object(inbox, "send_decision") as mock:
        yield mock


@pytest.fixture(autouse=True)
def clock():
    with patch.object(inbox, "time") as fake_time:
        fake_time.time.return_value = NOW
        yield fake_time.time


def captures(box, hass_storage):
    records = hass_storage[box.store.key]["data"]["frames"]
    return {k: base64.b64decode(v["body"], validate=True) for k, v in records.items()}


async def test_armed_poll_and_push_stop_on_first_offer(hass, open_inbox, fetch, send):
    async def tick(seconds):
        async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=seconds))
        await hass.async_block_till_done()

    box = await open_inbox()
    box.push(1)
    await tick(2)
    fetch.assert_not_called()
    fetch.side_effect = [OSError(), EMPTY, page()]
    await box.async_watch("start")
    await tick(2)
    assert box.status()["last_check_failed"] and box.armed
    await tick(inbox.POLL + 2)
    assert not box.status()["last_check_failed"] and box.armed
    box.push(0)
    await tick(2)
    assert fetch.call_count == 2
    box.push(1)
    box.push(1)
    await tick(2)
    assert not box.armed and box.status()["saved_count"] == 1
    await tick(inbox.POLL + 2)
    assert fetch.call_count == 3
    send.assert_not_called()


async def test_watch_captures_first_replies_and_read_offer_across_reload(
    open_inbox, fetch, send, hass_storage
):
    box = await open_inbox()
    other = page(kind=401, remaining=1)
    share = page()
    fetch.side_effect = [EMPTY, other, share, EMPTY]
    assert (await box.async_watch("start"))["armed"]
    assert not (await box.async_list()).offers
    assert captures(box, hass_storage) == {"first": EMPTY}
    box.close()

    box = await open_inbox()
    assert box.armed
    live = await box.async_list()
    assert [o.message_id for o in live.offers] == [73]
    assert not live.saved and not box.armed
    assert fetch.call_args_list[-2:] == [call(box.client, 10), call(box.client, 11)]
    assert captures(box, hass_storage) == {
        "first": EMPTY,
        "first_nonempty": other,
        "first_share": share,
    }
    status = box.status()
    assert status["saved_count"] == 1
    assert all("body" not in frame for frame in status["captures"].values())
    assert "private text" not in str(status) and "uid" not in status
    box.close()

    box = await open_inbox()
    assert not box.armed
    cached = await box.async_list(cached_only=True)
    assert fetch.call_count == 3
    assert cached.saved == {"73"} and cached.offers == live.offers
    assert await box.async_list() == cached
    assert captures(box, hass_storage)["first_share"] == share
    send.assert_not_called()


async def test_malformed_first_reply_survives_parse_failure(open_inbox, fetch, hass_storage):
    box = await open_inbox()
    await box.async_watch("start")
    truncated = page()[:-1]
    fetch.side_effect = [truncated, page()]
    with pytest.raises(SwitcherApiError):
        await box.async_list()
    assert not (await box.async_list(cached_only=True)).offers
    assert captures(box, hass_storage)["first"] == truncated
    box.close()
    box = await open_inbox()
    assert box.armed
    await box.async_list()
    assert captures(box, hass_storage)["first"] == truncated
    assert captures(box, hass_storage)["first_share"] == page()


async def test_saved_offer_requires_explicit_opt_in_and_only_one_answer(open_inbox, fetch, send):
    box = await open_inbox()
    fetch.return_value = page()
    (selected,) = (await box.async_list()).offers
    fetch.return_value = EMPTY
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=True, selected=selected)
    with pytest.raises(StaleSelection):
        await box.async_respond("74", accept=True, allow_saved=True)
    send.assert_not_called()
    responses = await asyncio.gather(
        *(
            box.async_respond("73", accept=True, selected=selected, allow_saved=True)
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert responses[0] is None and isinstance(responses[1], StaleSelection)
    send.assert_called_once_with(box.client, selected, accept=True)
    box.close()
    box = await open_inbox()
    fetch.return_value = page()
    assert not (await box.async_list()).offers
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=False, allow_saved=True)
    assert send.call_count == 1


@pytest.mark.parametrize(
    "changed",
    [page(state=4), page(result=5), page(kind=401), page(text=b"changed"), page(expiry=NOW)],
)
async def test_replaced_resolved_or_expired_offer_cannot_be_answered(
    open_inbox, fetch, send, changed
):
    box = await open_inbox()
    fetch.side_effect = [page(), changed, EMPTY]
    (selected,) = (await box.async_list()).offers
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=True, selected=selected, allow_saved=True)
    assert not (await box.async_list()).offers
    send.assert_not_called()


async def test_expiry_limits_saved_offer_and_capture_lifetime(open_inbox, fetch, clock):
    box = await open_inbox()
    await box.async_watch("start")
    fetch.return_value = page(expiry=NOW + 5)
    assert (await box.async_list()).offers
    clock.return_value = NOW + 5
    assert not (await box.async_list(cached_only=True)).offers
    assert box.status()["captures"]
    clock.return_value = NOW + inbox.TTL
    box.close()
    box = await open_inbox()
    assert not box.status()["captures"]
    assert fetch.call_count == 1


async def test_cached_data_bound_to_entry_and_user(open_inbox, fetch, send):
    box = await open_inbox()
    await box.async_watch("start")
    fetch.return_value = page()
    await box.async_list()
    other = await open_inbox(entry_id="other")
    assert not (await other.async_list(cached_only=True)).offers
    box.client.uid = 43
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=False, allow_saved=True)
    box.close()
    replacement = await open_inbox(uid=43)
    assert not (await replacement.async_list(cached_only=True)).offers
    assert not replacement.status()["captures"]
    assert fetch.call_count == 1
    send.assert_not_called()


@pytest.mark.parametrize("error", [Rejected(7), OSError("lost response")])
async def test_rejected_decision_can_be_reviewed_but_uncertain_delivery_is_blocked(
    open_inbox, fetch, send, error
):
    box = await open_inbox()
    fetch.return_value = page()
    send.side_effect = error
    with pytest.raises(type(error)):
        await box.async_respond("73", accept=False)
    box.close()
    box = await open_inbox()
    assert bool((await box.async_list()).offers) == isinstance(error, Rejected)
    assert send.call_count == 1


async def test_recover_unindexed_page_after_restart(open_inbox, fetch, send):
    box = await open_inbox()
    await box.async_watch("start")
    fetch.return_value = page()
    with (
        patch.object(box, "_index", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await box.async_list()
    box.close()
    restarted = await open_inbox()
    assert not restarted.armed
    assert (await restarted.async_list(cached_only=True)).saved == {"73"}
    fetch.assert_called_once()
    send.assert_not_called()


async def test_expiry_during_revalidation_fails_closed(open_inbox, fetch, send, clock):
    box = await open_inbox()
    fetch.return_value = page(expiry=NOW + 1)
    await box.async_list()

    def delayed(*_args):
        clock.return_value = NOW + 2
        return EMPTY

    fetch.side_effect = delayed
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=True, allow_saved=True)
    send.assert_not_called()
