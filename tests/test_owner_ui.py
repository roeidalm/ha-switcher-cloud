"""Exercise owner confirmation exclusively through simulated HA options flows."""

from __future__ import annotations

import base64
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util.read_only_dict import ReadOnlyDict
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import owner_ui
from custom_components.switcher_cloud.account import MEMBER
from custom_components.switcher_cloud.api import SwitcherClient, SwitcherConnectionError
from custom_components.switcher_cloud.const import DOMAIN
from custom_components.switcher_cloud.devices import PANEL_LINES, PRODUCTS

MAC = "02:00:00:00:00:07"
CONFIRM = {"device_mac": MAC, "present": True, "confirm": True}
OLD_MODELS = {"01A1", "01A7", "01A8", "030B", "030F", "0317"}
ROSTER = bytes([1]) + MEMBER.pack(71, b"user@example.invalid", b"Private", 1)


def _raw(code, **overrides):
    size = 65 if code in PANEL_LINES else (28 if code in OLD_MODELS else 32)
    if code.startswith("0C"):
        size = 9
    return [
        {
            "DID": 7, "UserType": 1, "DMAC": MAC, "OnlineStatus": 1, "DeviceType": code,
            "LineNo": n if kind else 0, "LineType": kind, "DeviceName": "Private",
            "WorkStatus": base64.b64encode(bytes(size)).decode(), "VisitPwd": "unused",
            **overrides,
        }
        for n, kind in enumerate(PANEL_LINES.get(code, (0,)), 1)
    ]


class _Simulation:
    """No socket implementation. Capture attempted writes even if their reply is lost."""

    def __init__(self, hass, code, *, released=False):
        self.entry = MockConfigEntry(
            domain=DOMAIN, unique_id="switcher_71", state=ConfigEntryState.LOADED
        )
        self.entry.add_to_hass(hass)
        self.options = hass.config_entries.options
        self.rows = _raw(code, OnlineStatus=int(not released))
        self.writes = []
        self.roster = ROSTER
        self.fail = None
        self.keep_online = False
        self.client = Mock(spec=SwitcherClient)
        self.client.uid = 71
        self.client.session = 66
        self.client.auth_error = None
        self.client.session_ready.return_value = True
        self.client.get_devices.side_effect = lambda: self.rows
        self.client.device_state.side_effect = SwitcherClient.device_state
        self.client.device_password.return_value = "synthetic"
        self.client.pwd_block.return_value = bytes(32)
        self.client.request.side_effect = self.respond
        self.co = SimpleNamespace(
            client=self.client, lan=SimpleNamespace(cloud_available=True), _command_locks={},
            config_entry=self.entry, last_update_success=True, _stopped=False,
            async_refresh=AsyncMock(side_effect=self.refresh),
        )
        self.refresh()
        self.entry.runtime_data = self.co

    def refresh(self):
        self.co.data = {
            SwitcherClient.state_key(row): SwitcherClient.device_state(row) for row in self.rows
        }

    def respond(self, cmd, body, **kwargs):
        if cmd == 0x1305:
            assert body == struct.pack("<I", 7)
            return {"cmd": cmd, "errcode": 0, "body": self.roster}
        self.writes.append((cmd, body, kwargs))
        if self.fail:
            raise self.fail
        if cmd in (0x1306, 0x1307) and not self.keep_online:
            self.rows = []
        return {"cmd": cmd, "errcode": 0, "body": b""}

    async def begin(self):
        start = await self.options.async_init(self.entry.entry_id)
        assert "owner_device" in start["menu_options"]
        return await self.options.async_configure(
            start["flow_id"], {"next_step_id": "owner_device"}
        )

    async def select(self, *, released=False):
        picker = await self.begin()
        assert picker.get("step_id") == "owner_device", picker
        fid = picker["flow_id"]
        modal = await self.options.async_configure(fid, {"device": "7", "already_reset": released})
        assert modal.get("step_id") == ("owner_release" if released else "owner_reset"), modal
        assert all(value not in str(modal) for value in (MAC, "Private", "synthetic"))
        return fid

    async def confirm(self, fid, **overrides):
        return await self.options.async_configure(fid, {**CONFIRM, **overrides})


