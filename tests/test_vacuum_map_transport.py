"""Offline tests for vacuum map signing, download, and decoding."""

import asyncio
import base64
from datetime import datetime, timezone
from email.utils import format_datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
import zlib

import aiohttp
import pytest

from custom_components.xiaomi_miot.core import vacuum_map
from custom_components.xiaomi_miot.core.vacuum_map import VacuumMapClient, VacuumMapError
from custom_components.xiaomi_miot.core.xiaomi_cloud import MiotCloud

NOW = 1_800_000_000
OBJ_NAME = "test-private-map"
URL = "https://cnbj1.fds.api.xiaomi.com/maps/mock?Signature=synthetic%2Bvalue"
ENDPOINT = "/v2/home/get_interim_file_url_pro"


def signed(url=URL, expires=NOW + 120, **result):
    return {"code": 0, "result": {"url": url, "expires_time": expires, **result}}


def packed(data):
    return base64.b64encode(zlib.compress(json.dumps(data).encode()))


class Download:
    def __init__(self, status=200, chunks=(), headers=None, content_length=None):
        self.status = status
        self._chunks = chunks
        self.headers = headers or {}
        self.content_length = content_length
        self.content = self
        self.closed = False
        self.bytes_read = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def iter_chunked(self, size):
        for chunk in self._chunks:
            assert len(chunk) <= size
            self.bytes_read += len(chunk)
            yield chunk


