"""Breeze matching with synthetic server replies and no connected equipment."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import breeze_match as bm
from custom_components.switcher_cloud.account import StaleSelection
from custom_components.switcher_cloud.api import SwitcherApiError, SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

CODE = "DEMO0002"
OLD = "DEMO0001"
TARGET = (9, "02123456789a", OLD)
UID = 31
WAVE = {"Key": "off", "HexCode": "CAFE", "Para": "TEST|01"}
LOCAL = {"IRSetID": CODE, "OnOffType": 0, "IRWaveList": [WAVE]}
CLOUD = {"IRSetID": CODE, "IRDeviceType": 7, "OnOffType": 0,
         "IRKeyList": [WAVE], "LocalAnalysePara": "AABB"}
FEATURES = {"id": CODE, "power_toggle": False, "min_celsius": None,
            "modes": {"cool": {"fan_levels": ["auto"], "swing": False}}}


def packet(payload, status=0):
    return struct.pack("<BH", status, len(payload)) + payload


def zipped(profile):
    return packet(zlib.compress(json.dumps(profile).encode()))


def reply(body, opcode=0x1A04):
    return {"cmd": opcode, "errcode": 0, "body": body}


def device(code=OLD, on=False, timer=0, **changes):
    status = bytearray(32)
    status[3] = int(on)
    status[9:17] = code.encode()
    status[29] = timer
    return {
        "DID": 9, "DeviceType": "0E01", "DMAC": "02123456789a", "UserType": 1, "OnlineStatus": 1,
        "WorkStatus": base64.b64encode(status).decode(), **changes,
    }


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setattr(bm, "_database", lambda: {CODE: LOCAL})
    monkeypatch.setattr(bm, "_profiles", lambda: {CODE: FEATURES})
    client = Mock(uid=UID)
    client.pwd_block.return_value = bytes(32)
    client.request.return_value = reply(zipped(CLOUD))
    client.get_devices.return_value = [device()]
    return client


def test_real_catalog():
    data = bm._database()
    matches = bm.search("")
    assert len(matches) > 200
    assert all(1 <= len(k) <= 8 for k in matches)
    sample = data[next(iter(matches))]["IRWaveList"][0]["HexCode"]
    assert next(iter(matches)) in bm.search("", sample.lower())


def test_offline_filter_and_cloud_intersection(local):
    assert bm.search("dem", "cafe", {CODE}) == {CODE: FEATURES}
    assert not bm.search("DEMO", vendor=set())
    assert not bm.search("DEMO", code="ab12")
    local.request.assert_not_called()


def test_cloud_match(local):
    raw = json.dumps([{"IRSetID": CODE}, {"IRSetID": "bad!"}]).encode()
    local.request.return_value = reply(struct.pack("<BBH", 0, 1, len(raw)) + raw, 0x1A03)
    assert bm.cloud_candidates(local, 9, "deadbeef") == {CODE}
    local.request.assert_called_once_with(
        0x1A03, struct.pack("<IIBIH4s", UID, 9, 7, 0, 4, bytes.fromhex("deadbeef")),
        encrypted=False, relation_id=struct.pack("<I2x", 9)
    )


@pytest.mark.parametrize("sample", ["", "1", "abcde", "00 FF", "00", "ab" * 2049, "ZZZZ"])
def test_bad_samples_never_submitted(local, sample):
    with pytest.raises(ValueError):
        bm.cloud_candidates(local, 9, sample)
    local.request.assert_not_called()


@pytest.mark.parametrize("body", [b"", bytes(4), b"\0\0\2\0{}", b"\1\0\2\0[]", b"\0\0\1\0[]"])
def test_invalid_cloud_results(local, body):
    local.request.return_value = reply(body, 0x1A03)
    with pytest.raises(ValueError):
        bm.cloud_candidates(local, 9, "AABB")


def test_off_and_binding_layout(local):
    profile = bm.load_binding(local, 9, CODE)
    local.request.assert_called_once_with(
        0x1A04, struct.pack("<II8s", UID, 9, CODE.encode()), encrypted=False,
        relation_id=struct.pack("<I2x", 9)
    )
    off = b"TEST|01|CAFE"
    header = struct.pack("<II32x", 9, UID)
    assert profile.body(9, UID, bytes(32), "test") == header + struct.pack(
        "<BHI", 1, 4 + len(off), 0) + off
    assert profile.body(9, UID, bytes(32), "bind") == header + struct.pack(
        "<BHB8sHH", 8, 15 + len(off), 7, CODE.encode(), len(off), 2) + off + b"\xaa\xbb"
    assert bm._detail(packet(gzip.compress(b'{"a":1}'))) == {"a": 1}


@pytest.mark.parametrize("payload", [
    b"", b"abcd", zlib.compress(b"[]"), zlib.compress(b"{}"), zlib.compress(b"{}")[:-1], zlib.compress(b"{}") + b"extra",
    zlib.compress(b'{"a":1,"a":2}'), zlib.compress(b" " * (1024 * 1024) + b"{}"),
])
def test_bad_profile_envelope(payload):
    with pytest.raises(ValueError):
        bm._detail(packet(payload))


@pytest.mark.parametrize("changes", [
    {"IRSetID": OLD}, {"OnOffType": 1}, {"IRDeviceType": 1}, {"IRKeyList": []},
    {"IRKeyList": [WAVE, WAVE]}, {"IRKeyList": [{**WAVE, "HexCode": "CAFF"}]},
    {"LocalAnalysePara": "abc"}, {"LocalAnalysePara": "ab" * 1025}, {"LocalAnalysePara": None},
])
def test_mismatched_vendor_profile(local, changes):
    local.request.return_value = reply(zipped({**CLOUD, **changes}))
    with pytest.raises(ValueError):
        bm.load_binding(local, 9, CODE)


@pytest.fixture
def coordinator(local, monkeypatch):
    async def execute(fn, *args):
        return fn(*args)

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    state = {**SwitcherClient.device_state(device()), "device_pwd": "fake"}
    return SimpleNamespace(
        _stopped=False, _command_locks={}, client=local, require_device=lambda _: state,
        lan=SimpleNamespace(cloud_available=True, bindings={}, account={"9": state}, _latest={}),
        _poll_future=None, async_update_listeners=Mock(),
        hass=SimpleNamespace(async_add_executor_job=execute, loop=SimpleNamespace(time=lambda: 15)),
        data={"9": state}, async_set_updated_data=Mock(),
    )


async def operate(co, action="bind"):
    return await bm.apply(co, "9", TARGET, CODE, action, UID)


async def test_test_never_binds(coordinator, local):
    await operate(coordinator, "test")
    assert local.send_control.call_count == 1
    assert local.send_control.call_args.args[0][40] == 1


async def test_binding_verified_after_delay(coordinator, local):
    local.get_devices.side_effect = [[device()], [device()], [device(CODE)]]
    await operate(coordinator)
    assert local.send_control.call_count == 1
    assert local.send_control.call_args.args[0][40] == 8
    published = coordinator.async_set_updated_data.call_args.args[0]
    assert published["9"]["remote_id"] == CODE
    assert published["9"]["state_source"] == "cloud"


async def test_binding_unconfirmed_or_lost_reply_never_replays(coordinator, local):
    with pytest.raises(SwitcherApiError):
        await operate(coordinator)
    local.send_control.assert_called_once()
    local.send_control.reset_mock()
    local.send_control.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await operate(coordinator)
    local.send_control.assert_called_once()


@pytest.mark.parametrize("rows", [
    [], [device(), device()], [device(UserType=2)], [device(OnlineStatus=0)],
    [device(DeviceType="030B")], [device(DMAC="other")], [device("DEMO0003")],
    [device(on=True)], [device(timer=1)], [device(WorkStatus="")],
])
async def test_fresh_access_required(coordinator, local, rows):
    local.get_devices.return_value = rows
    with pytest.raises(StaleSelection):
        await operate(coordinator)
    local.send_control.assert_not_called()


@pytest.mark.parametrize("change", [{"owner": False}, {"cloud_online": False},
                                   {"control_mode": "local"}, {"dmac": ""}])
async def test_rejects_guest_or_wrong_route(coordinator, local, change):
    coordinator.require_device("9").update(change)
    with pytest.raises(StaleSelection):
        await operate(coordinator)
    local.request.assert_not_called()
    local.send_control.assert_not_called()


async def test_change_during_metadata_download(coordinator, local):
    def change(*args, **kwargs):
        coordinator.lan.bindings["9"] = {"mode": "local"}
        return reply(zipped(CLOUD))

    local.request.side_effect = change
    with pytest.raises(StaleSelection):
        await operate(coordinator)
    local.send_control.assert_not_called()


@pytest.mark.parametrize("operation,confirm", [("bind", False), ("bind", True), ("test", True)])
async def test_real_ha_flow(hass, enable_custom_integrations, local, operation, confirm):
    entry = MockConfigEntry(domain=DOMAIN, data={"account": "test@example.invalid", "password": "fake"})
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}),
        patch.object(SwitcherClient, "start_listener"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        co = entry.runtime_data
        co.data = {"9": {**SwitcherClient.device_state(device()), "device_pwd": "fake"}}
        flow = hass.config_entries.options
        fid = (await flow.async_init(entry.entry_id))["flow_id"]
        with patch.object(co, "client", local):
            async def submit(**inputs):
                return await flow.async_configure(fid, inputs)

            first = await submit(next_step_id="breeze_match")
            assert first["step_id"] == "breeze_match"
            select = await submit(device="9", hex_code="cafe")
            assert select["step_id"] == "breeze_select"
            detail = await submit(profile=CODE)
            assert detail["step_id"] == "breeze_detail"
            review = await submit(action=operation)
            assert review["step_id"] == "breeze_confirm"
            local.request.assert_not_called()
            local.send_control.assert_not_called()
            local.get_devices.side_effect = [[device()], [device(CODE)]]
            result = await submit(confirm_device="9", confirm_profile=CODE,
                                  present=True, confirm=confirm)
            assert result["reason"] == (
                ("breeze_bound" if operation == "bind" else "breeze_test_sent") if confirm
                else "cancelled"
            )
            assert local.send_control.call_count == int(confirm)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_expiration_before_write(coordinator, local):
    with pytest.raises(StaleSelection):
        await bm.apply(coordinator, "9", TARGET, CODE, "test", UID, deadline=15)
    local.request.assert_not_called()
    local.send_control.assert_not_called()


@pytest.mark.parametrize("bad", [
    {"DID": "09"}, {"DID": "9 "}, {"DID": 9.0}, {"DID": True}, {"LineNo": "00"},
    {"LineType": False}, {"DMAC": "not-a-mac"}, {"DMAC": "000000000000"},
    {"DMAC": "03123456789a"}, {"DMAC": "02123456789b"},
])
async def test_malformed_or_changed_inventory_identity(coordinator, local, bad):
    local.get_devices.return_value = [device(**bad)]
    with pytest.raises(StaleSelection):
        await operate(coordinator)
    local.send_control.assert_not_called()


async def test_duplicate_mac_different_did(coordinator, local):
    local.get_devices.return_value = [device(), device(DID="10", DMAC="02:12:34:56:78:9A")]
    with pytest.raises(StaleSelection):
        await operate(coordinator)
    local.send_control.assert_not_called()


@pytest.mark.parametrize("change", ["deadline", "uid", "session", "disconnected"])
async def test_executor_rechecks_before_single_send(coordinator, local, change):
    async def execute(fn, *args):
        if fn is bm._submit:
            if change == "deadline":
                clock.return_value = 100
            elif change == "session":
                local.session = b"new"
            elif change == "disconnected":
                local.session_ready.return_value = False
            else:
                local.uid = UID + 1
        return fn(*args)

    clock = coordinator.hass.loop.time = Mock(return_value=0)
    coordinator.hass.async_add_executor_job = execute
    with pytest.raises(StaleSelection):
        await bm.apply(coordinator, "9", TARGET, CODE, "bind", UID, deadline=20)
    local.send_control.assert_not_called()


@pytest.mark.parametrize("operation", ["bind", "test"])
@pytest.mark.parametrize("lost", [False, True])
async def test_ambiguous_result_blocks_cached_and_queued_commands(coordinator, local, operation, lost):
    old = coordinator.data["9"]
    coordinator.data["other"] = {"online": True}
    coordinator.lan._latest["9"] = dict(old)
    pending = coordinator._poll_future = asyncio.get_running_loop().create_future()
    if lost:
        local.send_control.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            await operate(coordinator, operation)
    elif operation == "bind":
        with pytest.raises(SwitcherApiError):
            await operate(coordinator, operation)
    else:
        await operate(coordinator, operation)
    local.send_control.assert_called_once()
    assert coordinator.data["9"]["online"] is False
    assert coordinator.data["9"]["remote_id"] is None
    assert coordinator.data["9"]["device_pwd"] is None
    assert coordinator.data["other"]["online"] is True
    assert "9" not in coordinator.lan.account and "9" not in coordinator.lan._latest
    coordinator.async_update_listeners.assert_called_once()
    done = asyncio.Event()
    pending.add_done_callback(lambda _: done.set())
    coordinator.lan.account = {"9": old}
    pending.set_result({"9": old})
    await done.wait()
    assert pending.result()["9"]["online"] is False
    assert "9" not in coordinator.lan.account


def test_mode_and_swing_filter(local, monkeypatch):
    modes = {
        "cool": {"swing": False}, "fan": {"swing": True},
    }
    item = {**FEATURES, "modes": modes}
    monkeypatch.setattr(bm, "_profiles", lambda: {CODE: item})
    assert not bm.search("", mode="cool", swing=True)
    assert not bm.search("", mode="heat")
    assert list(bm.search("", mode="fan", swing=True)) == [CODE]
    assert list(bm.search("", swing=True)) == [CODE]
    local.request.assert_not_called()


def test_vendor_brand_never_inferred_from_id(local):
    matches = [
        {"IRSetID": CODE, "BrandName": "Example AC"},
        {"IRSetID": OLD, "BrandName": "Something"},
        {"IRSetID": "EXAMPLE"},
    ]
    payload = json.dumps(matches).encode()
    local.request.return_value = reply(struct.pack("<BBH", 0, 3, len(payload)) + payload, 0x1A03)
    assert bm.cloud_candidates(local, 9, "AABB", "example") == {CODE}
    assert not bm.cloud_candidates(local, 9, "AABB", "unknown")
    with pytest.raises(ValueError):
        bm.cloud_candidates(local, 9, "AABB", "*" * 100)
    assert bm._brand({"BrandName": "X\n[unsafe](bogus)"}) == "Xunsafebogus"
    assert not bm._brand({"BrandName": 17})


@pytest.mark.parametrize("drift", ["new-session", "other-uid", "guest", "replaced", "remote"])
def test_no_sample_disclosure_on_session_or_owner_change(local, drift):
    session = local.session
    if drift == "new-session":
        local.session = b"changed"
    if drift == "other-uid":
        local.uid += 1
    if drift == "guest":
        local.get_devices.return_value = [device(UserType=2)]
    if drift == "replaced":
        local.get_devices.return_value = [device(DMAC="02123456789b")]
    if drift == "remote":
        local.get_devices.return_value = [device(CODE)]
    with pytest.raises(StaleSelection):
        bm._owned_request(local, TARGET, UID, session, bm.cloud_candidates, "deadbeef")
    local.request.assert_not_called()


@pytest.fixture
def toggled(local, monkeypatch):
    """Two independently supplied catalogs with known trial keys."""
    waves = [
        WAVE, {**WAVE, "Key": "ar24_f1", "HexCode": "DADA"},
        {**WAVE, "Key": "ah24_f1", "HexCode": "DEAF"},
    ]
    local_profile = {**LOCAL, "OnOffType": 1, "IRWaveList": waves}
    cloud_profile = {
        **CLOUD, "OnOffType": 1, "IRKeyList": waves, "BrandName": "Example",
    }
    features = {**FEATURES, "power_toggle": True,
                "modes": {"cool": FEATURES["modes"]["cool"], "heat": FEATURES["modes"]["cool"]}}
    monkeypatch.setattr(bm, "_database", lambda: {CODE: local_profile})
    monkeypatch.setattr(bm, "_profiles", lambda: {CODE: features})
    local.request.return_value = reply(zipped(cloud_profile))
    return cloud_profile


def test_cloud_check_never_transmits(local, toggled):
    details = bm._owned_request(local, TARGET, UID, local.session, bm.load_binding, CODE)
    assert details.toggle and details.brand == "Example"
    assert details.trials == {"cool": b"TEST|01|DADA", "heat": b"TEST|01|DEAF"}
    local.send_control.assert_not_called()


def test_mismatched_trial_key_not_offered(local, toggled):
    keys = toggled["IRKeyList"]
    changed = [keys[0], {**keys[1], "HexCode": "BAAD"}, keys[2]]
    local.request.return_value = reply(zipped({**toggled, "IRKeyList": changed}))
    assert bm.load_binding(local, 9, CODE).trials == {"heat": b"TEST|01|DEAF"}


@pytest.mark.parametrize("operation", ["test", "bind", "cool", "heat"])
async def test_toggle_requires_extra_consent(coordinator, local, toggled, operation):
    reviewed = bm.load_binding(local, 9, CODE)
    with pytest.raises(StaleSelection):
        await bm.apply(coordinator, "9", TARGET, CODE, operation, UID, reviewed=reviewed,
                       confirm_running=True)
    local.send_control.assert_not_called()


@pytest.mark.parametrize("operation", ["test", "cool", "heat"])
@pytest.mark.parametrize("blocked", ["no_consent", "stopped", "cached_off", "changed", "old_session"])
async def test_trial_refused_if_state_or_review_changed(
    coordinator, local, toggled, operation, blocked
):
    reviewed = bm.load_binding(local, 9, CODE)
    coordinator.data["9"]["on"] = blocked != "cached_off"
    local.get_devices.return_value = [device(on=blocked != "stopped")]
    if blocked == "changed":
        local.request.return_value = reply(zipped({**toggled, "LocalAnalysePara": "FFFF"}))
    with pytest.raises(StaleSelection):
        await bm.apply(
            coordinator, "9", TARGET, CODE, operation, UID, reviewed=reviewed,
            confirm_running=blocked != "no_consent", confirm_toggle=True,
            reviewed_session=b"old" if blocked == "old_session" else local.session,
        )
    local.send_control.assert_not_called()


@pytest.mark.parametrize("operation,expected", [
    ("test", b"TEST|01|CAFE"), ("cool", b"TEST|01|DADA"), ("heat", b"TEST|01|DEAF"),
])
async def test_one_supervised_trial(coordinator, local, toggled, operation, expected):
    reviewed = bm.load_binding(local, 9, CODE)
    coordinator.data["9"]["on"] = True
    local.get_devices.return_value = [device(on=True)]
    await bm.apply(coordinator, "9", TARGET, CODE, operation, UID, reviewed=reviewed,
                   confirm_running=True, confirm_toggle=True)
    local.send_control.assert_called_once()
    command = local.send_control.call_args.args[0]
    assert command[40] == 1
    assert command[43:] == bytes(4) + expected
    assert coordinator.data["9"]["online"] is False


async def test_toggle_binding_is_not_a_trial(coordinator, local, toggled):
    reviewed = bm.load_binding(local, 9, CODE)
    local.get_devices.side_effect = [[device()], [device(CODE)]]
    await bm.apply(coordinator, "9", TARGET, CODE, "bind", UID,
                   reviewed=reviewed, confirm_toggle=True)
    local.send_control.assert_called_once()
    assert local.send_control.call_args.args[0][40] == 8
    assert coordinator.async_set_updated_data.call_args.args[0]["9"]["remote_id"] == CODE


@pytest.mark.parametrize("action,consent", [
    ("cool", True), ("heat", False), ("toggle_test", True), ("bind", False), ("bind", True)
])
async def test_toggle_ha_review(hass, enable_custom_integrations, local, toggled, action, consent):
    entry = MockConfigEntry(domain=DOMAIN, data={"account": "test@example.invalid", "password": "fake"})
    entry.add_to_hass(hass)
    running = action != "bind"
    before = device(on=running)
    local.get_devices.return_value = [before]
    with (
        patch.object(SwitcherClient, "poll", return_value={}),
        patch.object(SwitcherClient, "start_listener"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        co = entry.runtime_data
        co.data = {"9": {**SwitcherClient.device_state(before), "device_pwd": "fake"}}
        flow = hass.config_entries.options
        fid = (await flow.async_init(entry.entry_id))["flow_id"]

        async def step(**data):
            return await flow.async_configure(fid, data)

        with patch.object(co, "client", local):
            await step(next_step_id="breeze_match")
            await step(device="9", mode="cool", hex_code="cafe")
            candidate = await step(profile=CODE)
            assert candidate["description_placeholders"]["vendor"] == "—"
            local.request.assert_not_called()
            verified = await step(action="check")
            assert "Example" in verified["description_placeholders"]["vendor"]
            local.request.assert_called_once()
            review = await step(action=action)
            assert review["step_id"] == "breeze_confirm"
            local.send_control.assert_not_called()
            local.get_devices.side_effect = [[before], [device(CODE)]]
            result = await step(
                confirm_device="9", confirm_profile=CODE, confirm=True, present=True,
                confirm_toggle=consent, **({"confirm_running": True} if running else {})
            )
            assert result["reason"] == (
                ("breeze_test_sent" if running else "breeze_bound") if consent else "cancelled"
            )
            assert local.send_control.call_count == int(consent)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
