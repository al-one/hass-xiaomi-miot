"""Color mode of lights that keep both the last color and the last color temperature."""
import pytest
from homeassistant.components.light import ColorMode

from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.light import LightEntity

URN = "urn:miot-spec-v2:device:light:0000A001:yeelink-color5:1"
RED = (255, 0, 0)


def _prop(iid, name, fmt, **kwargs):
    return {
        "iid": iid,
        "type": f"urn:miot-spec-v2:property:{name}:00000000:yeelink-color5:1",
        "description": name,
        "format": fmt,
        "access": ["read", "write", "notify"],
        **kwargs,
    }


def _light(hass, make_device, model):
    spec = MiotSpec(hass, {
        "type": URN,
        "description": "Light",
        "services": [{
            "iid": 2,
            "type": "urn:miot-spec-v2:service:light:00007802:yeelink-color5:1",
            "description": "Light",
            "properties": [
                _prop(1, "on", "bool"),
                _prop(3, "color-temperature", "uint32", unit="kelvin", **{"value-range": [1700, 6500, 1]}),
                _prop(4, "color", "uint32", unit="rgb", **{"value-range": [1, 16777215, 1]}),
                _prop(5, "mode", "uint8", **{"value-list": [
                    {"value": 1, "description": "Color"},
                    {"value": 2, "description": "Day"},
                ]}),
            ],
        }],
    })
    # customizes=None: use the ones in DEVICE_CUSTOMIZES for the model
    device = make_device(spec, model=model, customizes=None)
    conv = next(c for c in device.converters if c.domain == "light")
    return LightEntity(device, conv)


def _poll(mode):
    return {"light.on": True, "light.color_temperature": 6500, "light.color": RED, "light.mode": mode}


@pytest.mark.parametrize(("mode", "color_mode"), [
    ("Day", ColorMode.COLOR_TEMP),
    ("Color", ColorMode.RGB),
])
def test_color_mode_follows_the_mode_property(hass, make_device, mode, color_mode):
    light = _light(hass, make_device, "yeelink.light.color5")

    light.set_state(_poll(mode))

    assert light.effect == mode
    assert light.color_mode == color_mode


def test_color_mode_changes_when_the_stored_value_is_written_again(hass, make_device):
    light = _light(hass, make_device, "yeelink.light.color5")
    light.set_state(_poll("Day"))

    light.set_state({"light.on": True, "light.color": RED})
    assert light.color_mode == ColorMode.RGB

    light.set_state({"light.on": True, "light.color_temperature": 6500})
    assert light.color_mode == ColorMode.COLOR_TEMP

    # A write of something else keeps it
    light.set_state({"light.on": True})
    assert light.color_mode == ColorMode.COLOR_TEMP


def test_color_mode_follows_the_changed_value_when_the_mode_is_missing(hass, make_device):
    light = _light(hass, make_device, "yeelink.light.color5")
    light.set_state(_poll("Day"))

    light.set_state({"light.on": True, "light.color_temperature": 4000, "light.color": RED})

    assert light.color_mode == ColorMode.COLOR_TEMP


def test_color_mode_without_a_map_follows_the_changed_value(hass, make_device):
    light = _light(hass, make_device, "test.light.color")
    light.set_state(_poll("Day"))
    assert light.color_mode == ColorMode.RGB

    light.set_state({"light.on": True, "light.color_temperature": 4000})
    assert light.color_mode == ColorMode.COLOR_TEMP
