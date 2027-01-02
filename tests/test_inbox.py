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


def page(
    *, mid=73, kind=108, state=2, result=0, expiry=0, text=b"private text", remaining=0, ref=123
):
    row = bytearray(100)
    struct.pack_into("<IHBBI", row, 0, mid, kind, 0, 0, ref)
    row[12:17] = b"offer"
    struct.pack_into("<BBIIIB", row, 62, state, 1, expiry, NOW, NOW, result)
    struct.pack_into("<H", row, 98, len(text))
    return struct.pack("<HI", 1, remaining) + row + text


def combine(*pages, remaining=0):
    return struct.pack("<HI", len(pages), remaining) + b"".join(p[6:] for p in pages)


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
    with pytest.raises(inbox.SavedOnly):
        await box.async_respond("73", accept=True, selected=selected)
    with pytest.raises(StaleSelection) as err:
        await box.async_respond("73", accept=True)
    assert not isinstance(err.value, inbox.SavedOnly)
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


async def test_manual_summary_distinguishes_empty_and_never_checked(open_inbox, fetch, clock):
    box = await open_inbox()
    assert (await box.async_watch("status"))["last_read"] == {}
    fetch.assert_not_called()
    await box.async_list()
    summary = {
        "attempted_at": NOW,
        "success": True,
        "rows": 0,
        "first_rows": 0,
        "shares": 0,
        "actionable": 0,
        "resolved": 0,
        "expired": 0,
        "other": 0,
        "remaining": 0,
        "pages": 0,
    }
    status = box.status()
    assert status["last_read"] == summary
    status["last_read"]["rows"] = 99
    assert not status["last_check_failed"] and status["last_check"] == NOW
    clock.return_value = NOW + 30
    assert not (await box.async_list(cached_only=True)).offers
    assert (await box.async_watch("status"))["last_read"] == summary
    fetch.assert_called_once()


async def test_distinct_counts_before_filtering_and_expanded_page(open_inbox, fetch, hass_storage):
    box = await open_inbox()
    first = page(mid=81, expiry=NOW + 3599)
    second = page(mid=82)
    fetch.side_effect = [
        combine(first, second, remaining=3),
        combine(
            first,
            page(mid=82, result=4),
            page(mid=83, expiry=NOW),
            page(mid=84, kind=401),
            page(mid=85, expiry=NOW + 2 * inbox.TTL),
        ),
        EMPTY,
    ]
    view = await box.async_list()
    assert view.expires == {"81": NOW + 3599, "85": NOW + inbox.TTL}
    assert box.status()["last_read"] == {
        "attempted_at": NOW,
        "success": True,
        "rows": 5,
        "first_rows": 2,
        "shares": 4,
        "actionable": 2,
        "resolved": 1,
        "expired": 1,
        "other": 1,
        "remaining": 0,
        "pages": 2,
    }
    assert not box.armed
    assert "private text" not in str(box.status())
    assert captures(box, hass_storage) == {}
    saved = await box.async_list()
    assert saved.saved == {"81", "85"} and saved.expires == view.expires
    assert box.status()["last_read"]["actionable"] == 0
    assert box.status()["saved_count"] == 2


@pytest.mark.parametrize("error", [OSError(), Rejected(1), b"bad"])
async def test_failed_manual_read_preserves_last_success(open_inbox, fetch, clock, error):
    box = await open_inbox()
    fetch.side_effect = [EMPTY, error, EMPTY]
    await box.async_list()
    clock.return_value = NOW + 8
    with pytest.raises((SwitcherApiError, OSError)):
        await box.async_list()
    status = box.status()
    assert status["last_check"] == NOW and status["last_check_failed"]
    assert not status["last_read"]["success"]
    assert status["last_read"]["attempted_at"] == NOW + 8
    await box.async_list(cached_only=True)
    assert (await box.async_watch("status"))["last_read"] == status["last_read"]
    assert fetch.call_count == 2
    await box.async_list()
    assert box.status()["last_check"] == NOW + 8
    assert not box.status()["last_check_failed"]


