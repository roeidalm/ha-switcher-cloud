"""HA flow and lifecycle tests. No network or production data."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import voluptuous as vol

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switcher_cloud.account import INBOX_HEADER, MESSAGE, Invitation
from custom_components.switcher_cloud.api import SwitcherClient
from custom_components.switcher_cloud.const import DOMAIN

OFFER = Invitation(21, "Home", "דוד המים", 1000, 10)
TEXT = OFFER.content.encode()
PAGE = INBOX_HEADER.pack(1, 0) + MESSAGE.pack(
    21, 108, 0, 0, 10, b"Home", 2, 0, 0, 1000, 0, 0, b"", 0, len(TEXT)
) + TEXT
EMPTY = INBOX_HEADER.pack(0, 0)
LOGIN = {"email": "example@invalid.test", "password": "unused123"}


@pytest.fixture(autouse=True)
def integration(enable_custom_integrations):
    pass


async def test_signup(hass):
    flow = hass.config_entries.flow
    start = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert set(start["menu_options"]) == {"register", "login", "reset"}
    fid = start["flow_id"]
    step = await flow.async_configure(fid, {"next_step_id": "register"})
    assert step["step_id"] == "register"
    assert set(step["description_placeholders"]) == {"terms_url", "privacy_url"}
    assert all(
        url.startswith("https://switcher.co.il/") for url in step["description_placeholders"].values()
    )
    with patch("custom_components.switcher_cloud.config_flow.register_account") as reg:
        step = await flow.async_configure(fid, {**LOGIN, "nickname": "Lee", "agree": False})
        assert step["errors"] == {"agree": "terms_required"}
        reg.assert_not_called()
        step = await flow.async_configure(fid, {**LOGIN, "nickname": "Lee", "agree": True})
        assert step["step_id"] == "activate"
        reg.assert_called_once_with(LOGIN["email"], LOGIN["password"], "Lee")
    step = await flow.async_configure(fid, {})
    assert step["step_id"] == "login"
    flow.async_abort(fid)


_real_init = SwitcherClient.__init__


def _init_fake(self, *args, **kwargs):
    _real_init(self, *args, **kwargs)
    self.uid = 11


@pytest.fixture
async def empty_account(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"account": LOGIN["email"], "password": LOGIN["password"]}
    )
    entry.add_to_hass(hass)
    with (
        patch.object(SwitcherClient, "poll", return_value={}),
        patch.object(SwitcherClient, "start_listener"),
        patch.object(SwitcherClient, "__init__", _init_fake),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_no_device_needed_for_invite(hass, empty_account):
    opts = hass.config_entries.options
    first = await opts.async_init(empty_account.entry_id)
    fid = first["flow_id"]
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page", return_value=PAGE),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        inbox = await opts.async_configure(fid, {"next_step_id": "inbox"})
        assert inbox["step_id"] == "inbox"
        step = await opts.async_configure(fid, {"invitation": "21", "decision": "accept"})
        assert step["step_id"] == "confirm"
        respond.assert_not_called()
        result = await opts.async_configure(fid, {"confirm_action": "accept"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        respond.assert_called_once_with(empty_account.runtime_data.client, OFFER, accept=True)
        assert not empty_account.options


async def test_invitation_services(hass, empty_account):
    params = {"config_entry_id": empty_account.entry_id}
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page", return_value=PAGE),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        result = await hass.services.async_call(
            DOMAIN, "list_invitations", params, blocking=True, return_response=True
        )
        assert result["invitations"][0]["message_id"] == "21"
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "respond_to_invitation",
                {**params, "decision": "accept", "message_id": "9"},
                blocking=True,
            )
        respond.assert_not_called()
        await hass.services.async_call(
            DOMAIN,
            "respond_to_invitation",
            {**params, "decision": "decline", "message_id": "21"},
            blocking=True,
        )
        respond.assert_called_once_with(empty_account.runtime_data.client, OFFER, accept=False)


def test_service_descriptions():
    import json
    from pathlib import Path

    import yaml
    from homeassistant.helpers.selector import selector

    root = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    actions = yaml.safe_load((root / "services.yaml").read_text())
    for lang in ("en", "he"):
        text = json.loads((root / "translations" / f"{lang}.json").read_text())
        assert actions.keys() == text["services"].keys()
        for key, action in actions.items():
            assert action["fields"].keys() == text["services"][key]["fields"].keys()
            for field in action["fields"].values():
                selector(field["selector"])


async def test_http_reports_explicit_opt_in(hass, empty_account):
    opts = hass.config_entries.options
    for enable in (True, False):
        first = await opts.async_init(empty_account.entry_id)
        fid = first["flow_id"]
        form = await opts.async_configure(fid, {"next_step_id": "reports"})
        assert form["step_id"] == "reports"
        assert form["data_schema"]({})["allow_http_reports"] is not enable
        result = await opts.async_configure(fid, {"allow_http_reports": enable})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert empty_account.options["allow_http_reports"] is enable


@pytest.mark.parametrize(("report", "expected"), [
    ("get_history", "events"),
    ("get_monthly_costs", "estimate"),
    ("get_cost_report", "estimate"),
    ("firmware_info", "version"),
])
async def test_report_flow_no_cloud(hass, empty_account, report, expected):
    co = empty_account.runtime_data
    co.data = {"42": {"did_int": 42, "line_no": 0, "firmware": "021a",
                      "device_type": "0321", "online": True, "name": "דוד",
                      "device_pwd": "fake", "family": "on_wall", "owner": False}}
    opts = hass.config_entries.options
    start = await opts.async_init(empty_account.entry_id)
    fid = start["flow_id"]
    picker = await opts.async_configure(fid, {"next_step_id": "browse"})
    assert "source" not in picker["data_schema"].schema
    period = await opts.async_configure(fid, {"device": "42", "report": report})
    assert period["step_id"] == "period"
    values = {"estimated_cost_ils": 8, "estimated_kwh": 10, "missing_seconds": 0}
    response = {**values, "months": [{"month": "2026-12", **values}],
                "records": [{"changed_at": "2026-12-30T03:00:00+02:00", "state": "on"}]}
    with (
        patch("custom_components.switcher_cloud.history.local_report", return_value=response),
        patch("custom_components.switcher_cloud.history.post") as web,
    ):
        data = {"tariff_ils_per_kwh": 0.8} if expected == "estimate" else {}
        shown = await opts.async_configure(fid, data)
        assert shown.get("step_id") == expected, shown
        web.assert_not_called()
        if expected == "estimate":
            assert "8.00 ₪" in shown["description_placeholders"]["rows"]
        if expected == "version":
            assert shown["description_placeholders"]["installed"] == "2.26"
        saved = await opts.async_configure(fid, {})
        assert saved["type"] == FlowResultType.CREATE_ENTRY
        assert not empty_account.options

async def test_saved_invitation_needs_explicit_review(hass, empty_account):
    params = {"config_entry_id": empty_account.entry_id}

    async def watch(action):
        return await hass.services.async_call(
            DOMAIN, "watch_invitations", {**params, "action": action},
            blocking=True, return_response=True,
        )

    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page", return_value=PAGE) as read,
        patch("custom_components.switcher_cloud.inbox.send_decision") as write,
    ):
        assert (await watch("start"))["armed"]
        assert (await watch("status"))["armed"]
        read.assert_not_called()
        result = await hass.services.async_call(
            DOMAIN, "list_invitations", params, blocking=True, return_response=True
        )
        assert result["invitations"][0]["saved_only"] is False
        state = await watch("status")
        assert not state["armed"] and state["saved_count"] == 1
        assert "body" not in str(state) and OFFER.content not in str(state)
        read.return_value = EMPTY
        cached = await hass.services.async_call(
            DOMAIN, "list_invitations", {**params, "cached_only": True},
            blocking=True, return_response=True,
        )
        assert cached["invitations"][0]["saved_only"] is True
        read.assert_called_once()
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, "respond_to_invitation",
                {**params, "decision": "accept", "message_id": "21"}, blocking=True,
            )
        opts = hass.config_entries.options
        fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
        inbox = await opts.async_configure(fid, {"next_step_id": "inbox"})
        assert inbox["description_placeholders"]["saved"] == "#21"
        review = await opts.async_configure(fid, {"invitation": "21", "decision": "accept"})
        assert review["step_id"] == "confirm_saved"
        write.assert_not_called()
        result = await opts.async_configure(fid, {"confirm_action": "accept"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        write.assert_called_once_with(empty_account.runtime_data.client, OFFER, accept=True)
        assert (await watch("stop"))["saved_count"] == 0


@pytest.mark.parametrize("decision", ["accept", "decline"])
async def test_live_offer_disappears_before_final_consent(hass, empty_account, decision):
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page", side_effect=[PAGE, EMPTY, EMPTY]),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        await opts.async_configure(fid, {"next_step_id": "inbox"})
        first = await opts.async_configure(fid, {"invitation": "21", "decision": decision})
        assert first["step_id"] == "confirm"
        review = await opts.async_configure(fid, {"confirm_action": decision})
        assert review["step_id"] == "confirm_saved"
        with pytest.raises(vol.Invalid):
            review["data_schema"]({"confirm_action": decision})
        respond.assert_not_called()
        result = await opts.async_configure(fid, {"confirm_action": "saved_" + decision})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        respond.assert_called_once_with(
            empty_account.runtime_data.client, OFFER, accept=decision == "accept"
        )


async def test_local_watch_view_and_cached_offer(hass, empty_account):
    params = {"config_entry_id": empty_account.entry_id}
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page", return_value=PAGE) as fetch,
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        opts = hass.config_entries.options
        fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
        first = await opts.async_configure(fid, {"next_step_id": "inbox_status"})
        assert first["description_placeholders"]["rows"] == "—"
        assert first["data_schema"]({}) == {"action": "status"}
        assert first["description_placeholders"]["watch"] == "—"
        fetch.assert_not_called()
        live = await hass.services.async_call(
            DOMAIN, "list_invitations", params, blocking=True, return_response=True
        )
        assert live["last_read"]["actionable"] == 1
        assert live["invitations"][0]["use_until"] > live["last_read"]["attempted_at"]
        state = await opts.async_configure(fid, {"action": "status"})
        assert state["description_placeholders"]["first_rows"] == "1"
        assert state["description_placeholders"]["shares"] == "1"
        assert OFFER.content not in str(state["description_placeholders"])
        copies = await opts.async_configure(fid, {"action": "saved"})
        assert copies["description_placeholders"] == {"saved": "#21", "remaining": "—"}
        confirm = await opts.async_configure(fid, {"invitation": "21", "decision": "accept"})
        assert confirm["step_id"] == "confirm_saved"
        cached = await hass.services.async_call(
            DOMAIN, "list_invitations", {**params, "cached_only": True},
            blocking=True, return_response=True,
        )
        assert cached["last_read"] is None
        assert not empty_account.runtime_data.inbox.armed
        fetch.assert_called_once()
        respond.assert_not_called()


async def test_watch_options_require_explicit_start(hass, empty_account):
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    with patch("custom_components.switcher_cloud.inbox.fetch_page") as fetch:
        await opts.async_configure(fid, {"next_step_id": "inbox_status"})
        state = await opts.async_configure(fid, {"action": "start"})
        assert state["description_placeholders"]["watch"] != "—"
        state = await opts.async_configure(fid, {"action": "stop"})
        assert state["description_placeholders"]["watch"] == "—"
        result = await opts.async_configure(fid, {"action": "saved"})
        assert result["reason"] == "empty_saved"
        fetch.assert_not_called()


async def test_inventory_local_only_and_safe_rendering(hass, empty_account):
    co = empty_account.runtime_data
    co.data = {
        "2": {"did_int": 2, "owner": False, "name": "אורח [x](bad)\n# TEST`",
              "device_type": "030b", "firmware": "011a", "online": True},
        "3:1": {"did_int": 3, "owner": True, "name": "My panel", "device_type": "0F05"},
        "3:2": {"did_int": 3, "owner": True, "name": "Line 2", "device_type": "0F05"},
    }
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    with patch.object(co, "async_refresh") as reload_account:
        page = await opts.async_configure(fid, {"next_step_id": "inventory"})
        data = page["description_placeholders"]
        assert "×2" in data["owned"] and "My panel" in data["owned"]
        assert "אורח" in data["shared"] and "Touch" in data["shared"] and "v1.26" in data["shared"]
        assert "אורח" not in data["owned"] and "My panel" not in data["shared"]
        assert "](" not in data["shared"] and "\n" not in data["shared"]
        assert data["shared"].count("`") == 2
        assert "TCP 9957 · Key · MAC?" in data["shared"]
        assert "TCP 10000 · Token" in data["owned"]
        assert (await opts.async_configure(fid, {}))["step_id"] == "init"
        reload_account.assert_not_called()


@pytest.mark.parametrize("price", [0, 0.61531])
async def test_tariff_prefill_and_removal(hass, empty_account, price):
    key = "default_tariff_ils_per_kwh"
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    await opts.async_configure(fid, {"next_step_id": "reports"})
    await opts.async_configure(fid, {key: price, "allow_http_reports": False})
    assert empty_account.options[key] == price
    empty_account.runtime_data.data = {"1": {"did_int": 1}}
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    await opts.async_configure(fid, {"next_step_id": "browse"})
    page = await opts.async_configure(fid, {"device": "1", "report": "get_cost_report"})
    assert page["data_schema"]({})["tariff_ils_per_kwh"] == price
    assert page["data_schema"]({"tariff_ils_per_kwh": 1})["tariff_ils_per_kwh"] == 1
    assert empty_account.options[key] == price
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    await opts.async_configure(fid, {"next_step_id": "reports"})
    await opts.async_configure(fid, {"allow_http_reports": False})
    assert key not in empty_account.options


def test_online_flag_as_string():
    row = {"DID": 123, "DeviceType": "03FE", "OnlineStatus": "1"}
    assert SwitcherClient.device_state(row)["online"] is True
    assert SwitcherClient.device_state({**row, "OnlineStatus": "0"})["online"] is False


def _related_page(*, resolved: bool = False):
    """Two distinct invitations that point to the same nonzero reference."""
    other = MESSAGE.pack(
        22, 108, 0, 0, 10, b"Home", 2, 0, 0, 1000, 0, 4 if resolved else 0, b"", 0, len(TEXT)
    ) + TEXT
    return INBOX_HEADER.pack(2, 0) + PAGE[INBOX_HEADER.size:] + other


@pytest.mark.parametrize("resolved", [False, True])
async def test_confirm_related_shares_individually(hass, empty_account, resolved):
    opts = hass.config_entries.options
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page",
              return_value=_related_page(resolved=resolved)),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        for consent in (False, True):
            fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
            await opts.async_configure(fid, {"next_step_id": "inbox"})
            warning = await opts.async_configure(fid, {"invitation": "21", "decision": "accept"})
            assert warning["step_id"] == "confirm_related"
            assert warning["description_placeholders"]["recent" if resolved else "pending"] == "#22"
            respond.assert_not_called()
            result = await opts.async_configure(
                fid, {"confirm_action": "related_accept", "reviewed": consent}
            )
            if not consent:
                assert result["reason"] == "related_unconfirmed"
                respond.assert_not_called()
        respond.assert_called_once_with(empty_account.runtime_data.client, OFFER, accept=True)


async def test_new_related_decision_requires_new_review(hass, empty_account):
    opts = hass.config_entries.options
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page",
              side_effect=[PAGE, _related_page(resolved=True)]),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
        await opts.async_configure(fid, {"next_step_id": "inbox"})
        await opts.async_configure(fid, {"invitation": "21", "decision": "decline"})
        result = await opts.async_configure(fid, {"confirm_action": "decline"})
        assert result["reason"] == "related_changed"
        respond.assert_not_called()


async def test_related_service_requires_exact_ids(hass, empty_account):
    params = {"config_entry_id": empty_account.entry_id}
    with (
        patch("custom_components.switcher_cloud.inbox.fetch_page",
              return_value=_related_page(resolved=True)),
        patch("custom_components.switcher_cloud.inbox.send_decision") as respond,
    ):
        result = await hass.services.async_call(
            DOMAIN, "list_invitations", params, blocking=True, return_response=True
        )
        assert result["invitations"][0]["recent"] == ["22"]
        data = {**params, "message_id": "21", "decision": "accept"}
        for ids in ([], ["23"]):
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(
                    DOMAIN, "respond_to_invitation", {**data, "reviewed_related": ids}, blocking=True
                )
        respond.assert_not_called()
        await hass.services.async_call(
            DOMAIN, "respond_to_invitation", {**data, "reviewed_related": ["22"]}, blocking=True
        )
        respond.assert_called_once_with(empty_account.runtime_data.client, OFFER, accept=True)


async def test_compare_catalog_in_options(hass, empty_account):
    empty_account.runtime_data.data = {
        "42": {"did_int": 42, "device_type": "030B", "device_pwd": "fake", "family": "plug",
               "online": True, "owner": False, "firmware": "011a"}
    }
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    await opts.async_configure(fid, {"next_step_id": "browse"})
    await opts.async_configure(fid, {"device": "42", "report": "firmware_info"})
    with (
        patch("custom_components.switcher_cloud.webapi.get_catalog", side_effect=[
            {"version": "1.31", "hashValue": "mock"}, {"version": "1.32", "hashValue": "mock"}
        ]) as catalogs,
        patch.object(empty_account.runtime_data.client, "read_params") as read,
    ):
        shown = await opts.async_configure(fid, {"check_secondary": True})
        assert shown["step_id"] == "version"
        assert shown["description_placeholders"]["consistent"] == "✗"
        assert shown["description_placeholders"]["secondary"] == "1.32"
        assert catalogs.await_count == 2
        read.assert_not_called()


async def test_password_reset_requires_two_explicit_steps(hass):
    flow = hass.config_entries.flow
    start = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    fid = start["flow_id"]
    await flow.async_configure(fid, {"next_step_id": "reset"})
    email = "guest@example.invalid"
    fields = {"code": "001201", "password": "offline1", "repeat_password": "offline1"}
    with (
        patch("custom_components.switcher_cloud.config_flow.request_reset_code") as request,
        patch("custom_components.switcher_cloud.config_flow.reset_password") as reset,
    ):
        step = await flow.async_configure(fid, {"email": email, "send_code": False})
        assert step["errors"] == {"send_code": "reset_confirm"}
        request.assert_not_called()
        step = await flow.async_configure(fid, {"email": email, "send_code": True})
        assert step["step_id"] == "reset_finish"
        request.assert_called_once_with(email)
        step = await flow.async_configure(fid, {**fields, "confirm": False})
        assert step["errors"] == {"confirm": "reset_confirm"}
        step = await flow.async_configure(fid, {**fields, "code": "123", "confirm": True})
        assert step["errors"] == {"code": "reset_code"}
        step = await flow.async_configure(fid, {**fields, "repeat_password": "no", "confirm": True})
        assert step["errors"] == {"repeat_password": "reset_mismatch"}
        reset.assert_not_called()
        result = await flow.async_configure(fid, {**fields, "confirm": True})
        assert result["reason"] == "password_reset"
        reset.assert_called_once_with(email, "001201", "offline1")
        assert "001201" not in str(result) and "offline1" not in str(result)
        assert not hass.config_entries.async_entries(DOMAIN)


async def test_multi_device_invite_confirmed_once(hass, empty_account):
    co = empty_account.runtime_data
    co.data = {
        str(i): {"did_int": i, "owner": i < 3, "name": f"Device {i}"} for i in range(1, 4)
    }
    flow = hass.config_entries.options
    start = await flow.async_init(empty_account.entry_id)
    assert {"event_options", "schedule_devices", "leave_shared", "nickname"} <= set(start["menu_options"])
    fid = start["flow_id"]
    await flow.async_configure(fid, {"next_step_id": "sharing"})
    await flow.async_configure(fid, {"device": "1", "operation": "invite"})
    with patch("custom_components.switcher_cloud.options.share_many") as share:
        step = await flow.async_configure(fid, {"email": "guest@example.invalid", "additional": ["2"]})
        assert step["step_id"] == "confirm"
        share.assert_not_called()
        result = await flow.async_configure(fid, {"confirm_action": "invite"})
        share.assert_called_once_with(co.client, (1, 2), "guest@example.invalid")
        assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_roster_service_ui_is_read_only(hass, empty_account):
    from custom_components.switcher_cloud.account import Member

    co = empty_account.runtime_data
    co.data = {"1": {"did_int": 1, "owner": True, "name": "Device"}}
    flow = hass.config_entries.options
    fid = (await flow.async_init(empty_account.entry_id))["flow_id"]
    await flow.async_configure(fid, {"next_step_id": "sharing"})
    with patch("custom_components.switcher_cloud.account_ui.members", return_value=[
        Member(11, "owner@example.invalid", "my name", 1),
        Member(23, "guest@example.invalid", "[hello](link)", 2),
    ]):
        step = await flow.async_configure(fid, {"device": "1", "operation": "roster"})
        assert step["step_id"] == "roster"
        assert "#11" in step["description_placeholders"]["owner"]
        assert "#23" in step["description_placeholders"]["others"]
        assert "[hello]" not in step["description_placeholders"]["others"]
        assert (await flow.async_configure(fid, {}))["step_id"] == "sharing"
    flow.async_abort(fid)


async def test_unverified_leave_fails_closed(hass, empty_account):
    co = empty_account.runtime_data
    co.data = {"1": {"did_int": 1, "owner": False, "name": "Device"}}
    flow = hass.config_entries.options
    fid = (await flow.async_init(empty_account.entry_id))["flow_id"]
    await flow.async_configure(fid, {"next_step_id": "leave_shared"})
    with patch.object(co.client, "get_devices", return_value=[{"DID": 1, "UserType": 1}]) as devices, patch.object(co.client, "request") as send:
        step = await flow.async_configure(fid, {"device": "1", "confirm_did": "2", "confirm": True})
        assert step["errors"] == {"base": "leave_confirm"}
        devices.assert_not_called()
        result = await flow.async_configure(fid, {"device": "1", "confirm_did": "1", "confirm": True})
        assert result["reason"] == "stale"
        send.assert_not_called()


@pytest.mark.parametrize("confirm", [False, True])
async def test_schedule_editor_no_unconfirmed_writes(hass, empty_account, confirm):
    from unittest.mock import AsyncMock

    from custom_components.switcher_cloud import schedule_ui

    co = empty_account.runtime_data
    co.data = {"8": {
        "did_int": 8, "family": "plug", "device_type": "030B", "name": "Synthetic",
        "line_no": 0, "boiler": True, "online": True,
    }}
    opts = hass.config_entries.options
    flow_id = (await opts.async_init(empty_account.entry_id))["flow_id"]

    async def step(**args):
        return await opts.async_configure(flow_id, args)

    mock = AsyncMock(side_effect=[{"schedules": []}, {"verified": True}])
    with patch.object(schedule_ui, "_manage", mock):
        first = await step(next_step_id="schedule_devices")
        assert first["step_id"] == "schedule_devices"
        mock.assert_not_called()
        listing = await step(device="8", transport="cloud")
        assert listing["step_id"] == "schedule_list"
        edit = await step(action="create")
        assert edit["step_id"] == "schedule_edit"
        review = await step(start="2035-08-04 18:00:00", end="2035-08-04 18:30:00",
                            enabled=True, days=["mon", "wed"])
        assert review["step_id"] == "schedule_review"
        assert mock.await_count == 1
        result = await step(confirm=confirm)
        assert result["reason"] == ("schedule_saved" if confirm else "cancelled")
        assert mock.await_count == 1 + int(confirm)
        if confirm:
            data = mock.await_args.args[1]
            assert data["end"] - data["start"] == 1800
            assert data["days"] == ["mon", "wed"]
            assert data["transport"] == "cloud" and data["did"] == 8 and data["confirm"]


async def test_event_opt_in_does_not_fetch_inbox(hass, empty_account):
    options = hass.config_entries.options
    fid = (await options.async_init(empty_account.entry_id))["flow_id"]
    with patch("custom_components.switcher_cloud.inbox.fetch_page") as fetch:
        assert (await options.async_configure(fid, {"next_step_id": "event_options"}))[
            "step_id"
        ] == "event_options"
        result = await options.async_configure(fid, {"receive_device_events": True})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        fetch.assert_not_called()
        assert empty_account.runtime_data.inbox.receive_events
        assert not empty_account.runtime_data.inbox.armed


@pytest.mark.parametrize("profile_changed", [False, True])
async def test_breeze_schedule_review_freezes_defaults_and_remote(hass, empty_account, profile_changed):
    from unittest.mock import AsyncMock

    from custom_components.switcher_cloud import schedule_ui

    co = empty_account.runtime_data
    co.data = {"8": {
        "did_int": 8, "family": "aircon", "device_type": "0E01", "line_no": 0,
        "online": True, "remote_id": "ELEC7022", "mode": 4, "fan": 1, "target_temp": 23,
    }}
    opts = hass.config_entries.options
    fid = (await opts.async_init(empty_account.entry_id))["flow_id"]
    manage = AsyncMock(side_effect=[{"schedules": []}, {"verified": True}])
    with patch.object(schedule_ui, "_manage", manage):
        await opts.async_configure(fid, {"next_step_id": "schedule_devices"})
        await opts.async_configure(fid, {"device": "8", "transport": "cloud"})
        await opts.async_configure(fid, {"action": "create"})
        review = await opts.async_configure(fid, {
            "start": "2035-08-04 18:00:00", "enabled": True, "days": ["mon"], "power": True,
        })
        assert review["step_id"] == "schedule_review"
        assert "cool / 23 / low" in review["description_placeholders"]["summary"]
        assert manage.await_count == 1
        co.data["8"] = {**co.data["8"], "mode": 1, "fan": 3, "target_temp": 28}
        if profile_changed:
            co.data["8"]["remote_id"] = "DIFFERENT"
        result = await opts.async_configure(fid, {"confirm": True})
        if profile_changed:
            assert result["reason"] in {"schedule_write_error", "stale"}
            assert manage.await_count == 1
        else:
            assert result["reason"] == "schedule_saved"
            assert manage.await_count == 2
            data = manage.await_args.args[1]
            assert (data["ac_mode"], data["ac_temperature"], data["ac_fan"]) == ("cool", 23, "low")
