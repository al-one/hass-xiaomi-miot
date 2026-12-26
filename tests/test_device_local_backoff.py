"""Local miio polls should back off after repeated failures instead of stalling
every coordinator cycle."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import custom_components.xiaomi_miot.core.device as device_module
import custom_components.xiaomi_miot.core.mini_miio as mini_miio_module
from custom_components.xiaomi_miot.core.device import (
    LOCAL_BACKOFF_SECONDS,
    LOCAL_POLL_TIMEOUT,
    Device,
    DeviceInfo,
    MiotDevice,
)
from custom_components.xiaomi_miot.core.mini_miio import AsyncMiIO
from custom_components.xiaomi_miot.core.utils import DeviceException

MODEL = "test.device.model"
MAPPING = {"switch.on": {"siid": 2, "piid": 1}}
RESULT = [{"did": "test-device", "siid": 2, "piid": 1, "code": 0, "value": True}]


class SlowSocket:
    def settimeout(self, value):
        self.timeout = value

    async def connect(self, addr):
        return None

    def sendto(self, data):
        pass

    async def recv(self, *args):
        await asyncio.sleep(5)
        return b""

    def close(self):
        pass


class ConnectErrorSocket(SlowSocket):
    async def connect(self, addr):
        raise OSError("Network is unreachable")


def make_device(hass, mode="auto", auto_cloud=True):
    config = {"username": "test-user", "conn_mode": mode}
    entry = SimpleNamespace(
        hass=hass,
        id="test-entry",
        cloud=SimpleNamespace(user_id="test-user"),
        get_config=lambda key=None, default=None: config.get(key, default),
        get_cloud_device=AsyncMock(return_value=None),
    )
    device = Device(DeviceInfo({
        "did": "test-device",
        "model": MODEL,
        "name": "Protection switch",
        "mac": "aa:bb:cc:dd:ee:ff",
        "pid": 0,
    }), entry)
    device.local = SimpleNamespace(
        get_max_properties=lambda mapping: 6,
        async_get_properties_for_mapping=AsyncMock(
            return_value=RESULT, side_effect=DeviceException("offline"),
        ),
    )
    device.cloud = SimpleNamespace(
        user_id="test-user",
        async_get_properties_for_mapping=AsyncMock(return_value=RESULT),
        async_set_props=AsyncMock(return_value=RESULT),
        async_do_action=AsyncMock(return_value={"code": 0}),
    )
    device.custom_config_bool = (
        lambda key, default=None: key in ("miot_local", "auto_cloud")
    ) if auto_cloud else (lambda key, default=None: key == "miot_local")
    device.decode = lambda value: {}
    device.dispatch = lambda value, **kwargs: None
    return device


async def poll(device, auto_cloud=True):
    return await device.update_miot_status(
        mapping=MAPPING, max_properties=6, auto_cloud=auto_cloud,
    )


async def test_failed_local_polls_skip_local_and_fall_back_to_cloud(hass):
    device = make_device(hass)
    for _ in range(3):
        await poll(device)

    assert device._local_fails == 3
    assert device.local_backoff_active is True
    assert device.local.async_get_properties_for_mapping.await_count == 3

    await poll(device)
    assert device.local.async_get_properties_for_mapping.await_count == 3
    assert device.cloud.async_get_properties_for_mapping.await_count == 4
    assert device._local_state is False
    assert device.available is True


async def test_local_backoff_grows_exponentially_and_caps(hass):
    device = make_device(hass)
    device._local_fails = 2
    assert device.apply_local_failure_backoff() == 0

    for fails, delay in [
        (3, LOCAL_BACKOFF_SECONDS),
        (4, LOCAL_BACKOFF_SECONDS * 2),
        (5, LOCAL_BACKOFF_SECONDS * 4),
        (6, 1800),
        (7, 1800),
        (1000, 1800),
    ]:
        device._local_fails = fails
        assert device.apply_local_failure_backoff() == delay


async def test_successful_local_poll_clears_backoff_and_failures(hass):
    device = make_device(hass)
    for _ in range(3):
        await poll(device)
    assert device.local_backoff_active is True

    device._local_backoff_until = 0
    device.local.async_get_properties_for_mapping = AsyncMock(return_value=RESULT)
    await poll(device)

    assert device._local_fails == 0
    assert device._local_backoff_until == 0
    assert device._local_state is True
    assert device.available is True
    assert device.cloud.async_get_properties_for_mapping.await_count == 3


async def test_local_only_mode_keeps_retrying_without_backoff(hass):
    device = make_device(hass, mode="local")
    for _ in range(4):
        await poll(device)

    assert device.local.async_get_properties_for_mapping.await_count == 4
    assert device._local_backoff_until == 0
    assert device.local_backoff_active is False
    device.cloud.async_get_properties_for_mapping.assert_not_awaited()


async def test_auto_mode_without_cloud_fallback_keeps_retrying_local(hass):
    device = make_device(hass, auto_cloud=False)
    for _ in range(4):
        await poll(device, auto_cloud=False)

    assert device.local.async_get_properties_for_mapping.await_count == 4
    assert device._local_backoff_until == 0
    assert device.local_backoff_active is False
    device.cloud.async_get_properties_for_mapping.assert_not_awaited()
    assert device.available is False
    assert device.miot_results.errors is not None


async def test_local_poll_tries_once_with_request_timeout(hass):
    device = make_device(hass)
    device.local = MiotDevice(hass, SimpleNamespace(
        send=AsyncMock(return_value={"result": RESULT}),
    ))

    await device.update_miot_status(mapping=MAPPING, max_properties=6)

    assert device.local.miio.send.await_args.kwargs == {
        "tries": 1,
        "timeout": LOCAL_POLL_TIMEOUT,
    }


async def test_slow_local_request_times_out_and_falls_back_to_cloud(hass, monkeypatch):
    monkeypatch.setattr(device_module, "LOCAL_POLL_TIMEOUT", 0.05)
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", SlowSocket)
    device = make_device(hass)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)
    miio.delta_ts = 123
    miio.device_id = 123
    device.local = MiotDevice(hass, miio)

    started = time.monotonic()
    result = await poll(device)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert result.is_valid
    assert device._local_fails == 1
    assert miio.delta_ts is None
    assert device.cloud.async_get_properties_for_mapping.await_count == 1
    assert device.available is True


async def test_slow_local_request_marks_device_unavailable_without_cloud(hass, monkeypatch):
    monkeypatch.setattr(device_module, "LOCAL_POLL_TIMEOUT", 0.05)
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", SlowSocket)
    device = make_device(hass, auto_cloud=False)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)
    miio.delta_ts = 123
    miio.device_id = 123
    device.local = MiotDevice(hass, miio)

    for _ in range(3):
        result = await poll(device, auto_cloud=False)

    assert not result.is_valid
    assert device._local_fails == 3
    assert device.available is False
    assert "Unable to discover the device" in str(result.errors)
    device.cloud.async_get_properties_for_mapping.assert_not_awaited()


async def test_cancelled_send_resets_delta_ts(hass, monkeypatch):
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", SlowSocket)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)
    miio.delta_ts = 123
    miio.device_id = 123

    with pytest.raises(asyncio.TimeoutError):
        async with asyncio.timeout(0.02):
            await miio.send("get_properties", [], tries=1)

    assert miio.delta_ts is None


async def test_ping_timeout_returns_offline_none(hass, monkeypatch):
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", SlowSocket)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)

    assert await miio.send("miIO.info", tries=1, timeout=0.05) is None

    local = MiotDevice(hass, miio)
    with pytest.raises(DeviceException, match="Unable to discover the device"):
        await local.async_info(tries=1, timeout=0.05)


async def test_connect_error_returns_offline_none(hass, monkeypatch):
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", ConnectErrorSocket)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)

    assert await miio.send("miIO.info", tries=1, timeout=0.05) is None

    local = MiotDevice(hass, miio)
    with pytest.raises(DeviceException, match="Unable to discover the device"):
        await local.async_info(tries=1, timeout=0.05)


async def test_async_info_with_cached_delta_ts_detects_offline_in_two_tries(hass, monkeypatch):
    monkeypatch.setattr(mini_miio_module, "AsyncSocket", SlowSocket)
    miio = AsyncMiIO("192.0.2.1", "0" * 32)
    miio.delta_ts = 123
    miio.device_id = 123
    local = MiotDevice(hass, miio)

    with pytest.raises(DeviceException, match="Unable to discover the device"):
        await local.async_info(tries=2, timeout=0.05)


async def test_miio2miot_poll_passes_tries_and_timeout(hass):
    device = make_device(hass)
    device.local = SimpleNamespace()
    device.miio2miot = SimpleNamespace(
        async_get_miot_props=AsyncMock(return_value=RESULT),
        entity_attrs=lambda: {},
    )

    await poll(device)

    assert device.miio2miot.async_get_miot_props.await_args.kwargs == {
        "tries": 1,
        "timeout": LOCAL_POLL_TIMEOUT,
    }


async def test_manual_read_success_clears_backoff(hass):
    device = make_device(hass)
    device.spec = SimpleNamespace()
    device._local_state = True
    device._local_backoff_until = time.monotonic() + 100
    device.local.async_get_properties_for_mapping = AsyncMock(return_value=RESULT)

    result = await device.async_get_properties(MAPPING, update_entity=False)

    assert result == {"switch.on": True}
    assert device._local_backoff_until == 0


async def test_chunked_local_read_passes_timeout_per_request(hass):
    miio = SimpleNamespace(send=AsyncMock(return_value={"result": RESULT}))
    local = MiotDevice(hass, miio)
    mapping = {
        "switch.a": {"siid": 2, "piid": 1},
        "switch.b": {"siid": 2, "piid": 2},
    }

    results = await local.async_get_properties_for_mapping(
        did="test-device",
        mapping=mapping,
        max_properties=1,
        tries=1,
        timeout=0.05,
    )

    assert len(results) == 2
    assert miio.send.await_count == 2
    assert all(
        call.kwargs == {"tries": 1, "timeout": 0.05}
        for call in miio.send.await_args_list
    )


async def test_default_direct_reads_keep_retries(hass):
    responses = [{"did": "test-device", "siid": 2, "piid": 1, "code": 0, "value": True}]
    miio = SimpleNamespace(send=AsyncMock(return_value={"result": responses}))
    local = MiotDevice(hass, miio)

    await local.async_get_properties_for_mapping(did="test-device", mapping=MAPPING)
    assert "tries" not in miio.send.await_args.kwargs

    miio.send.return_value = {"result": {"model": MODEL}}
    await local.async_info()
    assert miio.send.await_args.kwargs == {"tries": 2}
