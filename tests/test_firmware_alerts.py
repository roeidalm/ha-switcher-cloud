"""Exercise HA alerts with a synthetic inventory and public metadata fixtures only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.components import persistent_notification as pn
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud import firmware_alerts, webapi
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import CONF_FIRMWARE_ALERTS, DOMAIN


def record(version):
    return {"version": version, "hashValue": "metadata"}


@pytest.fixture
async def account(hass, enable_custom_integrations, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="switcher_42",
        data={"account": "one@example.invalid", "password": "unused"},
        options={"unrelated": True},
    )
    entry.add_to_hass(hass)
    row = SwitcherClient.device_state({
        "DID": 12, "DeviceType": "030B", "UserType": 2, "OnlineStatus": 1,
        "DeviceName": "never disclose", "FirmwareVersion": "0110",
    })
    polls = []

    def poll(client):
        client.uid = 42
        polls.append(True)
        return {"12": row.copy()}

    monkeypatch.setattr(SwitcherClient, "poll", poll)
    monkeypatch.setattr(SwitcherClient, "start_listener", Mock())
    guard = Mock(side_effect=AssertionError("unexpected device or account call"))
    for method in ("request", "read_params", "get_devices", "send_control", "send_control_single"):
        monkeypatch.setattr(SwitcherClient, method, guard)
    metadata = AsyncMock(return_value=record("01.51"))
    monkeypatch.setattr(webapi, "get_catalog", metadata)
    later = Mock(side_effect=lambda *_: Mock())
    monkeypatch.setattr(firmware_alerts, "async_call_later", later)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    later.assert_not_called()
    metadata.assert_not_awaited()

    async def change(enabled, confirm=True):
        flow = hass.config_entries.options
        fid = (await flow.async_init(entry.entry_id))["flow_id"]
        form = await flow.async_configure(fid, {"next_step_id": "firmware_alerts"})
        assert form["step_id"] == "firmware_alerts"
        done = await flow.async_configure(fid, {"enabled": enabled, "confirm": confirm})
        await hass.async_block_till_done()
        assert entry.options["unrelated"]
        return done

    async def run():
        monitor = entry.runtime_data.firmware_alerts
        monitor.tick(None)
        task = monitor.task
        assert task is not None
        monitor.tick(None)
        assert task is monitor.task
        await task

    yield SimpleNamespace(
        entry=entry, change=change, run=run, later=later, metadata=metadata,
        co=entry.runtime_data, alerts=entry.runtime_data.firmware_alerts, polls=polls,
    )
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    guard.assert_not_called()


async def test_notification_opt_in_comparison_dedupe_cleanup(hass, account):
    a = account
    assert (await a.change(True, False))["reason"] == "cancelled"
    a.later.assert_not_called()
    assert (await a.change(True))["type"] == "create_entry"
    assert a.entry.options[CONF_FIRMWARE_ALERTS] is True
    assert a.later.call_args.args[1] == 5
    with patch.object(pn, "async_create", wraps=pn.async_create) as notice:
        await a.run()
        assert a.metadata.await_count == 2
        assert [c.args[1:] for c in a.metadata.await_args_list] == [("S204_2.5", 1), ("S204_2.5", 2)]
        assert a.alerts.newer == a.alerts.covered == 1 and a.alerts.unresolved == 0
        assert a.later.call_args.args[1] == 43200
        message = notice.call_args.args[1]
        assert all(s in message for s in ("Touch", "1.16", "1.51"))
        assert "never disclose" not in message and "example.invalid" not in message
        pn.async_dismiss(hass, a.alerts.notification_id)
        await a.run()
        notice.assert_called_once()
        a.metadata.return_value = record("1.52")
        await a.run()
        assert notice.call_count == 2
        with patch.object(pn, "async_dismiss", wraps=pn.async_dismiss) as dismiss:
            a.co.data["12"]["firmware"] = "0134"
            a.co.async_update_listeners()
            dismiss.assert_called_once_with(hass, a.alerts.notification_id)
        assert a.alerts.newer == 0
        assert len(a.polls) == 1
        cancel = a.alerts.cancel
        await a.change(False)
        cancel.assert_called_once()
        assert not a.alerts.enabled and a.alerts.cancel is None
        assert CONF_FIRMWARE_ALERTS not in a.entry.options


@pytest.mark.parametrize("installed,secondary,unresolved", [
    ("0610", "1.51", 0), ("0133", "1.51", 0), ("0110", "1.52", 1),
    ("0110", None, 1), ("0110", "bad", 1), ("FFFF", "1.51", 1),
])
async def test_no_false_alert(account, installed, secondary, unresolved):
    account.co.data["12"]["firmware"] = installed
    account.metadata.side_effect = [record("1.51"), record(secondary) if secondary else OSError()]
    await account.change(True)
    with patch.object(pn, "async_create") as create:
        await account.run()
        create.assert_not_called()
    assert account.alerts.unresolved == unresolved and account.alerts.newer == 0
    assert account.alerts.ahead == int(installed == "0610")
    assert account.later.call_args.args[1] == (3600 if unresolved else 43200)


@pytest.mark.parametrize("case", ["removed", "wrong_user", "unsupported", "outage", "drift"])
async def test_never_notify_on_ambiguous_inventory(account, case):
    await account.change(True)
    if case == "removed":
        account.co.data.clear()
    elif case == "wrong_user":
        account.co.client.uid = 84
    elif case == "unsupported":
        account.co.data["12"]["device_type"] = "0317"
    elif case == "outage":
        account.co.lan.cloud_available = False
    else:
        async def changed(*_):
            account.co.data["12"]["owner"] = True
            return record("1.80")

        account.metadata.side_effect = changed
    with patch.object(pn, "async_create") as create:
        await account.run()
        create.assert_not_called()
    assert account.metadata.await_count == int(case == "drift")
    assert len(account.polls) == 1


async def test_cancel_in_flight_and_restore_on_reload(hass, account):
    a = account
    await a.change(True)
    cancel = a.alerts.cancel
    assert await hass.config_entries.async_reload(a.entry.entry_id)
    await hass.async_block_till_done()
    cancel.assert_called_once()
    alerts = a.entry.runtime_data.firmware_alerts
    assert alerts.enabled and alerts.cancel
    started = asyncio.Event()

    async def blocking(*_):
        started.set()
        await asyncio.Event().wait()

    a.metadata.side_effect = blocking
    alerts.tick(None)
    task = alerts.task
    await started.wait()
    await a.change(False)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert alerts.task is alerts.cancel is None
    assert a.metadata.await_count == 1 and len(a.polls) == 2
