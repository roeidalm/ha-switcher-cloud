"""Offline checks against independent little-endian inbox and member fixtures."""

from __future__ import annotations

import struct
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from custom_components.switcher_cloud import account as ac
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherClient, build_packet


def row(mid=73, kind=108, state=0, result=0, text="הזמנה למכשיר המטבח", url=b"test"):
    data = bytearray(100)
    struct.pack_into("<IHHI", data, 0, mid, kind, 0, 99)
    data[12:17] = b"offer"
    data[62] = state
    struct.pack_into("<I", data, 68, 1000)
    data[76] = result
    struct.pack_into("<BH", data, 97, len(url), len(text.encode()))
    return bytes(data) + url + text.encode()


def page(*rows, rest=0):
    return struct.pack("<HI", len(rows), rest) + b"".join(rows)


def reply(body=b"", cmd=0x1411, code=0):
    return {"cmd": cmd, "errcode": code, "body": body}


def fake():
    c = MagicMock(spec=SwitcherClient)
    c.uid, c.session = 42, 1001
    return c


def test_inbox_unicode_multiple_records_and_ignored_messages():
    offers, rest = ac.parse_inbox(
        page(row(2, 406), row(), row(5, state=4), row(9, result=5), rest=8)
    )
    assert rest == 8
    assert offers == [ac.Invitation(73, "offer", "הזמנה למכשיר המטבח", 1000, 99)]
    assert ac.parse_inbox(page()) == ([], 0)


def test_decode_before_filtering_keeps_read_resolved_and_unrelated_rows():
    read = bytearray(row(state=2, result=2))
    struct.pack_into("<BI", read, 63, 1, 1_800_000_000)
    body = page(row(1, kind=401), read, row(4, state=4), row(5, result=5), rest=9)
    rows, remaining = ac.parse_rows(body)
    assert remaining == 9
    assert [r.offer.message_id for r in rows] == [1, 73, 4, 5]
    assert [r.is_share for r in rows] == [False, True, True, True]
    assert [r.resolved for r in rows] == [False, False, True, True]
    assert [r.actionable for r in rows] == [False, True, False, False]
    assert rows[1] == ac.InboxRow(
        ac.Invitation(73, "offer", "הזמנה למכשיר המטבח", 1000, 99), 108, 2, 2, 1, 1_800_000_000
    )
    assert ac.parse_inbox(body) == ([rows[1].offer], 9)


def test_fetch_single_page_returns_unfiltered_bytes_even_if_truncated():
    c = fake()
    raw = page(row(9, kind=404), row(10), rest=5)[:-1]
    c.request.return_value = reply(raw)
    assert ac.fetch_page(c) == raw
    c.request.assert_called_once_with(
        0x1411, struct.pack("<IIB", 42, 0, 10), encrypted=False, relation_id=bytes(6)
    )
    with pytest.raises(SwitcherApiError):
        ac.parse_rows(raw)


@pytest.mark.parametrize("limit", [0, 101, -1, True])
def test_invalid_page_size_prevents_request(limit):
    c = fake()
    with pytest.raises(ValueError):
        ac.fetch_page(c, limit)
    c.request.assert_not_called()


@pytest.mark.parametrize("invalid", [0, -1, 2**32, True, "1"])
def test_invalid_account_or_message_id_prevents_request(invalid):
    c = fake()
    with pytest.raises(ac.StaleSelection):
        ac.send_decision(c, ac.Invitation(invalid, "", "", 1000, 99), accept=True)
    c.uid = invalid
    with pytest.raises(SwitcherApiError):
        ac.fetch_page(c)
    with pytest.raises(SwitcherApiError):
        ac.send_decision(c, ac.Invitation(73, "", "", 1000, 99), accept=False)
    c.request.assert_not_called()


def test_explicit_decision_never_refetches_and_propagates_rejection():
    c = fake()
    c.request.return_value = reply(cmd=0x1403, code=7)
    chosen = ac.parse_rows(page(row(7, state=2)))[0][0].offer
    with pytest.raises(ac.Rejected):
        ac.send_decision(c, chosen, accept=True)
    c.request.assert_called_once_with(
        0x1403, struct.pack("<IHIB", 42, 1, 7, 4), encrypted=False, relation_id=bytes(6)
    )