@pytest.fixture
def transport(hass, monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(vacuum_map, "_epoch_now", lambda: clock.now)
    cloud = MiotCloud(hass, "test-user", "test-password", "cn", "xiaomiio")
    cloud.user_id = "test-account"
    cloud.async_request_api = AsyncMock(return_value=signed())
    session = Mock()
    context = MagicMock()
    context.__aenter__.return_value = session
    factory = Mock(return_value=context)
    monkeypatch.setattr(vacuum_map, "ClientSession", factory)
    return VacuumMapClient(hass), cloud, session, factory, clock


async def test_same_signed_url_downloads_changed_content(transport):
    client, cloud, session, factory, _ = transport
    session.get.side_effect = [
        Download(chunks=[packed({"frame": 1})]), Download(chunks=[packed({"frame": 2})]),
    ]
    assert await client.async_fetch(cloud, OBJ_NAME) == {"frame": 1}
    assert await client.async_fetch(cloud, OBJ_NAME) == {"frame": 2}
    cloud.async_request_api.assert_awaited_once_with(
        ENDPOINT, {"obj_name": OBJ_NAME}, method="POST", debug=False, timeout=15, raise_timeout=True,
    )
    assert session.get.call_count == 2
    for args, kwargs in session.get.call_args_list:
        assert str(args[0]) == URL
        assert kwargs["allow_redirects"] is False
    assert isinstance(factory.call_args.kwargs["cookie_jar"], aiohttp.DummyCookieJar)
    assert factory.call_args.kwargs["trust_env"] is False
    assert factory.call_args.kwargs["auto_decompress"] is False
    assert "cookies" not in factory.call_args.kwargs
    assert "auth" not in factory.call_args.kwargs
    assert factory.return_value.__aexit__.await_count == 2


async def test_plain_json_map_download(transport):
    client, cloud, session, _, _ = transport
    client = VacuumMapClient(client._hass, model='xtl.vacuum.xm2216', did='test-device')
    payload = {'fields': ['', '', '', '[{"room_id": 7, "name": "Kitchen"}]']}
    session.get.return_value = Download(chunks=[json.dumps(payload).encode()])
    assert await client.async_fetch(cloud, OBJ_NAME) == payload


@pytest.mark.parametrize("change", ["clock", "cloud", "account", "region", "object", "clear"])
async def test_signing_cache_is_scoped_and_expires(transport, change):
    client, cloud, session, _, clock = transport
    cloud.async_request_api.side_effect = [signed(), signed(expires=NOW + 240)]
    session.get.side_effect = [Download(chunks=[packed({})]), Download(chunks=[packed({})])]
    await client.async_fetch(cloud, OBJ_NAME)
    obj = OBJ_NAME
    sign = cloud.async_request_api
    if change == "clock":
        clock.now += 119  # Still valid, but within the refresh margin.
    elif change == "cloud":
        cloud = SimpleNamespace(
            user_id=cloud.user_id, username=cloud.username, default_server=cloud.default_server,
            sid=cloud.sid, async_request_api=sign,
        )
    elif change == "account":
        cloud.user_id = "new-account"
    elif change == "region":
        cloud.default_server = "de"
    elif change == "object":
        obj = "new-object"
    else:
        client.clear()
    await client.async_fetch(cloud, obj)
    assert sign.await_count == 2


async def test_clear_during_signing_does_not_repopulate_cache(transport):
    client, cloud, session, _, _ = transport
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_sign(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return signed()

    cloud.async_request_api.side_effect = delayed_sign
    session.get.side_effect = [Download(chunks=[packed({})]), Download(chunks=[packed({})])]
    fetching = asyncio.create_task(client.async_fetch(cloud, OBJ_NAME))
    await entered.wait()
    client.clear()
    release.set()
    await fetching
    await client.async_fetch(cloud, OBJ_NAME)
    assert cloud.async_request_api.await_count == 2


async def test_signed_url_that_expires_while_signing_is_not_downloaded(transport):
    client, cloud, session, _, clock = transport

    async def delayed_sign(*_args, **_kwargs):
        clock.now = NOW + 121
        return signed()

    cloud.async_request_api.side_effect = delayed_sign
    with pytest.raises(VacuumMapError, match="expired"):
        await client.async_fetch(cloud, OBJ_NAME)
    session.get.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("second_status", [200, 403])
async def test_denied_download_reissues_signed_url_once(transport, status, second_status):
    client, cloud, session, _, _ = transport
    new_url = URL + "&fresh=1"
    cloud.async_request_api.side_effect = [signed(), signed(new_url)]
    denied = Download(status)
    session.get.side_effect = [denied, Download(second_status, [packed({"reissued": True})])]
    if second_status == 200:
        assert await client.async_fetch(cloud, OBJ_NAME) == {"reissued": True}
    else:
        with pytest.raises(VacuumMapError, match="HTTP 403"):
            await client.async_fetch(cloud, OBJ_NAME)
    assert cloud.async_request_api.await_count == 2
    assert [str(call.args[0]) for call in session.get.call_args_list] == [URL, new_url]
    assert denied.closed


_WEEKDAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _asctime(seconds):
    dt = datetime.fromtimestamp(seconds, timezone.utc)
    return f"{_WEEKDAYS[dt.weekday()]} {_MONTHS[dt.month - 1]} {dt.day:2d} {dt:%H:%M:%S %Y}"


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(("header", "seconds"), [
    ("17", 17.0),
    (format_datetime(datetime.fromtimestamp(NOW + 29, timezone.utc), usegmt=True), 29.0),
    (_asctime(NOW + 29), 29.0),
    ("invalid", None),
])
async def test_rate_limited_download_exposes_retry_after(transport, header, seconds, status):
    client, cloud, session, _, _ = transport
    session.get.return_value = Download(status, headers={"Retry-After": header})
    with pytest.raises(VacuumMapError, match=f"HTTP {status}") as caught:
        await client.async_fetch(cloud, OBJ_NAME)
    assert caught.value.retry_after == seconds
    assert cloud.async_request_api.await_count == session.get.call_count == 1


@pytest.mark.parametrize("url", [
    URL.replace("https:", "http:"),
    URL.replace("xiaomi.com", "xiaomi.com.invalid"),
    URL.replace("cnbj1.fds.", ""),
    URL.replace(".com/", ".com:444/"),
    URL.replace("//", "//user:secret@"),
    URL.replace("//", "//@"),
    URL + "#fragment",
])
async def test_unsafe_url_is_rejected_before_request(transport, url):
    client, cloud, session, _, _ = transport
    cloud.async_request_api.return_value = signed(url)
    with pytest.raises(VacuumMapError, match="URL") as caught:
        await client.async_fetch(cloud, OBJ_NAME)
    assert url not in str(caught.value)
    session.get.assert_not_called()


@pytest.mark.parametrize("result", [signed(method="PUT"), signed(expires=float("inf")),
                                    {"code": 2, "result": {}}, [signed()]])
async def test_invalid_signature_response_does_not_download(transport, result):
    client, cloud, session, _, _ = transport
    cloud.async_request_api.return_value = result
    with pytest.raises(VacuumMapError, match="signing"):
        await client.async_fetch(cloud, OBJ_NAME)
    session.get.assert_not_called()


async def test_redirect_is_not_followed(transport):
    client, cloud, session, _, _ = transport
    session.get.return_value = Download(302, headers={"Location": "https://other.invalid"})
    with pytest.raises(VacuumMapError, match="HTTP 302"):
        await client.async_fetch(cloud, OBJ_NAME)
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("declared", [True, False])
async def test_oversized_download_stops_consuming_stream(transport, monkeypatch, declared):
    client, cloud, session, _, _ = transport
    monkeypatch.setattr(vacuum_map, "_MAX_DOWNLOAD_BYTES", 8)
    response = Download(chunks=[b"12345678", b"9", b"unread"], content_length=15 if declared else None)
    session.get.return_value = response
    with pytest.raises(VacuumMapError, match="too large"):
        await client.async_fetch(cloud, OBJ_NAME)
    assert response.closed
    assert response.bytes_read == (0 if declared else 9)


@pytest.mark.parametrize("raw", [
    b"invalid : base64", base64.b64encode(b"invalid-zlib"),
    base64.b64encode(zlib.compress(b"{}")[:-1]),
    base64.b64encode(zlib.compress(b"{}") + b"trailing"),
    base64.b64encode(zlib.compress(b"not-json")), packed(["not a map"]),
])
async def test_corrupt_download_raises_safe_decode_error(transport, raw):
    client, cloud, session, _, _ = transport
    session.get.return_value = Download(chunks=[raw])
    with pytest.raises(VacuumMapError, match="decode") as caught:
        await client.async_fetch(cloud, OBJ_NAME)
    assert caught.value.retry_after is None
    assert raw.decode() not in str(caught.value)


async def test_inflated_data_is_bounded(transport, monkeypatch):
    client, cloud, session, _, _ = transport
    monkeypatch.setattr(vacuum_map, "_MAX_JSON_BYTES", 20)
    session.get.return_value = Download(chunks=[packed({"frame": "x" * 1000})])
    with pytest.raises(VacuumMapError, match="decode.*too large"):
        await client.async_fetch(cloud, OBJ_NAME)


async def test_signing_timeout_does_not_start_download(transport):
    client, cloud, session, _, _ = transport
    cloud.async_request_api.side_effect = TimeoutError(URL)
    with pytest.raises(VacuumMapError, match='signing request timed out') as caught:
        await client.async_fetch(cloud, OBJ_NAME)
    assert URL not in str(caught.value)
    session.get.assert_not_called()


@pytest.mark.parametrize('stage', ['signing', 'download', 'decode'])
async def test_cloud_account_change_discards_in_flight_result(transport, monkeypatch, stage):
    client, cloud, session, _, _ = transport
    download = Download(chunks=[packed({'frame': 1})])
    session.get.return_value = download

    async def sign(*_args, **_kwargs):
        cloud.user_id = 'new-account'
        return signed()

    def get(*_args, **_kwargs):
        cloud.user_id = 'new-account'
        return download

    def decode(_data):
        cloud.user_id = 'new-account'
        return {'frame': 1}

    if stage == 'signing':
        cloud.async_request_api.side_effect = sign
    elif stage == 'download':
        session.get.side_effect = get
    else:
        monkeypatch.setattr(vacuum_map, '_decode_map', decode)

    with pytest.raises(VacuumMapError, match='cloud scope changed'):
        await client.async_fetch(cloud, OBJ_NAME)
    if stage == 'signing':
        session.get.assert_not_called()