@pytest.fixture(autouse=True)
def integration(enable_custom_integrations):
    pass


@pytest.mark.parametrize("code", PRODUCTS)
@pytest.mark.parametrize("release", [False, True])
async def test_two_separate_explicit_operations(hass, code, release):
    fake = _Simulation(hass, code, released=release)
    fid = await fake.select(released=release)
    fake.client.request.assert_not_called()
    fake.client.get_devices.assert_not_called()
    result = await fake.confirm(fid)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == ("owner_removed" if release else "owner_reset_sent")
    assert len(fake.writes) == 1
    cmd, body, kwargs = fake.writes[0]
    assert kwargs["relation_id"] == struct.pack("<I2x", 7)
    if release:
        assert cmd == (0x1306 if code in OLD_MODELS else 0x1307)
        assert body == struct.pack("<IBI", 71, 1, 7)
        fake.client.device_password.assert_not_called()
    else:
        assert cmd == 0x0F11
        assert body[:8] == struct.pack("<II", 7, 71)
        assert len(body) == 40
    assert not fake.entry.options


@pytest.mark.parametrize("change", [
    {"present": False}, {"confirm": False}, {"device_mac": ""}, {"device_mac": MAC + "!"},
    {"device_mac": "02:00:00:00:00:09"},
])
@pytest.mark.parametrize("release", [False, True])
async def test_no_network_if_confirmation_invalid(hass, change, release):
    fake = _Simulation(hass, "030B", released=release)
    result = await fake.confirm(await fake.select(released=release), **change)
    assert result["type"] is FlowResultType.ABORT
    fake.client.request.assert_not_called()
    fake.client.get_devices.assert_not_called()


@pytest.mark.parametrize("bad", ["guest", "partial", "route", "disconnected", "account", "expired"])
async def test_owner_picker_is_cached_and_fail_closed(hass, bad):
    fake = _Simulation(hass, "0F02")
    if bad == "guest":
        fake.rows[-1]["UserType"] = 2
    elif bad == "partial":
        fake.rows.pop()
    elif bad == "route":
        object.__setattr__(fake.entry, "options", ReadOnlyDict({"lan": {"7": {}}}))
    elif bad == "account":
        fake.client.uid = 72
    elif bad == "expired":
        fake.client.session_ready.return_value = False
    else:
        fake.co.lan.cloud_available = False
    fake.refresh()
    assert (await fake.begin())["type"] is FlowResultType.ABORT
    fake.client.request.assert_not_called()
    fake.client.get_devices.assert_not_called()


@pytest.mark.parametrize("bad", [
    "guest", "truncated", "roster", "guest_roster", "mac", "missing", "duplicate", "offline",
    "invalid", "active", "power", "no_password", "wrong_uid", "stale_lan", "malformed",
])
async def test_fresh_review_rejects_unavailable_or_changed_owner_target(hass, bad):
    fake = _Simulation(hass, "030B")
    fid = await fake.select()
    if bad == "guest":
        fake.rows[0]["UserType"] = 2
    elif bad == "truncated":
        fake.roster = ROSTER[:-1]
    elif bad == "roster":
        fake.roster = bytes([2]) + ROSTER[1:] + MEMBER.pack(72, b"other", b"name", 2)
    elif bad == "guest_roster":
        fake.roster = ROSTER[:-1] + bytes([2])
    elif bad == "mac":
        fake.rows[0]["DMAC"] = "02:00:00:00:00:08"
    elif bad == "missing":
        fake.rows = []
    elif bad == "duplicate":
        fake.rows *= 2
    elif bad == "offline":
        fake.rows[0]["OnlineStatus"] = 0
    elif bad == "no_password":
        fake.client.device_password.return_value = ""
    elif bad == "wrong_uid":
        fake.client.uid = 72
    elif bad == "stale_lan":
        object.__setattr__(fake.entry, "options", ReadOnlyDict({"lan": {"7": {}}}))
    elif bad == "malformed":
        fake.rows[0]["WorkStatus"] += "!"
    else:
        data = bytearray(28)
        data[2 if bad == "power" else 0] = 255 if bad == "invalid" else 1
        fake.rows[0]["WorkStatus"] = base64.b64encode(data).decode()
    assert (await fake.confirm(fid))["type"] is FlowResultType.ABORT
    assert not fake.writes


