"""Tests for the Xiaomi TV 6095 API probe and state handling."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.components.media_player import MediaPlayerState

import custom_components.xiaomi_miot.media_player as media_player_module
from custom_components.xiaomi_miot.media_player import (
    MITV_POLL_TIMEOUT,
    MitvMediaPlayerEntity,
    MiotMediaPlayerEntity,
)


def make_mitv_entity(hass):
    ent = MitvMediaPlayerEntity.__new__(MitvMediaPlayerEntity)
    ent.hass = hass
    ent._host = "192.0.2.1"
    ent._api_key = "api-key"
    ent._hmac_key = "hmac-key"
    ent._mitv_6095_state = True
    ent._state_attrs = {"6095_state": True}
    ent._vars = {}
    ent._config = {"conn_mode": "auto"}
    ent._available = True
    ent._attr_state = MediaPlayerState.IDLE
    ent._prop_state = None
    ent._speaker_mode_switch = None
    ent._attr_media_image_url = None
    ent._attr_app_id = None
    ent._attr_app_name = None
    ent.device = SimpleNamespace(
        _local_state=False,
        _local_backoff_until=0,
        data={"updater": "cloud"},
        name_model="Living Room TV(xiaomi.tv.fsprov1)",
    )
    ent.logger = logging.getLogger("test.mitv")
    ent.custom_config_integer = lambda key, default=None: default
    ent.custom_config_bool = lambda key, default=None: default
    ent.async_update_apps = AsyncMock()
    return ent


async def test_mitv_update_runs_parent_and_6095_probe_concurrently(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    parent_started = asyncio.Event()
    probe_started = asyncio.Event()

    async def fake_parent_update(self):
        parent_started.set()
        await asyncio.wait_for(probe_started.wait(), 1)
        self._available = False

    async def fake_request(path, **kwargs):
        probe_started.set()
        await asyncio.wait_for(parent_started.wait(), 1)
        ent.set_mitv_6095_state(True)
        return {
            "url": "http://null:6095/mfs?foo=1",
            "token": "token-1",
            "pkg": "com.example.app",
            "label": "Example",
            "clz": "MainActivity",
        }

    monkeypatch.setattr(MiotMediaPlayerEntity, "async_update", fake_parent_update)
    monkeypatch.setattr(ent, "async_request_mitv_api", fake_request)

    await asyncio.wait_for(ent.async_update(), 1)

    assert ent._available is False
    assert ent._mitv_6095_state is True
    assert ent._state_attrs["6095_state"] is True
    assert ent._state_attrs["app_current"] == "Example - com.example.app"
    assert ent._state_attrs["app_page"] == "MainActivity"
    assert ent._state_attrs["capture"].startswith("http://192.0.2.1:6095/mfs?")


async def test_mitv_update_applies_probe_failure_even_if_parent_replaces_attrs(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    parent_can_finish = asyncio.Event()

    async def fake_parent_update(self):
        await parent_can_finish.wait()
        self._available = False
        self._state_attrs = {"state_updater": "local"}

    async def fake_request(path, **kwargs):
        ent.set_mitv_6095_state(False)
        parent_can_finish.set()
        return {}

    monkeypatch.setattr(MiotMediaPlayerEntity, "async_update", fake_parent_update)
    monkeypatch.setattr(ent, "async_request_mitv_api", fake_request)

    await ent.async_update()

    assert ent._mitv_6095_state is False
    assert ent._state_attrs["6095_state"] is False
    ent.async_update_apps.assert_awaited_once()


class FakeResponse:
    def __init__(self, text):
        self._text = text

    async def read(self):
        return self._text.encode()


class FakeRequest:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self.response

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.get_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return FakeRequest(self.response, self.error)


async def test_async_request_mitv_api_uses_aiohttp_and_updates_reachability(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    session = FakeSession(response=FakeResponse(json.dumps({
        "msg": "success",
        "data": {"status": 0},
    })))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    data = await ent.async_request_mitv_api(
        "controller",
        params={"action": "isalive"},
        timeout=2,
    )

    assert data == {"status": 0}
    assert ent._mitv_6095_state is True
    assert ent._state_attrs["6095_state"] is True
    url, kwargs = session.get_calls[0]
    assert url == "http://192.0.2.1:6095/controller"
    assert kwargs["params"] == [("action", "isalive")]
    assert kwargs["timeout"].total == 2


async def test_async_request_mitv_api_marks_unreachable_on_timeout(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    session = FakeSession(error=asyncio.TimeoutError())
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    data = await ent.async_request_mitv_api(
        "controller",
        params={"action": "capturescreen"},
        timeout=MITV_POLL_TIMEOUT,
    )

    assert data == {}
    assert ent._mitv_6095_state is False
    assert ent._state_attrs["6095_state"] is False


async def test_mitv_state_is_forced_off_when_local_and_6095_are_down(hass):
    ent = make_mitv_entity(hass)
    ent._mitv_6095_state = False
    ent._state_attrs["6095_state"] = False
    ent.device = SimpleNamespace(_local_state=False, data={"updater": "cloud"})

    assert ent.state == MediaPlayerState.OFF


async def test_mitv_state_is_forced_off_when_local_state_unknown_and_probe_down(hass):
    ent = make_mitv_entity(hass)
    ent._mitv_6095_state = False
    ent._state_attrs["6095_state"] = False
    ent.device = SimpleNamespace(_local_state=None, data={"updater": "local"})

    assert ent.state == MediaPlayerState.OFF


async def test_async_request_mitv_api_sanitizes_params(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    session = FakeSession(response=FakeResponse(json.dumps({
        "msg": "success",
        "data": {},
    })))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    await ent.async_request_mitv_api(
        "controller",
        params={"action": "play", "none": None, "flag": True, "num": 3},
        timeout=2,
    )

    _, kwargs = session.get_calls[0]
    assert kwargs["params"] == [
        ("action", "play"),
        ("flag", "True"),
        ("num", "3"),
    ]


async def test_async_request_mitv_api_invalid_json_logs_request_params(hass, monkeypatch, caplog):
    ent = make_mitv_entity(hass)
    session = FakeSession(response=FakeResponse("not-json"))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    with caplog.at_level(logging.WARNING):
        data = await ent.async_request_mitv_api(
            "controller",
            params={"action": "capturescreen"},
        )

    assert data == {}
    assert ent._mitv_6095_state is True
    assert "Invalid response data" in caplog.text
    assert "capturescreen" in caplog.text


async def test_async_request_mitv_api_without_host_skips_request(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    ent._host = ""
    session = FakeSession(response=FakeResponse("{}"))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    data = await ent.async_request_mitv_api("controller", params={"action": "isalive"})

    assert data == {}
    assert ent._mitv_6095_state is False
    assert session.get_calls == []


async def test_mitv_update_propagates_probe_cancellation(hass, monkeypatch):
    ent = make_mitv_entity(hass)

    async def fake_parent_update(self):
        return None

    async def fake_request(path, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(MiotMediaPlayerEntity, "async_update", fake_parent_update)
    monkeypatch.setattr(ent, "async_request_mitv_api", fake_request)

    with pytest.raises(asyncio.CancelledError):
        await ent.async_update()


async def test_mitv_update_cancels_probe_when_parent_fails(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    probe_started = asyncio.Event()
    probe_cancelled = asyncio.Event()

    async def fake_parent_update(self):
        await asyncio.wait_for(probe_started.wait(), 1)
        raise RuntimeError("parent failed")

    async def fake_request(path, **kwargs):
        probe_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            probe_cancelled.set()
            raise

    monkeypatch.setattr(MiotMediaPlayerEntity, "async_update", fake_parent_update)
    monkeypatch.setattr(ent, "async_request_mitv_api", fake_request)

    with pytest.raises(RuntimeError, match="parent failed"):
        await ent.async_update()

    assert probe_cancelled.is_set()


async def test_mitv_probe_recovery_clears_local_backoff(hass, monkeypatch):
    ent = make_mitv_entity(hass)
    ent._mitv_6095_state = False
    ent._state_attrs["6095_state"] = False
    ent.device._local_backoff_until = 12345

    async def fake_parent_update(self):
        return None

    async def fake_request(path, **kwargs):
        ent.set_mitv_6095_state(True)
        return {}

    monkeypatch.setattr(MiotMediaPlayerEntity, "async_update", fake_parent_update)
    monkeypatch.setattr(ent, "async_request_mitv_api", fake_request)

    await ent.async_update()

    assert ent.device._local_backoff_until == 0


async def test_set_mitv_6095_state_recovery_clears_backoff_outside_poll(hass):
    ent = make_mitv_entity(hass)
    ent._mitv_6095_state = False
    ent.device._local_backoff_until = 12345

    ent.set_mitv_6095_state(True)

    assert ent.device._local_backoff_until == 0


async def test_mitv_state_not_forced_off_in_cloud_connection_mode(hass):
    ent = make_mitv_entity(hass)
    ent._config = {"conn_mode": "cloud"}
    ent._mitv_6095_state = False
    ent._state_attrs["6095_state"] = False
    ent.device = SimpleNamespace(_local_state=False, data={"updater": "local"})

    assert ent.state == MediaPlayerState.IDLE


async def test_mitv_state_is_not_forced_off_when_6095_is_reachable(hass):
    ent = make_mitv_entity(hass)
    ent._mitv_6095_state = True
    ent._state_attrs["6095_state"] = True
    ent.device = SimpleNamespace(_local_state=False, data={"updater": "cloud"})

    assert ent.state == MediaPlayerState.IDLE


def mitv_warnings(caplog):
    return [r for r in caplog.records if r.name == "test.mitv" and r.levelno >= logging.WARNING]


@pytest.mark.parametrize("standby_response", ["", "{}", '{"msg": "screen is off"}', "not-json"])
async def test_mitv_probe_error_is_logged_once_until_it_recovers(hass, monkeypatch, caplog, standby_response):
    """A TV in standby can keep answering on port 6095 without success (#3073)."""
    ent = make_mitv_entity(hass)
    session = FakeSession(response=FakeResponse(standby_response))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    with caplog.at_level(logging.DEBUG, logger="test.mitv"):
        for _ in range(3):
            assert await ent.async_probe_mitv_screen() == {}
        assert len(session.get_calls) == 3
        assert len(mitv_warnings(caplog)) == 1
        assert ent._mitv_6095_state is True

        session.response = FakeResponse('{"msg": "success", "data": {"pkg": "com.example.app"}}')
        assert await ent.async_probe_mitv_screen() == {"pkg": "com.example.app"}
        assert len(mitv_warnings(caplog)) == 1

        session.response = FakeResponse(standby_response)
        await ent.async_probe_mitv_screen()
        assert len(mitv_warnings(caplog)) == 2


async def test_mitv_command_errors_are_always_logged(hass, monkeypatch, caplog):
    ent = make_mitv_entity(hass)
    session = FakeSession(response=FakeResponse("{}"))
    monkeypatch.setattr(media_player_module, "async_get_clientsession", lambda hass: session)

    with caplog.at_level(logging.WARNING, logger="test.mitv"):
        await ent.async_probe_mitv_screen()
        caplog.clear()
        for _ in range(2):
            await ent.async_request_mitv_api("controller", params={"action": "keyevent", "keycode": "home"})

    assert len(mitv_warnings(caplog)) == 2