async def test_first_page_preserved_when_expansion_rejected(open_inbox, fetch):
    box = await open_inbox()
    fetch.side_effect = [page(remaining=4), Rejected(7)]
    view = await box.async_list()
    assert len(view.offers) == 1 and view.remaining == 4
    summary = box.status()["last_read"]
    assert not summary["success"]
    assert summary["rows"] == summary["first_rows"] == summary["pages"] == 1
    assert summary["remaining"] == 4


async def test_capture_waits_for_new_usable_share(open_inbox, fetch, hass_storage):
    box = await open_inbox()
    old = page(mid=73)
    stale = combine(old, page(mid=74), page(mid=75, expiry=NOW))
    fresh = page(mid=76)
    fetch.side_effect = [combine(old, page(mid=74, result=4)), stale, fresh]
    await box.async_list()
    await box.async_watch("start")
    await box.async_list()
    assert box.armed
    assert captures(box, hass_storage) == {"first": stale, "first_nonempty": stale}
    view = await box.async_list()
    assert not box.armed
    assert captures(box, hass_storage)["first_share"] == fresh
    # Retain distinct message IDs with the same text and sharing reference.
    assert [offer.message_id for offer in view.offers] == [73, 76]
    assert view.saved == {"73"}


@pytest.mark.parametrize("allow_saved", [False, True])
@pytest.mark.parametrize("expansion", [Rejected(7), page(mid=74, kind=401, remaining=1)])
async def test_incomplete_read_blocks_saved_decisions(
    open_inbox, fetch, send, allow_saved, expansion
):
    box = await open_inbox()
    fetch.side_effect = [page(), page(mid=74, kind=401, remaining=2), expansion]
    (selected,) = (await box.async_list()).offers
    with pytest.raises(StaleSelection) as err:
        await box.async_respond("73", accept=True, selected=selected, allow_saved=allow_saved)
    assert not isinstance(err.value, inbox.SavedOnly)
    assert (await box.async_list(cached_only=True)).saved == {"73"}
    send.assert_not_called()


async def test_signal_time_while_paused_and_monotonic_debounce(open_inbox, fetch, clock):
    box = await open_inbox()
    box.push(1)
    assert box.status()["last_signal"] == NOW
    assert not box.armed and box._cancel is None
    await box.async_watch("start")
    with (
        patch.object(box, "_schedule") as schedule,
        patch.object(box.hass.loop, "time", side_effect=[10.0, 10.1, 15.0]),
    ):
        box.push(2)
        clock.return_value = NOW + 100
        box.push(3)
        schedule.assert_called_once_with(1)
        clock.return_value = NOW - 100
        box.push(4)
        assert schedule.call_count == 2
    assert box.status()["last_signal"] == NOW - 100
    fetch.assert_not_called()


async def test_same_reference_is_only_a_hint_across_pages_and_restart(open_inbox, fetch, send):
    box = await open_inbox()
    fetch.side_effect = [
        combine(page(), page(mid=75, ref=0), remaining=2),
        combine(page(), page(mid=74, text=b"another offer"), page(mid=76, ref=0)),
    ]
    view = await box.async_list()
    assert view.related == {"73": ["74"], "74": ["73"], "75": [], "76": []}
    assert not view.recent
    box.close()
    restarted = await open_inbox()
    cached = await restarted.async_list(cached_only=True)
    assert cached.related == view.related and not cached.recent
    assert cached.saved == set(view.related)
    other = await open_inbox(entry_id="other")
    assert not (await other.async_list(cached_only=True)).related
    assert fetch.call_count == 2
    send.assert_not_called()