@pytest.mark.parametrize(
    "body",
    [b"", b"12345", page(row())[:-1], page(row(0)), page(row(), row()), page(row()[:97]),
     page() + row(), page(row()) + row(74)],
)
def test_invalid_inbox(body):
    with pytest.raises(SwitcherApiError):
        ac.parse_inbox(body)


@pytest.mark.parametrize(("accept", "result"), [(True, 4), (False, 5)])
def test_revalidates_and_only_responds_to_chosen_invitation(accept, result):
    c = fake()
    c.request.side_effect = [reply(page(row(), row(99))), reply(cmd=0x1403)]
    chosen = ac.parse_inbox(page(row(99)))[0][0]
    ac.respond(c, chosen, accept=accept)
    read, write = c.request.call_args_list
    assert read.args == (0x1411, struct.pack("<IIB", 42, 0, 10))
    assert write.args == (0x1403, struct.pack("<IHIB", 42, 1, 99, result))
    assert write.kwargs == {"encrypted": False, "relation_id": bytes(6)}


@pytest.mark.parametrize(
    "answer",
    [
        reply(page()),
        reply(page(row(kind=107))),
        reply(page(row(text="other"))),
        reply(code=7),
        reply(page(row()), cmd=0x1301),
    ],
)
def test_other_or_changed_message_cannot_be_accepted(answer):
    c = fake()
    c.request.return_value = answer
    with pytest.raises(SwitcherApiError):
        ac.respond(c, ac.parse_inbox(page(row()))[0][0], accept=True)
    assert c.request.call_count == 1


def test_registration_is_single_shot_and_not_a_login():
    data = ac._registration_body("test@example.org", "abcdef12", "שם")
    assert len(data) == 182
    assert data[45] == 3
    assert data[46:78].rstrip(b"\0") == b"test@example.org"
    assert data[110:148] == bytes(38)
    assert data[148:150] == struct.pack("<H", 972)
    assert data[150:].rstrip(b"\0").decode("gb18030") == "שם"
    with patch.object(ac.socket, "create_connection") as connect:
        pkt = build_packet(0x1101, b"", 1001, 0)
        sock = connect.return_value
        sock.recv.side_effect = (pkt[:40], pkt[40:])
        ac.register_account("test@example.org", "abcdef12", "שם")
        sock.sendall.assert_called_once()
        assert sock.sendall.call_args.args[0][4:8] == b"\x02\x32\x01\x11"
        sock.close.assert_called_once()


def test_owner_only_single_user_actions():
    c = fake()
    c.get_devices.return_value = [{"DID": 321, "UserType": 2}]
    with pytest.raises(ac.StaleSelection):
        ac.share(c, 321, "guest@example.org")
    c.request.assert_not_called()
    c.get_devices.return_value = [{"DID": 321, "UserType": 1}]
    buf = (
        b"\x02"
        + struct.pack("<I32s32sB", 42, b"test@example.org", b"a", 1)
        + struct.pack("<I32s32sB", 11, b"guest@example.org", b"b", 2)
    )
    c.request.side_effect = [
        reply(cmd=0x1301),
        reply(buf, 0x1305),
        reply(buf, 0x1305),
        reply(cmd=0x1302),
    ]
    ac.share(c, 321, "guest@example.org")
    owner, guest = ac.members(c, 321)
    assert guest.account == "guest@example.org"
    with pytest.raises(ac.StaleSelection):
        ac.revoke(c, 321, owner)
    ac.revoke(c, 321, guest)
    assert c.request.call_args.args == (0x1302, struct.pack("<IIBI", 42, 321, 1, 11))


def test_unread_window_expands_without_acking():
    c = fake()
    c.request.side_effect = [reply(page(row(1, kind=401), rest=14)), reply(page(row()))]
    assert ac.invitations(c)[0][0].message_id == 73
    assert [call.args[1][-1] for call in c.request.call_args_list] == [10, 24]
    assert all(call.args[0] == 0x1411 for call in c.request.call_args_list)


