"""Breeze remote search and supervised replacement for an existing 0E01."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from aioswitcher.api.remotes import BREEZE_REMOTE_DB_FPATH

from .account import StaleSelection, _uid, checked_request
from .account_actions import _profiles
from .api import SwitcherApiError, SwitcherClient
from .breeze import BreezeCommand
from .devices import Family, _head
from .lan_discovery import _mac

_MATCH = 0x1A03
_INFO = 0x1A04
_AC = 7
_ID = re.compile(r"[A-Za-z0-9_]{1,8}")
_MAX_JSON = 1024 * 1024


def _signal(value: str, *, maximum: int) -> bytes:
    if not 4 <= len(value) <= maximum * 2 or not re.fullmatch("[0-9A-Fa-f]+", value):
        raise ValueError("Invalid IR sample")
    return bytes.fromhex(value)


def _database():
    """Do not retain raw waveforms in memory or copy them into HA storage."""
    return json.loads(Path(BREEZE_REMOTE_DB_FPATH).read_text(encoding="utf-8"))


def search(
    query: str, code: str = "", vendor: set[str] | None = None,
    mode: str = "", swing: bool = False,
) -> dict:
    """Require an exact sample. A shared code can match more than one remote."""
    if not re.fullmatch("[A-Za-z0-9_]{0,8}", query):
        raise ValueError("Invalid remote filter")
    profiles = {
        k: v for k, v in _profiles().items()
        if _ID.fullmatch(k) and query.upper() in k.upper() and (vendor is None or k in vendor)
    }
    if mode or swing:
        profiles = {
            k: v for k, v in profiles.items()
            if any((not mode or mode == name) and (not swing or details.get("swing"))
                   for name, details in v["modes"].items())
        }
    if code:
        target = _signal(code, maximum=256).hex().upper()
        database = _database()
        profiles = {
            k: v for k, v in profiles.items()
            if any(w["HexCode"].upper() == target for w in database[k]["IRWaveList"])
        }
    return profiles


def _read(client, did, command, tail):
    return checked_request(
        client, command, struct.pack("<II", _uid(client), did) + tail,
        relation_id=struct.pack("<I2x", did),
    )


def _brand(item: dict) -> str:
    """Only a short display string from the vendor. Never infer a brand from the ID."""
    value = item.get("BrandName")
    if not isinstance(value, str) or not 0 < len(value) <= 64:
        return ""
    return "".join(c for c in value if c.isalnum() or c in " .-").strip()


def cloud_candidates(client, did: int, sample: str, brand: str = "") -> set[str]:
    """Match an already captured IRValueV2 payload, never a catalog HexCode."""
    if len(brand) > 64 or any(not c.isalnum() and c not in " .-" for c in brand):
        raise ValueError("Invalid manufacturer")
    raw = _signal(sample, maximum=2048)
    result = _read(client, did, _MATCH, struct.pack("<BIH", _AC, 0, len(raw)) + raw)
    # NVRemoteAnalyzeManager.dataParser0x1A03 skips the second byte.
    if len(result) < 4 or result[0] or len(result) != 4 + int.from_bytes(result[2:4], "little"):
        raise ValueError("Invalid IR match envelope")
    matches = json.loads(result[4:].decode("utf-8"))
    if not isinstance(matches, list) or len(matches) > 255:
        raise ValueError("Invalid IR match list")
    return {
        item["IRSetID"] for item in matches
        if isinstance(item, dict) and isinstance(item.get("IRSetID"), str)
        and _ID.fullmatch(item["IRSetID"])
        and (not brand or brand.casefold() in _brand(item).casefold())
    }


def _detail(result: bytes) -> dict:
    """0x1A04 is a length-prefixed zlib/gzip document. Reject excess data."""
    if len(result) < 4 or result[0] or len(result) != 3 + int.from_bytes(result[1:3], "little"):
        raise ValueError("Invalid profile envelope")
    z = zlib.decompressobj(47)
    try:
        raw = z.decompress(result[3:], _MAX_JSON + 1)
    except zlib.error:
        raise ValueError("Invalid compressed profile") from None
    if len(raw) > _MAX_JSON or not z.eof or z.unconsumed_tail or z.unused_data:
        raise ValueError("Truncated or oversized profile")

    def checked_object(pairs):
        parsed = dict(pairs)
        if len(pairs) != len(parsed):
            raise ValueError("Ambiguous profile")
        return parsed

    profile = json.loads(raw.decode("utf-8"), object_pairs_hook=checked_object)
    if not isinstance(profile, dict) or not profile:
        raise ValueError("Missing remote")
    return profile


def _wave(profile: dict, waves: str, key: str) -> bytes:
    keys = profile.get(waves)
    if not isinstance(keys, list) or not keys or len(keys) > 4096:
        raise ValueError("Invalid wave catalog")
    wave, = [row for row in keys if row["Key"] == key]
    para = wave.get("Para") or profile.get("ProtocolPara")
    signal = wave.get("HexCode")
    if not isinstance(para, str) or not re.fullmatch(r"[A-Za-z0-9|,\[\]]{1,256}", para):
        raise ValueError("Unsupported IR parameters")
    _signal(signal, maximum=256)
    return f"{para}|{signal}".encode("ascii")


# The installed remote library maps ar/ah to cool/heat, and f1 to low fan.
# Use only exact key matches from the two catalogs. No free-form IR commands.
_TRIALS = {"cool": "ar24_f1", "heat": "ah24_f1"}


@dataclass(frozen=True, repr=False)
class Binding:
    code: str
    off: bytes
    analysis: bytes
    toggle: bool
    brand: str
    trials: dict[str, bytes]

    def body(self, did, uid, pwd_block, operation):
        if len(pwd_block) != 32:
            raise ValueError("Invalid credential size")
        if operation == "test" or operation in _TRIALS:
            signal = self.off if operation == "test" else self.trials[operation]
            return BreezeCommand(bytes(4) + signal, {}).body(did, uid, pwd_block)
        if operation != "bind":
            raise ValueError("Unknown operation")
        prefix = struct.pack("<B8sHH", _AC, self.code.encode(), len(self.off), len(self.analysis))
        payload = prefix + self.off + self.analysis
        return bytes(_head(did, uid, pwd_block, 8, len(payload))) + payload


def load_binding(client, did: int, code: str) -> Binding:
    """Both catalogs must agree on remote ID, power behavior and the OFF key."""
    if not _ID.fullmatch(code) or code not in _profiles():
        raise ValueError("Unknown profile")
    local = _database()[code]
    kind = local["OnOffType"]
    if (
        local["IRSetID"] != code or type(kind) is not int or kind not in (0, 1)
        or _profiles()[code]["power_toggle"] is not bool(kind)
    ):
        raise ValueError("Unrecognized power behavior")
    off = _wave(local, "IRWaveList", "off")
    cloud = _detail(_read(client, did, _INFO, struct.pack("<8s", code.encode())))
    if (
        cloud.get("IRSetID") != code or str(cloud.get("IRDeviceType")) != str(_AC)
        or str(cloud.get("OnOffType")) != str(kind) or _wave(cloud, "IRKeyList", "off") != off
    ):
        raise ValueError("Vendor and local profile disagree")
    # The app substitutes an empty string for an explicitly empty analysis field.
    analysis = cloud["LocalAnalysePara"]
    if not isinstance(analysis, str) or not re.fullmatch("[0-9A-Fa-f]{0,2048}", analysis):
        raise ValueError("Unsupported local analysis")
    trials = {}
    for mode, command in _TRIALS.items():
        if mode not in _profiles()[code]["modes"]:
            continue
        try:
            local_signal = _wave(local, "IRWaveList", command)
            cloud_signal = _wave(cloud, "IRKeyList", command)
        except (ValueError, LookupError, TypeError):
            continue
        if local_signal == cloud_signal and local_signal != off:
            trials[mode] = local_signal
    return Binding(code, off, bytes.fromhex(analysis), bool(kind), _brand(cloud), trials)


def identity(st: dict) -> tuple:
    did, mac = st.get("did_int"), _mac(st.get("dmac"))
    if (
        type(did) is not int or not 0 < did <= 0xFFFFFFFF or not mac
        or st.get("family") != Family.AIRCON or str(st.get("device_type")).upper() != "0E01"
        or any(type(st.get(k, 0)) is not int or st.get(k, 0) for k in ("line_no", "line_type"))
        or not isinstance(st.get("remote_id"), str)
        or (st["remote_id"] and not _ID.fullmatch(st["remote_id"]))
        or st.get("owner") is not True or st.get("online") is not True
    ):
        raise StaleSelection
    return did, mac, st["remote_id"]


def check_target(co, key, target):
    row = co.require_device(key)
    if (
        identity(row) != target or key != str(target[0]) or not co.lan.cloud_available
        or row.get("cloud_online") is False or row.get("control_mode") == "local"
        or co.lan.bindings.get(key, {}).get("mode") == "local"
    ):
        raise StaleSelection
    return row


def _inventory(client, target):
    matches = []
    for row in client.get_devices():
        if not isinstance(row, dict) or type(row.get("DID")) not in (int, str):
            raise StaleSelection
        did = int(row["DID"])
        if not 0 < did <= 0xFFFFFFFF or str(did) != str(row["DID"]):
            raise StaleSelection
        if did == target[0]:
            for field in ("LineNo", "LineType"):
                value = row.get(field, 0)
                if type(value) not in (int, str) or str(value) != "0":
                    raise StaleSelection
            matches.append(row)
        elif _mac(row.get("DMAC")) == target[1]:
            raise StaleSelection
    if len(matches) != 1 or len(base64.b64decode(matches[0]["WorkStatus"], validate=True)) not in (30, 32):
        raise StaleSelection
    return SwitcherClient.device_state(matches[0])


def _owned_request(client, target, uid, session, action, *args):
    """Guard sample disclosure and metadata reads against ownership and session drift."""
    if (_uid(client) != uid or client.session != session or not client.session_ready()
            or identity(_inventory(client, target)) != target
            or _uid(client) != uid or client.session != session or not client.session_ready()):
        raise StaleSelection
    return action(client, target[0], *args)


def _retire(co, key, target):
    """Neither a stale cloud poll nor an outage snapshot may authorize the old remote."""
    def revoke(rows):
        if not rows or key not in rows:
            return False
        st = rows[key]
        if st.get("did_int") != target[0] or _mac(st.get("dmac")) != target[1]:
            return False
        rows[key] = {
            **st, "online": False, "cloud_online": False, "state_source": "unavailable",
            "remote_id": None, "on": None, "device_pwd": None,
        }
        return True

    def clear_local():
        if co.lan.account is not None:
            co.lan.account.pop(key, None)
        co.lan._latest.pop(key, None)

    def discard_pending(future):
        if not future.cancelled() and future.exception() is None:
            revoke(future.result())
        clear_local()

    pending = co._poll_future
    if pending is not None:
        if pending.done():
            discard_pending(pending)
        else:
            pending.add_done_callback(discard_pending)
    rows = dict(co.data or {})
    affected = revoke(rows)
    clear_local()
    if affected and not co._stopped:
        co.data = rows
        co.async_update_listeners()


def _submit(client, did, body, uid, session, deadline, clock):
    if (
        _uid(client) != uid or client.session != session or not client.session_ready()
        or (deadline is not None and clock() >= deadline)
    ):
        raise StaleSelection
    client.send_control(body, did)


async def apply(
    co, key, target, code, operation, uid, *, deadline=None,
    confirm_toggle=False, confirm_running=False, reviewed: Binding | None = None,
    reviewed_session=None,
):
    """One explicit request. Never retry a test or binding after an ambiguous response."""
    if operation not in ("test", "bind", *_TRIALS) or (operation == "bind" and target[2] == code):
        raise StaleSelection
    did = target[0]
    client = co.client
    session = client.session
    if reviewed_session is not None and session != reviewed_session:
        raise StaleSelection
    execute = co.hass.async_add_executor_job

    def current():
        if (client is not co.client or uid != _uid(client) or session != client.session
                or (deadline is not None and co.hass.loop.time() >= deadline)):
            raise StaleSelection
        return check_target(co, key, target)

    async with co._command_locks.setdefault(key, asyncio.Lock()):
        current()
        binding = await execute(load_binding, client, did, code)
        running = operation in _TRIALS or (binding.toggle and operation == "test")
        if (
            (reviewed is not None and binding != reviewed)
            or (binding.toggle and (confirm_toggle is not True or reviewed is None))
            or (running and (confirm_running is not True or reviewed is None))
            or (operation in _TRIALS and operation not in binding.trials)
        ):
            raise StaleSelection
        current()
        fresh = await execute(_inventory, client, target)
        row = current()
        if identity(fresh) != target or binding.code != code:
            raise StaleSelection
        if (
            fresh.get("isdelay") != 0 or type(fresh.get("on")) is not bool
            or (operation == "bind" and (fresh["on"] or row.get("on") is not False))
            or (running and (not fresh["on"] or row.get("on") is not True))
        ):
            raise StaleSelection
        body = binding.body(did, uid, client.pwd_block(row["device_pwd"]), operation)
        verified = False
        try:
            await execute(_submit, client, did, body, uid, session, deadline, co.hass.loop.time)
            if operation != "bind":
                # The ACK cannot establish the physical state or current IR profile.
                return
            for pause in (0.4, 1.5):
                await asyncio.sleep(pause)
                if co.client is not client or uid != _uid(client) or co._stopped:
                    break
                refreshed = await execute(_inventory, client, target)
                updated = identity(refreshed)
                if updated[:2] != target[:2] or client is not co.client or uid != _uid(client):
                    break
                if updated[2] == code:
                    # Publish only this confirmed device. A stale profile is unsafe
                    # for subsequent commands queued behind the binding lock.
                    cached = co.require_device(key)
                    if identity(cached) not in (target, updated):
                        break
                    if identity(cached) == target:
                        confirmed = {**cached, **refreshed, "state_source": "cloud"}
                        co.async_set_updated_data({**co.data, key: confirmed})
                    verified = True
                    return
            raise SwitcherApiError("Breeze binding could not be verified")
        finally:
            if not verified:
                _retire(co, key, target)
