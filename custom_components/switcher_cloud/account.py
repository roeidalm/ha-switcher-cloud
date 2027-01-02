"""Account operations on the Switcher session. Keep inbox text out of HA states."""

from __future__ import annotations

import re
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any

from .api import (
    CONNECT_TIMEOUT,
    DUID,
    HOST,
    PORT,
    SwitcherApiError,
    SwitcherClient,
    _login_body,
    parse_packet,
)

REGISTER = 0x1101
RESET_EMAIL = 0x1106
RESET_PASSWORD = 0x1105
REPORT_NICKNAME = 0x1202
UNREAD = 0x1411
RESPOND = 0x1403
SHARE = 0x1301
USERS = 0x1305
REVOKE = 0x1302
LEAVE = 0x1306

# AppDelegate.showMsgInWindowWitModel presents the two-button dialog only for this type.
SHARE_INVITE = 108
ACCEPT = 4
DECLINE = 5
INBOX_HEADER = struct.Struct("<HI")
MESSAGE = struct.Struct("<IHBBI50sBBIIIB20sBH")
MEMBER = struct.Struct("<I32s32sB")


class StaleSelection(SwitcherApiError):
    """A previously shown invitation, user or device is no longer actionable."""


class Rejected(SwitcherApiError):
    """Do not include request/response bodies in errors."""

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(f"Switcher error {code}")


def _checked(reply: dict, command: int) -> bytes:
    if reply.get("cmd") != command or type(reply.get("errcode")) is not int:
        raise SwitcherApiError("Unexpected response to account request")
    if reply["errcode"]:
        raise Rejected(reply["errcode"])
    if not isinstance(reply.get("body"), bytes):
        raise SwitcherApiError("Invalid account reply")
    return reply["body"]


def checked_request(client: SwitcherClient, cmd: int, body: bytes, **kwargs: Any) -> bytes:
    """Normal business header (no relation) unless explicitly specified."""
    params = {"encrypted": False, "relation_id": DUID, **kwargs}
    return _checked(client.request(cmd, body, **params), cmd)


def _text(raw: bytes) -> str:
    return " ".join(raw.split(b"\0", 1)[0].decode("utf-8", "replace").split())


def _field(value: str) -> bytes:
    """Switcher legacy text fields use GB18030, unlike UTF-8 login credentials."""
    raw = value.encode("gb18030")
    if not raw or len(raw) > 32 or b"\0" in raw:
        raise ValueError("Invalid text field")
    return raw.ljust(32, b"\0")


def valid_nickname(name: str) -> bool:
    return (
        1 <= len(name.encode("utf-16-le")) // 2 <= 10
        and len(name.encode("gb18030")) <= 32
        and name.isprintable()
    )


def valid_email(value: str) -> bool:
    return (
        bool(re.fullmatch(r"[^@\s\x00]+@[^@\s\x00]+\.[^@\s\x00]+", value))
        and len(value.encode()) <= 32
        and len(value.encode("gb18030")) <= 32
    )


def valid_password(password: str) -> bool:
    return (
        6 <= len(password.encode("utf-16-le")) // 2 <= 12
        and len(password.encode()) <= 32
        and "\0" not in password
    )


def _registration_body(account: str, password: str, name: str) -> bytes:
    """Same client descriptor and email login fields, then registration details."""
    if not (valid_password(password) and valid_nickname(name.strip()) and "@" in account):
        raise ValueError("Invalid registration details")
    # No verification code or push token on email sign-up. Area code for Israel.
    return (
        _login_body(account, password, 0)[:110]
        + bytes(6 + 32)
        + struct.pack("<H", 972)
        + _field(name.strip())
    )


def register_account(account: str, password: str, name: str) -> None:
    """Single pre-login transaction. Never retry registration on a lost reply."""
    _prelogin(REGISTER, _registration_body(account, password, name))


def request_reset_code(account: str) -> None:
    """Request one verification message by email for the IL service."""
    if not valid_email(account):
        raise ValueError("Invalid email")
    _prelogin(RESET_EMAIL, struct.pack("<BBH32s", 2, 2, 972, _field(account)))


def reset_password(account: str, code: str, password: str) -> None:
    """Submit the user's email code and replacement password exactly once."""
    if not (valid_email(account) and re.fullmatch("[0-9]{6}", code) and valid_password(password)):
        raise ValueError("Invalid reset fields")
    body = struct.pack("<B32s32s6s", 2, account.encode(), password.encode(), code.encode())
    _prelogin(RESET_PASSWORD, body)