@pytest.mark.parametrize("accept", [True, False])
async def test_double_answer_requires_review_of_just_the_answered_ids(
    open_inbox, fetch, send, accept
):
    box = await open_inbox()
    fetch.return_value = combine(page(), page(mid=74), page(mid=75, ref=77))
    first, second, _ = (await box.async_list()).offers
    result = await asyncio.gather(
        box.async_respond("73", accept=accept, selected=first),
        box.async_respond("74", accept=not accept, selected=second),
        return_exceptions=True,
    )
    assert result[0] is None and isinstance(result[1], inbox.RelatedDecision)
    send.assert_called_once_with(box.client, first, accept=accept)
    assert "private text" not in str(box.data["blocked"])
    box.close()
    restarted = await open_inbox()
    cached = await restarted.async_list(cached_only=True)
    assert cached.related == {"74": [], "75": []}
    assert cached.recent == {"74": ["73"]}
    assert "73" not in str(restarted.status())
    fetch.return_value = EMPTY
    with pytest.raises(inbox.RelatedDecision):
        await restarted.async_respond(
            "74", accept=False, allow_saved=True, reviewed_related=frozenset({"75"})
        )
    reviewed = frozenset({"73"})
    with pytest.raises(inbox.SavedOnly):
        await restarted.async_respond(
            "74", selected=second, accept=False, reviewed_related=reviewed
        )
    await restarted.async_respond(
        "74", selected=second, accept=False, reviewed_related=reviewed, allow_saved=True
    )
    assert send.call_count == 2
    send.assert_called_with(restarted.client, second, accept=False)


async def test_changed_decision_history_invalidates_review(open_inbox, fetch, send, clock):
    box = await open_inbox()
    fetch.return_value = combine(page(result=5), page(mid=74))
    view = await box.async_list()
    assert view.recent == {"74": ["73"]}
    reviewed = frozenset(view.recent["74"])
    fetch.return_value = combine(page(mid=74), page(mid=80, state=4))
    with pytest.raises(inbox.RelatedDecision):
        await box.async_respond("74", accept=True, reviewed_related=reviewed)
    assert (await box.async_list(cached_only=True)).recent == {"74": ["73", "80"]}
    clock.return_value = NOW + inbox.TTL
    fetch.return_value = page(mid=74)
    assert not (await box.async_list()).recent
    with pytest.raises(inbox.RelatedDecision):
        await box.async_respond("74", accept=True, reviewed_related=reviewed)
    send.assert_not_called()


@pytest.mark.parametrize("error", [Rejected(5), ConnectionError()])
async def test_recent_decision_only_retained_if_delivery_possible(open_inbox, fetch, send, error):
    box = await open_inbox()
    fetch.return_value = combine(page(), page(mid=74), page(mid=75, ref=0))
    send.side_effect = error
    with pytest.raises(type(error)):
        await box.async_respond("73", accept=True)
    view = await box.async_list(cached_only=True)
    assert view.recent == ({} if isinstance(error, Rejected) else {"74": ["73"]})
    if not isinstance(error, Rejected):
        with pytest.raises(inbox.RelatedDecision):
            await box.async_respond("74", accept=False)
    send.assert_called_once()


async def test_expired_then_replayed_id_stays_blocked(open_inbox, fetch, send):
    box = await open_inbox()
    fetch.side_effect = [page(expiry=NOW, remaining=1), page(), page()]
    assert not (await box.async_list()).offers
    assert box.status()["last_read"]["expired"] == 1
    with pytest.raises(StaleSelection):
        await box.async_respond("73", accept=True, allow_saved=True)
    send.assert_not_called()


async def test_malformed_empty_reply_cannot_authorize_saved_copy(open_inbox, fetch, send):
    box = await open_inbox()
    fetch.side_effect = [page(), EMPTY + page(result=4)[6:]]
    await box.async_list()
    with pytest.raises(SwitcherApiError):
        await box.async_respond("73", accept=True, allow_saved=True)
    assert box.status()["last_check_failed"]
    send.assert_not_called()


async def test_expired_row_flood_does_not_evict_own_answer(open_inbox, fetch, send):
    box = await open_inbox()
    fetch.side_effect = [
        page(),
        combine(*(page(mid=100 + i, expiry=NOW) for i in range(inbox.MAX_OFFERS))),
        combine(page(), page(mid=74)),
    ]
    await box.async_respond("73", accept=True)
    await box.async_list()
    view = await box.async_list()
    assert [o.message_id for o in view.offers] == [74]
    assert view.recent == {"74": ["73"]}
    send.assert_called_once()


