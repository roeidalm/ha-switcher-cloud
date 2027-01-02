"""Report session isolation, bounded reads, and opt-in for the vendor's HTTP API."""

import json
import struct
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
from homeassistant.exceptions import ServiceValidationError

from custom_components.switcher_cloud import api, webapi
from custom_components.switcher_cloud.const import CONF_HTTP_REPORTS

PATH = "PlugApi/Plug/ILSwitchRecord"
SAMPLE = bytes(78) + struct.pack("<7H", 3, 0x301, 0x706, 0x204, 2, 7, 1) + b"12sample\0Z"


def test_only_live_session_has_token():
    assert api._web_token(SAMPLE) == "sample"
    for length in range(len(SAMPLE)):
        assert api._web_token(SAMPLE[:length]) is None
    for body in (
        bytes(256),
        SAMPLE.replace(b"sample", b"\xffample"),
        SAMPLE.replace(b"\x01\x03", b"\x06\x07"),
    ):
        assert api._web_token(body) is None
    client = api.SwitcherClient("test", "test")
    client._web_token = "sample"
    client.uid = 123
    with pytest.raises(api.SwitcherApiError):
        client.web_credentials()
    client._ready.set()
    assert client.web_credentials() == (123, "sample")
    client.close()
    assert client._web_token is None
    with pytest.raises(api.SwitcherApiError):
        client.web_credentials()


@pytest.fixture
def net(hass, monkeypatch):
    client = Mock()
    client.web_credentials.return_value = (123, "sample")
    co = Mock(hass=hass, client=client)
    co.config_entry.options = {CONF_HTTP_REPORTS: True}
    response = Mock(status=200, content_length=None)
    response.body = json.dumps({"errorCode": 0, "data": {"Rows": []}}).encode()

    async def stream(size):
        for pos in range(0, len(response.body), size):
            yield response.body[pos : pos + size]

    response.content.iter_chunked = stream
    session = Mock()

    @asynccontextmanager
    async def request(*args, **kwargs):
        yield response

    session.request.side_effect = request
    monkeypatch.setattr(webapi, "async_create_clientsession", Mock(return_value=session))
    return co, response, session


async def test_disabled_by_default(net):
    co, _, session = net
    co.config_entry.options = {}
    with pytest.raises(ServiceValidationError):
        await webapi.post(co, PATH, {})
    session.request.assert_not_called()
    co.client.web_credentials.assert_not_called()


async def test_fixed_endpoints(net):
    co, _, session = net
    for path in (PATH, "WindowCurtains/SwitchRecord", "IRApi/ControlRecord"):
        assert await webapi.post(co, path, {"DID": 321}) == {"Rows": []}
        args, kw = session.request.call_args
        assert args == ("POST", "http://il-papi.ogemray-server.com/" + path)
        assert kw["allow_redirects"] is False
        assert kw["json" if path == PATH else "data"] == {"DID": 321, "UID": 123, "Token": "sample"}
    for path, data in (("https://example.invalid", {}), (PATH, {"UID": 99})):
        with pytest.raises(api.SwitcherApiError):
            await webapi.post(co, path, data)
    assert session.request.call_count == session.detach.call_count == 3


async def test_public_catalog_never_sends_session(net):
    co, response, session = net
    co.config_entry.options = {}
    response.body = b'{"version":"01.23","hashValue":"ok","filename":"ignore","authCode":"x"}'
    assert await webapi.get_catalog(co, "S201_2.5", 0) == {"version": "01.23", "hashValue": "ok"}
    co.client.web_credentials.assert_not_called()
    kw = session.request.call_args.kwargs
    assert set(kw["params"]) == {"firmType", "firmKey", "version", "Status"}
    assert kw["allow_redirects"] is False
    with pytest.raises(api.SwitcherApiError):
        await webapi.get_catalog(co, "S201_2.5", 1)
    assert session.request.call_count == 1


@pytest.mark.parametrize("key", ["S202_2.5", "S203_2.5", "S204_2.5"])
async def test_secondary_catalog_has_no_session_or_followup(net, key):
    co, response, session = net
    response.body = (
        b'{"version":"03.21","hashValue":"ok","authCode":"private",'
        b'"url":"https://invalid.example/device.bin"}'
    )
    result = await webapi.get_catalog(co, key, 2)
    assert result == {"version": "03.21", "hashValue": "ok"}
    session.request.assert_called_once()
    args, kwargs = session.request.call_args
    assert args == ("GET", "http://appapi.switcher.co.il/Switcher/rest/getFirmwareVersion")
    assert kwargs["params"] == {"version": "0", "firmKey": key, "firmType": "2", "Status": "1"}
    assert kwargs["allow_redirects"] is False and "sample" not in repr(kwargs)
    assert not co.client.mock_calls


@pytest.mark.parametrize(
    ("key", "slot"), [("S201_2.5", 2), ("S202_2.5", 2.0), ("S203_2.5", "2"), ("S205_2.5", 2)]
)
async def test_unknown_secondary_pair_never_contacts_catalog(net, key, slot):
    co, _, session = net
    with pytest.raises(api.SwitcherApiError):
        await webapi.get_catalog(co, key, slot)
    session.request.assert_not_called()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (307, b"{}"),
        (200, b" " * 1_048_577),
        (200, b"sample"),
        (200, b"[]"),
        (200, b'{"errorCode":1,"data":{},"msg":"sample"}'),
        (200, b'{"errorCode":0,"data":"sample"}'),
    ],
)
async def test_responses_fail_closed(net, status, body):
    co, response, session = net
    response.body = body
    response.status = status
    with pytest.raises(api.SwitcherApiError) as exc:
        await webapi.post(co, PATH, {})
    assert "sample" not in str(exc.value)
    session.detach.assert_called_once()


async def test_public_catalog_size_metadata_only(net):
    co, response, session = net
    response.body = b'{"version":"1.23","hashValue":"ok","size":1000,"url":"ignore","authCode":"x"}'
    assert await webapi.get_catalog(co, "S201_2.5", 0) == {
        "version": "1.23", "hashValue": "ok", "size": 1000,
    }
    co.client.web_credentials.assert_not_called()
    session.request.assert_called_once()
