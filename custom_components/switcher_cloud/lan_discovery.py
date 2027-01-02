"""One-shot passive LAN discovery for a device selected in the options flow."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import suppress
from socket import (
    AF_INET,
    IP_ADD_MEMBERSHIP,
    IPPROTO_IP,
    SO_REUSEADDR,
    SOCK_DGRAM,
    SOL_SOCKET,
    inet_aton,
    socket,
)

from aioswitcher.bridge import (
    SWITCHER_UDP_PORT_TYPE2,
    SWITCHER_UDP_PORT_TYPE2_NEW_VERSION,
    DatagramParser,
    SwitcherBridge,
    UdpClientProtocol,
)
from aioswitcher.device import SwitcherBase
from homeassistant.core import HomeAssistant, callback

from .devices import model_code
from .lan_config import MODELS, SL04, valid_host

_LISTEN_SECONDS = 6


def _mac(value: object) -> str | None:
    """Normalize a unicast MAC without discarding arbitrary punctuation."""
    if not isinstance(value, str):
        return None
    value = value.lower()
    if re.fullmatch(r"[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}", value):
        value = value.replace(":", "").replace("-", "")
    elif re.fullmatch(r"(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}", value):
        value = value.replace(".", "")
    if not re.fullmatch("[0-9a-f]{12}", value) or value == "000000000000" or int(value[:2], 16) & 1:
        return None
    return value


async def _listen_sl04(mac: str, offer: Callable[[str, str, str], None]) -> None:
    """Use 6.8's listener primitives for the SL04 recognized natively in 6.9."""

    def received(data: bytes, host: str) -> None:
        # Mirrors 6.9 DatagramParser.get_device_type and its Light SL04 branch.
        # Only the address and ID are offered, never a trusted state or a token.
        if len(data) != 207 or data[74:76].hex().upper() != SL04.hex_rep.upper():
            return
        parser = DatagramParser(data)
        if parser.is_switcher_originator() and _mac(parser.get_mac_type2()) == mac:
            offer(host, parser.get_device_id(), parser.get_device_key())

    await listen_type2(received)


async def listen_type2(received: Callable[[bytes, str], None]) -> None:
    """Bind only for the requested discovery window. Never send a device probe."""
    transports = []
    try:
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(2):
            for port in (SWITCHER_UDP_PORT_TYPE2, SWITCHER_UDP_PORT_TYPE2_NEW_VERSION):
                sock = socket(AF_INET, SOCK_DGRAM)
                try:
                    sock.setblocking(False)
                    sock.setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)
                    sock.bind(("0.0.0.0", port))
                    if port == SWITCHER_UDP_PORT_TYPE2_NEW_VERSION:
                        # Same optional multicast subscription as aioswitcher 6.9.
                        with suppress(OSError):
                            membership = inet_aton("239.145.145.145") + bytes(4)
                            sock.setsockopt(IPPROTO_IP, IP_ADD_MEMBERSHIP, membership)
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda: UdpClientProtocol(received), sock=sock
                    )
                except BaseException:
                    sock.close()
                    raise
                transports.append(transport)
        await asyncio.sleep(_LISTEN_SECONDS)
    finally:
        for transport in transports:
            transport.close()


async def discover(hass: HomeAssistant, st: dict) -> dict[str, str] | None:
    """Suggest one unambiguous LAN endpoint without querying or logging into a device."""
    mac = _mac(st.get("dmac"))
    model = MODELS.get(model_code(st.get("device_type")) or "")
    if not mac or not model or hass.is_stopping:
        return None

    match: dict[str, str] | None = None
    ambiguous = False

    @callback
    def offer(host: str, device_id: str, device_key: str) -> None:
        nonlocal match, ambiguous
        if (
            ambiguous
            or not valid_host(host)
            or not isinstance(device_id, str)
            or not re.fullmatch("[0-9a-fA-F]{6}", device_id)
            or not isinstance(device_key, str)
            or not re.fullmatch("[0-9a-fA-F]{2}", device_key)
        ):
            return
        endpoint = {
            "host": host,
            "device_id": device_id.lower(),
            "device_key": device_key.lower(),
        }
        if match is not None and match != endpoint:
            ambiguous = True
        else:
            match = endpoint

    @callback
    def receive(device: SwitcherBase) -> None:
        if device.device_type == model and _mac(device.mac_address) == mac:
            offer(device.ip_address, device.device_id, device.device_key)

    # switcher_kis has no public discovery lookup. Listen for the whole window
    # so a second, conflicting broadcast cannot silently select the wrong host.
    try:
        if model is SL04:
            await _listen_sl04(mac, offer)
        else:
            bridge = SwitcherBridge(receive)
            try:
                async with asyncio.timeout(2):
                    await bridge.start()
                await asyncio.sleep(_LISTEN_SECONDS)
            finally:
                # start() binds several ports and can fail after a partial bind.
                await bridge.stop()
    except OSError:
        return None
    return None if ambiguous or hass.is_stopping else match