@pytest.mark.parametrize("stop", [False, True])
async def test_burst_after_first_read_gets_one_more_check_unless_paused(
    hass, open_inbox, fetch, send, stop
):
    box = await open_inbox()
    fetch.side_effect = [EMPTY, page()]
    await box.async_watch("start")
    box.push(1)
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=2))
    await hass.async_block_till_done()
    fetch.assert_called_once()
    box.push(2)
    box.push(3)
    if stop:
        await box.async_watch("stop")
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=8))
    await hass.async_block_till_done()
    assert fetch.call_count == (1 if stop else 2)
    assert box.status()["saved_count"] == (0 if stop else 1)
    assert not box.armed
    send.assert_not_called()


@pytest.mark.parametrize("problem", ["account", "expired"])
async def test_executor_queue_delay_cannot_cross_account_or_expiry(
    open_inbox, fetch, send, clock, problem
):
    box = await open_inbox()
    fetch.return_value = page(expiry=NOW + 1)
    (chosen,) = (await box.async_list()).offers
    original = box.hass.async_add_executor_job

    def delay(job, *args):
        if getattr(job, "__name__", "") == "send":
            if problem == "account":
                box.client.uid = 43
            else:
                clock.return_value = NOW + 2
        return original(job, *args)

    with (
        patch.object(box.hass, "async_add_executor_job", side_effect=delay),
        pytest.raises(StaleSelection),
    ):
        await box.async_respond("73", accept=True, selected=chosen)
    send.assert_not_called()
    assert "73" not in box.data["blocked"]


async def test_device_events_explicit_private_deduplicated(hass, open_inbox, fetch, send):
    from homeassistant.core import callback
    from homeassistant.util.read_only_dict import ReadOnlyDict

    box = await open_inbox()
    received = []

    @callback
    def listen(event):
        received.append(event.data)

    remove_listener = hass.bus.async_listen(f"{DOMAIN}_device_event", listen)
    try:
        fetch.return_value = combine(page(kind=404), page(mid=74, kind=405), page(mid=75))
        await box.async_list()
        assert not received
        assert not box.armed
        object.__setattr__(box.entry, "options", ReadOnlyDict({"receive_device_events": True}))
        box.push(3)
        async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=3))
        await hass.async_block_till_done()
        assert [a["event"] for a in received] == ["peak_temperature", "zero_current"]
        assert all(set(a) == {"message_id", "created", "config_entry_id", "event"} for a in received)
        assert not box.armed
        assert (await box.async_list(cached_only=True)).offers[0].message_id == 75
        await box.async_list()
        assert len(received) == 2
        assert fetch.call_count == 3
        assert not send.called
    finally:
        remove_listener()