def _prelogin(command: int, body: bytes) -> None:
    """One pre-login exchange. Do not retain the supplied credentials or retry."""
    client = SwitcherClient("", "")
    try:
        client._sock = socket.create_connection((HOST, PORT), timeout=CONNECT_TIMEOUT)
        serial = client._raw_send(command, body, version=b"\x02\x32", control=0x0100)
        reply = parse_packet(client._recv_packet())
        if reply["serial"] != serial:
            raise SwitcherApiError("Unexpected account response")
        _checked(reply, command)
    finally:
        client.close()


@dataclass(frozen=True)
class Invitation:
    message_id: int
    title: str
    content: str
    created: int
    reference: int

    @property
    def label(self) -> str:
        return f"{self.title[:60]} {self.content[:180]} (#{self.message_id})".strip()


@dataclass(frozen=True)
class InboxRow:
    """Wire metadata kept separately from the user-visible invitation."""

    offer: Invitation
    kind: int
    state: int
    result: int
    effective: int
    expiry: int

    @property
    def is_share(self) -> bool:
        return self.kind == SHARE_INVITE

    @property
    def resolved(self) -> bool:
        return self.state in (ACCEPT, DECLINE) or self.result in (ACCEPT, DECLINE)

    @property
    def actionable(self) -> bool:
        # State 2 can indicate receipt or reading without a sharing decision.
        return self.is_share and not self.resolved

    @property
    def expires_at(self) -> int | None:
        """Only interpret plausible absolute Unix timestamps as server deadlines."""
        return self.expiry if self.expiry >= 1_000_000_000 else None


def parse_rows(body: bytes) -> tuple[list[InboxRow], int]:
    """Decode the whole page before filtering. Reject incomplete or ambiguous records."""
    if len(body) < INBOX_HEADER.size:
        raise SwitcherApiError("Truncated inbox header")
    count, remaining = INBOX_HEADER.unpack_from(body)
    offset = INBOX_HEADER.size
    rows = []
    seen = set()
    for _ in range(count):
        if len(body) - offset < MESSAGE.size:
            raise SwitcherApiError("Truncated inbox record")
        (
            mid, kind, _, _, ref, title, state, effective, expiry, created, _, result,
            _, url_len, content_len,
        ) = MESSAGE.unpack_from(body, offset)
        start = offset + MESSAGE.size + url_len
        offset = start + content_len
        if len(body) < offset or mid in seen or not mid:
            raise SwitcherApiError("Invalid inbox record")
        seen.add(mid)
        offer = Invitation(mid, _text(title), _text(body[start:offset]), created, ref)
        rows.append(InboxRow(offer, kind, state, result, effective, expiry))
    if offset != len(body):
        # A count of zero followed by unparsed rows is not an empty inbox.
        raise SwitcherApiError("Unexpected trailing inbox data")
    return rows, remaining


def parse_inbox(body: bytes) -> tuple[list[Invitation], int]:
    """Return the pending sharing invitations from one page."""
    rows, remaining = parse_rows(body)
    return [row.offer for row in rows if row.actionable], remaining


def _uid(client: SwitcherClient) -> int:
    uid = client.uid
    if type(uid) is not int or not 0 < uid <= 0xFFFFFFFF:
        raise SwitcherApiError("Account is reconnecting")
    return uid


