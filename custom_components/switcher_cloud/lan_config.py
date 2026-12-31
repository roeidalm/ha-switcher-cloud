"""Shared validation for manual, discovered and previously saved LAN endpoints."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network

from aioswitcher.device import DeviceCategory, DeviceType

PRIVATE_NETWORKS = tuple(
    IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


@dataclass(frozen=True, slots=True)
class _SL04Model:
    """The 0F09 metadata from aioswitcher 6.9 for hosts still using 6.8."""

    value: str = "Switcher Light SL04"
    hex_rep: str = "0f09"
    protocol_type: int = 2
    category: DeviceCategory = DeviceCategory.LIGHT
    token_needed: bool = True


LanModel = DeviceType | _SL04Model
SL04 = _SL04Model()
MODELS: dict[str, LanModel] = {model.hex_rep.upper(): model for model in DeviceType}
MODELS.setdefault(SL04.hex_rep.upper(), SL04)


def valid_host(host: object) -> bool:
    """Use literal RFC 1918 IPv4 hosts, excluding common subnet and broadcast addresses."""
    if not isinstance(host, str) or len(host) > 15:
        return False
    try:
        address = IPv4Address(host)
    except ValueError:
        return False
    return address.packed[-1] not in (0, 255) and any(address in net for net in PRIVATE_NETWORKS)


def _token_format(token: object) -> bool:
    """Check the encoded block format locally. Only the device can confirm access."""
    if not isinstance(token, str) or not 24 <= len(token) <= 1024:
        return False
    try:
        data = base64.b64decode(token, validate=True)
    except ValueError:
        return False
    return len(data) % 16 == 0 and base64.b64encode(data).decode("ascii") == token


def endpoint_errors(config: dict, model: LanModel) -> dict[str, str]:
    """Return field-specific errors without embedding submitted values."""
    errors = {}
    if not valid_host(config.get("host")):
        errors["host"] = "lan_host"
    device_id = config.get("device_id")
    if not isinstance(device_id, str) or not re.fullmatch("[0-9a-fA-F]{6}", device_id):
        errors["device_id"] = "lan_id"
    key = config.get("device_key")
    if model.protocol_type == 1:
        if not isinstance(key, str) or not re.fullmatch("[0-9a-fA-F]{2}", key):
            errors["device_key"] = "lan_key"
    elif key != "00":
        errors["device_key"] = "lan_key"
    token = config.get("token")
    if not (_token_format(token) if model.token_needed else token is None):
        errors["token"] = "lan_token"
    return errors


def valid_config(config: dict) -> bool:
    """Fail closed on malformed stored settings before any local connection."""
    if not isinstance(config, dict):
        return False
    code = config.get("model")
    model = MODELS.get(code) if isinstance(code, str) else None
    return (
        model is not None
        and config.get("mode") in ("prefer_local", "local")
        and isinstance(config.get("dmac"), str)
        and not endpoint_errors(config, model)
    )