async def test_private_device_log_cache_limit_roles_and_reload(
    hass, open_inbox, fetch, send, clock, hass_storage, monkeypatch
):
    import voluptuous as vol
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized
    from homeassistant.util.read_only_dict import ReadOnlyDict
    from pytest_homeassistant_custom_component.common import MockUser

    from custom_components.switcher_cloud import event_ui, notifications

    box = await open_inbox()
    monkeypatch.setattr(notifications, "coordinator_for", lambda _hass, _key: MagicMock(inbox=box))
    notifications.register_notifications(hass)

    async def recent(*, context=None, **fields):
        return await hass.services.async_call(
            DOMAIN, "get_device_events", {"config_entry_id": "test", **fields},
            blocking=True, return_response=True, context=context,
        )

    assert (await recent()) == {"events": [], "enabled": False, "storage_failed": False}
    user = MockUser().add_to_hass(hass)
    with pytest.raises(Unauthorized):
        await recent(context=Context(user_id=user.id))
    for value in (0, True, 1.25, 101, "2", float("nan")):
        with pytest.raises(vol.Invalid):
            await recent(limit=value)
    fetch.assert_not_called()
    object.__setattr__(box.entry, "options", ReadOnlyDict({"receive_device_events": True}))
    fetch.return_value = combine(
        *(page(kind=kind, mid=mid, ref=555123) for mid, kind in enumerate(notifications.EVENTS, 1)),
        page(kind=403, mid=10), page(kind=999, mid=11),
    )
    await box.async_list()
    log = await recent()
    assert log["enabled"]
    assert [row["event"] for row in log["events"]] == list(notifications.EVENTS.values())[::-1]
    assert log["events"][:2] == (await recent(limit=2.0))["events"]
    assert all(set(row) == {"message_id", "created", "received", "event"} for row in log["events"])
    assert "ירידת תריס" in event_ui._render_alerts(log["events"], True)
    assert "Peak temperature" in event_ui._render_alerts(log["events"], False)
    storage = str(hass_storage[box.store.key]["data"])
    assert "private text" not in storage and "555123" not in storage
    assert not box.armed
    box.close()
    box = await open_inbox()
    assert (await recent())["events"] == log["events"]
    assert not box.receive_events
    box.client.uid = 0
    assert (await recent())["events"] == log["events"]
    box.client.uid = 900
    with pytest.raises(StaleSelection):
        await box.async_recent_events()
    box.client.uid = 42
    clock.return_value = NOW + inbox.TTL
    assert not (await recent())["events"]
    await box._prune()
    assert not box.data["alert_log"]
    fetch.assert_called_once()
    send.assert_not_called()


async def test_device_log_preserves_newest_metadata_expiry_and_dedup(hass, open_inbox, fetch, send, clock):
    from homeassistant.util.read_only_dict import ReadOnlyDict

    box = await open_inbox()
    object.__setattr__(box.entry, "options", ReadOnlyDict({"receive_device_events": True}))
    for n in range(11):
        clock.return_value = NOW + n
        fetch.return_value = combine(
            *(page(kind=401, mid=mid) for mid in range(n * 10 + 1, n * 10 + 11))
        )
        await box.async_list()
    log = (await box.async_recent_events(100))["events"]
    assert len(log) == 100 and log[-1]["message_id"] == "11"
    assert len(box.data["events"]) == 110
    fetch.return_value = combine(
        page(kind=402, mid=1),  # Older than the visible log, still deduplicated.
        page(kind=404, mid=111, expiry=NOW + 12),
        page(kind=405, mid=112, expiry=NOW + 1),
    )
    await box.async_list()
    assert (await box.async_recent_events(1))["events"][0]["message_id"] == "111"
    clock.return_value = NOW + 12
    assert (await box.async_recent_events(1))["events"][0]["message_id"] == "110"
    send.assert_not_called()


@pytest.mark.parametrize("disable_before_retry", [True, False])
async def test_event_retry_only_after_durable_save_and_while_enabled(
    hass, open_inbox, fetch, send, disable_before_retry
):
    from homeassistant.core import callback
    from homeassistant.util.read_only_dict import ReadOnlyDict

    box = await open_inbox()
    object.__setattr__(box.entry, "options", ReadOnlyDict({"receive_device_events": True}))
    received = []

    @callback
    def on_alert(event):
        received.append(event.data)

    remove = hass.bus.async_listen(f"{DOMAIN}_device_event", on_alert)
    try:
        fetch.return_value = page(kind=401, mid=122)
        with patch.object(type(box.store), "async_save", return_value=None):
            await box.async_list()
            assert not received
            assert (await box.async_recent_events())["storage_failed"]
        if disable_before_retry:
            object.__setattr__(box.entry, "options", ReadOnlyDict({}))
        await box._prune()
        assert not box.status()["storage_failed"]
        assert len(received) == int(not disable_before_retry)
        await box.async_list()
        assert len(received) == int(not disable_before_retry)
        send.assert_not_called()
    finally:
        remove()