def fetch_page(client: SwitcherClient, limit: int = 10) -> bytes:
    """Return a single checked response body, including its original count header."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid inbox page size")
    return checked_request(client, UNREAD, struct.pack("<IIB", _uid(client), 0, limit))


def invitations(client: SwitcherClient) -> tuple[list[Invitation], int]:
    """List offers without sending a message update. Keep the first page on expansion."""
    rows, remaining = parse_rows(fetch_page(client))
    if remaining:
        # The server may omit already delivered messages in a second response.
        try:
            more, remaining = parse_rows(fetch_page(client, min(100, remaining + 10)))
        except Rejected:
            pass
        else:
            rows.extend(more)
    # An expanded reply cannot revive a resolved, expired or replaced message.
    now = time.time()
    offers: dict[int, Invitation] = {}
    blocked: set[int] = set()
    for row in rows:
        mid = row.offer.message_id
        if (
            not row.actionable
            or (row.expires_at is not None and row.expires_at <= now)
            or (mid in offers and offers[mid] != row.offer)
        ):
            blocked.add(mid)
        offers[mid] = row.offer
    return [offer for mid, offer in offers.items() if mid not in blocked], remaining


def respond(client: SwitcherClient, selected: Invitation, *, accept: bool) -> None:
    """Verify against the current account inbox immediately before responding."""
    uid = _uid(client)
    current, _ = invitations(client)
    if uid != _uid(client) or selected not in current:
        raise StaleSelection
    send_decision(client, selected, accept=accept)


def send_decision(client: SwitcherClient, selected: Invitation, *, accept: bool) -> None:
    """Send one explicit decision after the caller verifies the account and offer."""
    mid = selected.message_id
    if type(mid) is not int or not 0 < mid <= 0xFFFFFFFF or type(accept) is not bool:
        raise StaleSelection
    payload = struct.pack("<IHIB", _uid(client), 1, mid, ACCEPT if accept else DECLINE)
    checked_request(client, RESPOND, payload)


def _require_role(client: SwitcherClient, uid: int, dids: tuple[int, ...], role: int) -> None:
    """A physical device must have the expected role on every listed circuit."""
    if not 1 <= len(dids) <= 255 or any(type(d) is not int or not 0 < d <= 0xFFFFFFFF for d in dids):
        raise StaleSelection
    wanted = {str(did) for did in dids}
    if len(wanted) != len(dids):
        raise StaleSelection
    seen = set()
    for row in client.get_devices():
        if not isinstance(row, dict):
            raise StaleSelection
        did = str(row.get("DID"))
        if did in wanted:
            if str(row.get("UserType")) != str(role):
                raise StaleSelection
            seen.add(did)
    if seen != wanted or _uid(client) != uid:
        raise StaleSelection


def share(client: SwitcherClient, did: int, email: str) -> None:
    """Issue one invitation for exactly one administrator-owned device."""
    share_many(client, (did,), email)


def share_many(client: SwitcherClient, dids: tuple[int, ...], email: str) -> None:
    """Send a single batch for a single recipient, after validating all devices."""
    if not valid_email(email):
        raise StaleSelection
    uid = _uid(client)
    _require_role(client, uid, dids, 1)
    payload = struct.pack(f"<IB32sB{len(dids)}I", uid, 3, _field(email), len(dids), *dids)
    checked_request(client, SHARE, payload, encrypted=True, version=b"\x02\x32", control=0x0100)


def set_nickname(client: SwitcherClient, nickname: str) -> None:
    """Change only the signed-in user's display name (type 2, UTF-8)."""
    _uid(client)
    if not valid_nickname(nickname) or nickname != nickname.strip():
        raise StaleSelection
    name = nickname.encode()
    payload = struct.pack("<BIH", 2, int(time.time()), len(name)) + name
    checked_request(client, REPORT_NICKNAME, payload, encrypted=True, version=b"\x02\x32", control=0x0100)


@dataclass(frozen=True)
class Member:
    uid: int
    account: str
    nickname: str
    role: int


def members(client: SwitcherClient, did: int) -> list[Member]:
    """Only the administrator may list all users in the HA interface."""
    uid = _uid(client)
    _require_role(client, uid, (did,), 1)
    return _roster(client, uid, did)


def _roster(client: SwitcherClient, uid: int, did: int) -> list[Member]:
    body = checked_request(
        client, USERS, struct.pack("<I", did), relation_id=struct.pack("<I2x", client.session)
    )
    if _uid(client) != uid:
        raise StaleSelection
    if not body or len(body) != 1 + body[0] * MEMBER.size:
        raise SwitcherApiError("Invalid user list")
    users = [
        Member(uid, _text(email), _text(name), role)
        for uid, email, name, role in MEMBER.iter_unpack(body[1:])
    ]
    if len({user.uid for user in users}) != len(users):
        raise StaleSelection
    return users


def leave_shared(client: SwitcherClient, did: int) -> None:
    """Leave as a verified guest. No owner removal, recovery or reset path."""
    uid = _uid(client)
    _require_role(client, uid, (did,), 2)
    users = _roster(client, uid, did)
    owners = [user.uid for user in users if user.role == 1]
    if (
        len(owners) != 1 or not owners[0] or owners[0] == uid
        or not any(user.uid == uid and user.role == 2 for user in users)
    ):
        raise StaleSelection
    _require_role(client, uid, (did,), 2)
    checked_request(
        client, LEAVE, struct.pack("<IBI", uid, 1, did), relation_id=struct.pack("<I2x", did)
    )


def revoke(client: SwitcherClient, did: int, target: Member) -> None:
    """Only a visible guest can be removed. Never remove the owner or self."""
    if (
        not target.uid
        or target.uid == client.uid
        or target.role == 1
        or target not in members(client, did)
    ):
        raise StaleSelection
    checked_request(
        client,
        REVOKE,
        struct.pack("<IIBI", client.uid, did, 1, target.uid),
        relation_id=struct.pack("<I2x", client.session),
    )
