"""Manual 0F09 transport for hosts pinned to aioswitcher 6.8.

The 6.9 SL04 addition maps four consecutive light circuits to indices 0..3
and adds the model to DeviceType. Both versions ship the same public packet
templates, login and state parsers, and token/framing helpers. Use those here
without passing a substitute device model to 6.8's three-line dispatcher.
"""

from __future__ import annotations

from asyncio import IncompleteReadError, open_connection
from dataclasses import dataclass, field
from socket import AF_INET
from typing import Self

from aioswitcher.api import SWITCHER_TCP_PORT_TYPE2, packets
from aioswitcher.api.messages import (
    StateMessageParser,
    SwitcherBaseResponse,
    SwitcherLoginResponse,
)
from aioswitcher.device import DeviceState
from aioswitcher.device.tools import (
    convert_token_to_packet,
    current_timestamp_to_hexadecimal,
    set_message_length,
    sign_packet_with_crc_key,
)

from .lan_config import SL04, endpoint_errors


@dataclass(frozen=True, slots=True)
class _LightState:
    unparsed_response: bytes = field(repr=False)
    state: DeviceState

    @property
    def successful(self) -> bool:
        return bool(self.unparsed_response)


def _check_index(index: int) -> None:
    if type(index) is not int or not 0 <= index < 4:
        raise ValueError("Invalid Switcher SL04 circuit")


class SL04Client:
    """One authenticated read or write. LanRouter supplies timeouts and verification."""

    def __init__(self, host: str, device_id: str, token: str | None) -> None:
        endpoint = {"host": host, "device_id": device_id, "device_key": "00", "token": token}
        if not token or endpoint_errors(endpoint, SL04):
            raise ValueError("Invalid Switcher SL04 endpoint")
        self._host = host
        self._device_id = device_id
        self._token = convert_token_to_packet(token)
        if not self._token:
            raise ValueError("Missing Switcher SL04 token")

    async def __aenter__(self) -> Self:
        self._reader, self._writer = await open_connection(
            host=self._host, port=SWITCHER_TCP_PORT_TYPE2, family=AF_INET
        )
        return self

    async def __aexit__(self, *_exc) -> None:
        self._writer.close()
        await self._writer.wait_closed()

    async def _exchange(self, packet: str) -> bytes:
        """Read exactly one bounded frame, including fragmented TCP replies."""
        self._writer.write(bytes.fromhex(sign_packet_with_crc_key(set_message_length(packet))))
        await self._writer.drain()
        try:
            header = await self._reader.readexactly(4)
            length = int.from_bytes(header[2:4], "little")
            # Header through session ID + trailing checksums; aioswitcher's
            # receive buffer for a single response is 1024 bytes.
            if header[:2] != b"\xfe\xf0" or not 16 <= length <= 1024:
                raise ValueError("Invalid Switcher SL04 reply")
            return header + await self._reader.readexactly(length - 4)
        except IncompleteReadError:
            raise ValueError("Incomplete Switcher SL04 reply") from None

    async def _session(self) -> tuple[str, str]:
        timestamp = current_timestamp_to_hexadecimal()
        await self._exchange(
            packets.LOGIN_TOKEN_PACKET_TYPE2.format(self._token, timestamp, self._device_id)
        )
        reply = await self._exchange(
            packets.LOGIN2_TOKEN_PACKET_TYPE2.format(self._device_id, timestamp, self._token)
        )
        login = SwitcherLoginResponse(reply)
        if not login.successful or len(login.session_id) != 8:
            raise RuntimeError("Switcher SL04 login failed")
        return timestamp, login.session_id

    async def get_light_state(self, index: int = 0) -> _LightState:
        _check_index(index)
        timestamp, session = await self._session()
        raw = await self._exchange(
            packets.GET_STATE_PACKET2_TYPE2.format(session, timestamp, self._device_id)
        )
        offset = 76 + index * 16
        if len(raw) < offset + 5 or raw[offset] not in (0, 1):
            raise ValueError("Invalid Switcher SL04 light state")
        return _LightState(raw, StateMessageParser(raw).get_light_state(index))

    async def set_light(self, command: DeviceState, index: int = 0) -> SwitcherBaseResponse:
        _check_index(index)
        if not isinstance(command, DeviceState):
            raise TypeError("Invalid Switcher SL04 target")
        timestamp, _session = await self._session()
        raw = await self._exchange(
            packets.GENERAL_TOKEN_COMMAND.format(
                timestamp, self._device_id, self._token, packets.SET_LIGHT_PRECOMMAND,
                f"{index + 1:02x}{command.value}",
            )
        )
        return SwitcherBaseResponse(raw)
