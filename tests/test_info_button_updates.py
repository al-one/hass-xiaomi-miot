"""The info button must not write a new state when the device info is unchanged."""

from unittest.mock import MagicMock

from custom_components.xiaomi_miot.button import ButtonEntity

MODEL = "xiaomi.airp.mb5"


async def test_unchanged_info_does_not_write_state(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)
    button = ButtonEntity(device, device.find_converter("button.info"))
    button.hass = device.hass
    button.added = True
    button._async_write_ha_state = MagicMock()

    device.dispatch_info()
    device.dispatch_info()
    device.dispatch_info()

    assert button._async_write_ha_state.call_count == 1