@pytest.mark.parametrize("code,offset", [("0321", 1), ("031F", 1), ("0E01", 3), ("0F09", 49), ("0C01", 3)])
async def test_never_treat_malformed_status_as_off(hass, code, offset):
    fake = _Simulation(hass, code)
    fid = await fake.select()
    raw = bytearray(base64.b64decode(fake.rows[-1]["WorkStatus"]))
    raw[offset] = 255
    fake.rows[-1]["WorkStatus"] = base64.b64encode(raw).decode()
    await fake.confirm(fid)
    assert not fake.writes


async def test_release_requires_offline_and_verified_absence(hass):
    fake = _Simulation(hass, "030B", released=True)
    fid = await fake.select(released=True)
    fake.rows[0]["OnlineStatus"] = 1
    await fake.confirm(fid)
    assert not fake.writes


async def test_retained_target_does_not_report_removal(hass):
    fake = _Simulation(hass, "030B", released=True)
    fake.keep_online = True
    result = await fake.confirm(await fake.select(released=True))
    assert result["reason"] == "owner_uncertain"
    assert len(fake.writes) == 1


async def test_expiring_confirmation_blocks_writes(hass, monkeypatch):
    fake = _Simulation(hass, "030B")
    monkeypatch.setattr(owner_ui, "time", SimpleNamespace(monotonic=lambda: 50))
    fid = await fake.select()
    monkeypatch.setattr(owner_ui, "time", SimpleNamespace(monotonic=lambda: 500))
    await fake.confirm(fid)
    assert not fake.writes


async def test_two_confirmations_do_not_replay_an_ambiguous_write(hass):
    fake = _Simulation(hass, "030B")
    fid = await fake.select()
    other = await fake.select()
    fake.fail = SwitcherConnectionError("timeout")
    result = await fake.confirm(fid)
    assert result["reason"] == "owner_uncertain"
    await fake.confirm(other)
    assert len(fake.writes) == 1


@pytest.mark.parametrize("change", ["lost_session", "lost_uid", "same_mac", "malformed_did"])
async def test_identity_must_survive_final_cloud_read(hass, change):
    fake = _Simulation(hass, "031F")
    fid = await fake.select()

    def devices():
        if change == "lost_session":
            fake.client.session += 1
        elif change == "lost_uid":
            fake.client.uid += 1
        elif change == "same_mac":
            return [*fake.rows, {**fake.rows[0], "DID": 9}]
        elif change == "malformed_did":
            return [*fake.rows, {**fake.rows[0], "DID": "007"}]
        return fake.rows

    fake.client.get_devices.side_effect = devices
    await fake.confirm(fid)
    assert not fake.writes


@pytest.mark.parametrize("bad", ["locked", "moving_up", "moving_down", "bad_position"])
async def test_shutter_cannot_reset_while_unsafe(hass, bad):
    fake = _Simulation(hass, "0F02")
    fid = await fake.select()
    raw = bytearray(base64.b64decode(fake.rows[-1]["WorkStatus"]))
    offset = {"locked": 1, "moving_up": 2, "moving_down": 3, "bad_position": 0}[bad]
    raw[33 + offset] = 1 if offset else 110
    fake.rows[-1]["WorkStatus"] = base64.b64encode(raw).decode()
    await fake.confirm(fid)
    assert not fake.writes