def test_window_expansion_keeps_omitted_offers_but_honors_decisions():
    c = fake()
    c.request.side_effect = [
        reply(page(row(1, state=2), row(2), rest=10)),
        reply(page(row(2, result=5), row(3))),
    ]
    offers, remaining = ac.invitations(c)
    assert [offer.message_id for offer in offers] == [1, 3]
    assert remaining == 0


@pytest.mark.parametrize("earlier", [row(result=4), row(state=5), row(text="earlier")])
def test_expanded_page_cannot_restore_decided_or_reused_id(earlier):
    c = fake()
    c.request.side_effect = [reply(page(earlier, rest=1)), reply(page(row()))]
    chosen = ac.parse_inbox(page(row()))[0][0]
    with pytest.raises(ac.StaleSelection):
        ac.respond(c, chosen, accept=True)
    assert [call.args[0] for call in c.request.call_args_list] == [0x1411, 0x1411]


def test_synchronous_response_rechecks_expiry_and_account():
    chosen = ac.parse_inbox(page(row()))[0][0]
    c = fake()
    expired = bytearray(row())
    struct.pack_into("<I", expired, 64, 1_800_000_000)
    c.request.return_value = reply(page(expired))
    with patch.object(ac.time, "time", return_value=1_800_000_000), pytest.raises(ac.StaleSelection):
        ac.respond(c, chosen, accept=True)

    def changed(*args, **kwargs):
        c.uid = 43
        return reply(page(row()))

    c.request.side_effect = changed
    with pytest.raises(ac.StaleSelection):
        ac.respond(c, chosen, accept=True)
    assert [call.args[0] for call in c.request.call_args_list] == [0x1411, 0x1411]


def test_registration_limits():
    assert ac.valid_nickname("שם")
    assert not ac.valid_nickname("X" * 11)
    assert not ac.valid_nickname("😀" * 10)
    assert not ac.valid_password("X" * 13)
    assert not ac.valid_password("a" * 5)


def test_notification_update_with_readback():
    from custom_components.switcher_cloud.notifications import preferences

    c = fake()
    c.get_devices.return_value = [{"DID": 321}]
    old, new = (struct.pack("<BHBHB", 2, 401, value, 402, 1) for value in (0, 1))
    c.request.side_effect = [reply(old, 0x1417), reply(cmd=0x1418), reply(new, 0x1417)]
    assert preferences(c, {"did": "321", "event": "on", "enabled": True}) == {
        "on": True,
        "off": True,
    }
    assert c.request.call_args_list[1].args == (0x1418, struct.pack("<IIBHB", 42, 321, 1, 401, 1))
    c.request.side_effect = [reply(old, 0x1417)]
    with pytest.raises(ac.StaleSelection):
        preferences(c, {"did": "321", "event": "up", "enabled": True})
    with pytest.raises(ac.StaleSelection):
        preferences(c, {"did": "9"})


def test_inbox_push_receipt_is_not_a_decision_or_a_request_response():
    from queue import Queue

    from custom_components.switcher_cloud.api import parse_packet

    c = SwitcherClient("test", "test")
    c._ready.set()
    c.session = 17
    c._pending[3] = queue = Queue()
    c._sock = sock = MagicMock()
    c._on_push = callback = MagicMock()
    packet = build_packet(0x1402, struct.pack("<III", 8, 2, 99), 3, c.session)
    c._dispatch(parse_packet(packet))
    assert queue.empty()
    callback.assert_called_once_with({"cmd": 0x1402, "unread": 2})
    ack = parse_packet(sock.sendall.call_args.args[0])
    assert ack == {"cmd": 0x1402, "serial": 3, "session": 17, "msg_type": 2,
                   "body": b"", "errcode": 0}
    c._dispatch(ack)
    c._dispatch(parse_packet(build_packet(0x1402, bytes(12), 3, 5)))
    sock.sendall.assert_called_once()
