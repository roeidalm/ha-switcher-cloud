"""Label lookup against cached accounts and receive-only synthetic S216 reports."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
pytest.importorskip("aioswitcher")
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import lan_discovery, onboarding
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

MAC = "021122334455"
OTHER = "021122334466"
LABEL = f"https://example.test/start?private=not-stored&DMAC={MAC}"
HOST = "192.168.55.10"
WALL = {"did_int": 42, "device_type": "0321", "family": "on_wall", "dmac": MAC, "owner": False}
TOUCH = {**WALL, "device_type": "030B", "family": "plug"}


def frame(size=170, *, on=1, watts=1315, mac=MAC, device="000abc"):
    data = bytearray(size)
    data[:2] = b"\xfe\xf0"
    data[2:4] = size.to_bytes(2, "little")
    data[18:21] = bytes.fromhex(device)
    data[38:40] = b"\xf0\xfe"
    data[74:76] = b"\x03\x21"
    data[81:87] = bytes.fromhex(mac)
    data[132:134] = (size - 138).to_bytes(2, "little")
    data[135] = on
    data[143:147] = watts.to_bytes(4, "little")
    return bytes(data)


@pytest.mark.parametrize("label", [
    MAC, " 02:11:22:33:44:55 ", "02-11-22-33-44-55", "0211.2233.4455",
    LABEL, "http://example.test/?dmac=02%3A11%3A22%3A33%3A44%3A55",
])
def test_accept_plain_mac_or_single_url_field(label):
    assert onboarding.label_mac(label) == MAC


@pytest.mark.parametrize("label", [
    None, 42, "", "000000000000", "011122334455", "ff-ff-ff-ff-ff-ff", "02:11:22:33:44",
    MAC + "\n", f"javascript://example.test/?dmac={MAC}", f"https://user@example.test/?dmac={MAC}",
    f"https://[broken/?dmac={MAC}", LABEL + "&dmac=", LABEL + "&DMAC=" + MAC,
    LABEL + "&a=x" * 17, LABEL + "&ignored=%ff", LABEL + "x" * 1024,
    "https://example.test/?other=" + MAC, "https://example.test/#dmac=" + MAC,
])
def test_reject_invalid_ambiguous_and_oversized_labels(label):
    assert onboarding.label_mac(label) is None


@pytest.mark.parametrize("size", [170, 171])
@pytest.mark.parametrize("on,watts", [(1, 1544), (0, 0)])
def test_s216_status_uses_declared_layout(size, on, watts):
    report = frame(size, on=on, watts=watts)
    assert onboarding._s216(report, HOST, MAC) == ((HOST, "000abc"), bool(on), watts)


@pytest.mark.parametrize("offset", [0, 1, 2, 3, 38, 39, 74, 75, 86, 132, 133, 135])
def test_malformed_reports_have_no_telemetry(offset):
    report = bytearray(frame())
    report[offset] ^= 0x80
    assert onboarding._s216(bytes(report), HOST, MAC) is None


@pytest.mark.parametrize("data,host", [
    (b"", HOST), (frame()[:-1], HOST), (frame(171) + b"\x00", HOST),
    (frame(), "192.168.1.255"), (frame(), "127.0.0.1"), (frame(), "example.test"),
    (frame(), "203.0.113.7"), (frame(mac=OTHER), HOST),
])
def test_ignore_wrong_source_or_size(data, host):
    assert onboarding._s216(data, host, MAC) is None


@pytest.mark.parametrize("case", ["normal", "none", "id", "host", "busy", "cancel"])
async def test_passive_listener_never_sends_and_closes_all_sockets(monkeypatch, case):
    sockets = [MagicMock(), MagicMock()]
    transports = []
    if case == "busy":
        sockets[-1].bind.side_effect = OSError("busy")
    monkeypatch.setattr(lan_discovery, "socket", MagicMock(side_effect=sockets))
    monkeypatch.setattr(lan_discovery, "_LISTEN_SECONDS", 0)
    loop = asyncio.get_running_loop()

    async def endpoint(factory, *, sock):
        assert sock in sockets
        if case == "cancel" and transports:
            raise asyncio.CancelledError
        protocol = factory()
        protocol.datagram_received(frame(mac=OTHER), (HOST, 10003))
        if case != "none":
            protocol.datagram_received(frame(), (HOST, 10003))
            protocol.datagram_received(frame(watts=873), (HOST, 10003))
        if case == "id":
            protocol.datagram_received(frame(device="000fff"), (HOST, 10003))
        if case == "host":
            protocol.datagram_received(frame(), ("192.168.55.11", 10003))
        transports.append(MagicMock())
        return transports[-1], protocol

    monkeypatch.setattr(loop, "create_datagram_endpoint", endpoint)
    with patch.object(loop, "create_connection") as tcp:
        if case == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await onboarding.observe(MAC)
        else:
            result = await onboarding.observe(MAC)
            assert result == ((True, 873) if case == "normal" else None)
        tcp.assert_not_called()
    assert len(transports) == (1 if case in ("busy", "cancel") else 2)
    for transport in transports:
        transport.close.assert_called_once_with()
        transport.sendto.assert_not_called()
        transport.write.assert_not_called()
    for sock in sockets:
        sock.connect.assert_not_called()
        sock.sendto.assert_not_called()
        sock.send.assert_not_called()
    if case in ("busy", "cancel"):
        sockets[-1].close.assert_called_once_with()


@pytest.fixture
async def account(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="switcher_4",
        data={"account": "synthetic@example.test", "password": "unused"},
    )
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}) as poll,
        patch.object(SwitcherClient, "request") as request,
        patch.object(SwitcherClient, "start_listener"),
        patch("custom_components.switcher_cloud.lan.SwitcherApi") as local,
        patch("custom_components.switcher_cloud.lan_ui.discover") as discovery,
        patch.object(lan_discovery, "socket") as socket,
        patch.object(onboarding, "listen_type2") as listen,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        poll.reset_mock()
        entry.runtime_data.data = {"42": WALL.copy()}
        yield entry, listen, poll
        assert not entry.options
        assert "not-stored" not in str(entry.data)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        request.assert_not_called()
        local.assert_not_called()
        discovery.assert_not_called()
        socket.assert_not_called()


async def begin(hass, account, step="label"):
    flow = hass.config_entries.options
    fid = (await flow.async_init(account[0].entry_id))["flow_id"]

    async def submit(**data):
        return await flow.async_configure(fid, data)

    shown = await submit(next_step_id=step)
    return shown, submit


@pytest.mark.parametrize("row", [TOUCH, {**TOUCH, "owner": True}])
async def test_label_uses_cached_account_then_explicit_route_picker(hass, account, row, caplog):
    entry, listen, poll = account
    entry.runtime_data.data = {"42": row.copy(), "77": {**TOUCH, "did_int": 77, "dmac": OTHER}}
    first, submit = await begin(hass, account)
    assert first["step_id"] == "label"
    invalid = await submit(label=LABEL + "&dmac=" + OTHER)
    assert invalid["errors"] == {"label": "label_invalid"}
    found = await submit(label=LABEL)
    assert found["step_id"] == "label_found"
    assert found["description_placeholders"] == {"device": "42", "model": "Touch"}
    picker = await submit(local=True)
    assert picker["step_id"] == "lan"
    assert list(picker["data_schema"].schema["device"].container) == ["42"]
    assert "not-stored" not in str(found) + str(invalid) + caplog.text
    listen.assert_not_awaited()
    poll.assert_not_called()


@pytest.mark.parametrize("change", ["none", "duplicate", "unknown"])
async def test_wait_and_cancel_leave_unmatched_account_untouched(hass, account, change):
    entry, listen, poll = account
    rows = entry.runtime_data.data
    if change == "none":
        rows.clear()
    elif change == "duplicate":
        rows["43"] = {**TOUCH, "did_int": 43}
    else:
        rows["42"]["device_type"] = "FFFF"
    _, submit = await begin(hass, account)
    assert (await submit(label=LABEL))["step_id"] == "label_wait"
    assert (await submit(refresh=False))["reason"] == "cancelled"
    poll.assert_not_called()
    listen.assert_not_awaited()


async def test_refresh_only_after_explicit_consent(hass, account):
    entry, listen, poll = account
    entry.runtime_data.data = {}
    _, submit = await begin(hass, account)
    assert (await submit(label=LABEL))["step_id"] == "label_wait"
    poll.assert_not_called()
    poll.return_value = {"42": TOUCH.copy()}
    assert (await submit(refresh=True))["step_id"] == "label_found"
    assert (await submit(local=False))["reason"] == "label_cloud"
    poll.assert_called_once_with()
    listen.assert_not_awaited()


@pytest.mark.parametrize("change", ["offline", "failed"])
async def test_outage_prevents_match(hass, account, change):
    entry, listen, poll = account
    if change == "offline":
        entry.runtime_data.lan.cloud_available = False
    else:
        entry.runtime_data.last_update_success = False
    _, submit = await begin(hass, account)
    assert (await submit(label=MAC))["reason"] == "unavailable"
    listen.assert_not_awaited()
    poll.assert_not_called()


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("change", ["role", "mac", "model", "removed"])
async def test_label_changed_before_choice(hass, account, change, local):
    entry, listen, poll = account
    _, submit = await begin(hass, account)
    assert (await submit(label=MAC))["step_id"] == "label_found"
    rows = entry.runtime_data.data
    if change == "removed":
        rows.clear()
    else:
        rows["42"].update({"role": {"owner": True}, "mac": {"dmac": OTHER},
                           "model": {"device_type": "030B"}}[change])
    assert (await submit(local=local))["reason"] == "stale"
    poll.assert_not_called()
    listen.assert_not_awaited()


@pytest.mark.parametrize("result", ["on", "off", "missing", "cancelled"])
async def test_s216_advisory_only_requires_confirmation(hass, account, result):
    entry, listen, poll = account
    entry.runtime_data.data["43"] = {**WALL, "did_int": 43, "dmac": OTHER}
    _, submit = await begin(hass, account)
    assert (await submit(label=MAC))["step_id"] == "label_found"
    prompt = await submit(local=True)
    assert prompt["step_id"] == "onwall_listen"
    assert list(prompt["data_schema"].schema["device"].container) == ["42"]
    listen.assert_not_awaited()

    async def simulated(callback):
        if result != "missing":
            callback(frame(on=int(result == "on"), watts=1422 if result == "on" else 0), HOST)

    listen.side_effect = simulated
    done = await submit(device="42", listen=result != "cancelled")
    assert done["reason"] == ("cancelled" if result == "cancelled" else f"onwall_{result}")
    assert listen.await_count == int(result != "cancelled")
    if result in ("on", "off"):
        assert done["description_placeholders"] == {"power": "1422" if result == "on" else "0"}
    assert HOST not in str(done) and MAC not in str(done)
    poll.assert_not_called()


@pytest.mark.parametrize("change", ["role", "other", "duplicate", "removed", "outage"])
async def test_ignore_report_if_ownership_or_identity_changes_while_listening(hass, account, change):
    entry, listen, poll = account
    _, submit = await begin(hass, account, "onwall_listen")

    async def simulated(callback):
        callback(frame(), HOST)
        rows = entry.runtime_data.data
        if change == "role":
            rows["42"]["owner"] = True
        elif change == "other":
            rows["42"]["dmac"] = OTHER
        elif change == "duplicate":
            rows["43"] = {**TOUCH, "did_int": 43}
        elif change == "outage":
            entry.runtime_data.lan.cloud_available = False
        else:
            rows.clear()

    listen.side_effect = simulated
    assert (await submit(device="42", listen=True))["reason"] == "stale"
    poll.assert_not_called()


async def test_on_wall_mac_must_be_unique(hass, account):
    entry, listen, poll = account
    entry.runtime_data.data["43"] = {**WALL, "did_int": 43}
    first, _ = await begin(hass, account, "onwall_listen")
    assert first["reason"] == "onwall_none"
    listen.assert_not_awaited()
    poll.assert_not_called()


@pytest.mark.parametrize("consistent", [False, True])
async def test_panel_lines_collapse_only_if_the_same_role(hass, account, consistent):
    entry, listen, poll = account
    row = {**TOUCH, "family": "mix", "device_type": "0F05", "line_type": 3}
    entry.runtime_data.data = {
        "42_L1": {**row, "line_no": 1},
        "42_L2": {**row, "line_no": 2, "owner": not consistent},
    }
    _, submit = await begin(hass, account)
    result = await submit(label=MAC)
    if consistent:
        assert result["step_id"] == "label_found"
        assert result["description_placeholders"]["device"] == "42"
        assert (await submit(local=True))["step_id"] == "lan"
    else:
        assert result["step_id"] == "label_wait"
    listen.assert_not_awaited()
    poll.assert_not_called()


async def test_failed_explicit_refresh_does_not_reuse_stale_cache(hass, account):
    entry, listen, poll = account
    entry.runtime_data.data = {}
    _, submit = await begin(hass, account)
    assert (await submit(label=LABEL))["step_id"] == "label_wait"
    poll.side_effect = OSError("synthetic outage")
    assert (await submit(refresh=True))["reason"] == "unavailable"
    poll.assert_called_once_with()
    listen.assert_not_awaited()


async def test_label_cannot_change_other_saved_routes(hass, account):
    entry, listen, poll = account
    hass.config_entries.async_update_entry(entry, options={"lan": {"77": {"mode": "local"}}})
    await hass.async_block_till_done()
    entry.runtime_data.data = {"42": TOUCH.copy(), "77": {**TOUCH, "did_int": 77, "dmac": OTHER}}
    poll.reset_mock()
    _, submit = await begin(hass, account)
    assert (await submit(label=LABEL))["step_id"] == "label_found"
    picker = await submit(local=True)
    assert list(picker["data_schema"].schema["device"].container) == ["42"]
    assert "reuse" not in picker["data_schema"].schema
    poll.assert_not_called()
    listen.assert_not_awaited()
    assert entry.options == {"lan": {"77": {"mode": "local"}}}
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done()


@pytest.mark.parametrize("code", sorted(onboarding.PRODUCTS))
async def test_browser_label_check_for_every_model(hass, account, hass_admin_user, code):
    from custom_components.switcher_cloud import panel
    from custom_components.switcher_cloud.devices import PANEL_LINES

    entry, listen, poll = account
    co = entry.runtime_data
    co.data = {}
    connection = MagicMock(user=hass_admin_user)
    msg = {"id": 31, "entry": entry.entry_id, "mac": MAC}

    def check(result):
        panel.label_command(hass, connection, msg)
        connection.send_result.assert_called_with(31, result)

    check({"status": "waiting"})
    lines = PANEL_LINES.get(code, [0])
    for line, kind in enumerate(lines, start=int(code in PANEL_LINES)):
        key = f"42_L{line}" if line else "42"
        co.data[key] = SwitcherClient.device_state({
            "DID": 42, "DeviceType": code, "UserType": 1, "DMAC": MAC,
            "LineType": kind, "LineNo": line,
        })
    check({"status": "matched", "model": onboarding.PRODUCTS[code],
           "owner": True, "keys": sorted(co.data)})
    co.data[key]["_lan_restored"] = True
    check({"status": "ambiguous"})
    del co.data[key]["_lan_restored"]
    co.data["43"] = {**TOUCH, "did_int": 43}
    check({"status": "ambiguous"})
    co.lan.cloud_available = False
    check({"status": "unavailable"})
    assert MAC not in str(connection.send_result.call_args_list)
    listen.assert_not_awaited()
    poll.assert_not_called()


@pytest.mark.parametrize("decision", ["start", "cancel", "role", "expired"])
async def test_onwall_monitor_optin_and_forget_without_refresh(hass, account, decision, monkeypatch):
    entry, listen, poll = account

    async def simulated(callback):
        callback(frame(), HOST)

    listen.side_effect = simulated
    _, submit = await begin(hass, account, "onwall_listen")
    review = await submit(device="42", listen=True, monitor=True)
    assert review["step_id"] == "confirm_monitor"
    assert review["description_placeholders"] == {
        "device": "42", "host": HOST, "local_id": "000abc",
    }
    assert not entry.options
    if decision == "role":
        entry.runtime_data.data["42"]["owner"] = True
    if decision == "expired":
        monkeypatch.setattr(onboarding, "monotonic", lambda: float("inf"))
    done = await submit(confirm=decision != "cancel")
    if decision == "start":
        assert done["type"] == "create_entry"
        await hass.async_block_till_done()
        assert entry.options == {"onwall_monitor": {
            "42": {"dmac": MAC, "host": HOST, "device_id": "000abc", "owner": False},
        }}
        entry.runtime_data.data.clear()
        _, remove = await begin(hass, account, "stop_monitor")
        assert (await remove(device="42", confirm=True))["type"] == "create_entry"
        await hass.async_block_till_done()
    else:
        assert done["reason"] == ("cancelled" if decision == "cancel" else "stale")
    assert not entry.options
    listen.assert_awaited_once()
    poll.assert_not_called()
