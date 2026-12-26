"""Local property writes for token-only Gerwin curtains."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.xiaomi_miot.core.device import Device, DeviceInfo, MiotDevice


@pytest.mark.parametrize(
    ("model", "configured_did", "lan_id", "expected_did"),
    [
        ("gerwin.curtain.gm35xm", "", 12345678, "12345678"),
        ("gerwin.curtain.gm35xm", "explicit", 12345678, "explicit"),
        ("gerwin.curtain.gm35xm", "", None, ""),
        ("gerwin.curtain.25xm", "", 12345678, ""),
    ],
)
async def test_curtain_lan_write_did(hass, model, configured_did, lan_id, expected_did):
    entry = SimpleNamespace(hass=hass, cloud=None, get_config=lambda key, default=None: default)
    device = Device(DeviceInfo({"model": model, "did": configured_did}), entry)
    miio = SimpleNamespace(device_id=lan_id, send=AsyncMock(return_value={"result": []}))
    device.local = MiotDevice(hass, miio)
    position = {"siid": 2, "piid": 4, "did": configured_did, "value": 10}
    explicit = {"siid": 2, "piid": 5, "did": "preserve", "value": False}

    await device.async_set_properties([position.copy(), explicit.copy()])

    miio.send.assert_awaited_once_with(
        "set_properties", [{**position, "did": expected_did}, explicit]
    )
