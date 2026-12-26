"""zhimi.heater.nb1: ``heater.mode`` (Fan not swing / Fan swing) as the climate swing mode."""

import json
from unittest.mock import AsyncMock

from homeassistant.components.climate import SWING_OFF, SWING_ON, ClimateEntityFeature

from custom_components.xiaomi_miot.climate import ClimateEntity
from custom_components.xiaomi_miot.core.converters import MiotClimateConv
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.core.utils import get_customize_via_model

from .conftest import FIXTURES

MODEL = "zhimi.heater.nb1"


def _climate(device):
    conv = next(c for c in device.converters if isinstance(c, MiotClimateConv))
    return ClimateEntity(device, conv)


def _nb1_spec(hass, *extra_heater_props):
    """The nb1 spec, optionally with more properties in the heater service."""
    dat = json.loads((FIXTURES / f"{MODEL}.json").read_text(encoding="utf-8"))
    heater = next(s for s in dat["services"] if s["iid"] == 2)
    heater["properties"].extend(extra_heater_props)
    return MiotSpec(hass, dat)


def test_nb1_customize():
    cfg = get_customize_via_model(MODEL)
    assert cfg["swing_property"] == "heater.mode"
    assert "climate_translation_key" not in cfg


def test_nb1_mode_is_swing_not_preset(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)
    entity = _climate(device)

    assert entity._attr_swing_modes == [SWING_ON, SWING_OFF]
    assert entity._swing_values == (1, 0)
    assert not getattr(entity, "_attr_preset_modes", None)
    # the standard climate translations are used, so swing states are localized
    assert entity._attr_translation_key != "fan_heater"


async def test_nb1_swing_reads_and_writes_enum_values(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)
    entity = _climate(device)
    attr = entity._conv_swing.attr

    entity.set_state({attr: 1})
    assert entity._attr_swing_mode == SWING_ON
    entity.set_state({attr: 0})
    assert entity._attr_swing_mode == SWING_OFF

    device.async_write = AsyncMock()
    await entity.async_set_swing_mode(SWING_ON)
    await entity.async_set_swing_mode(SWING_OFF)
    written = [call.args[0][entity._conv_swing.full_name] for call in device.async_write.call_args_list]
    # the converter takes value descriptions and encodes them to the raw 1 / 0
    assert written == ["Fan swing", "Fan not swing"]


def test_swing_values_do_not_assume_zero_is_off(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)
    prop = _climate(device)._conv_swing.prop

    prop.value_list = [{"value": 1, "description": "Off"}, {"value": 2, "description": "On"}]
    assert ClimateEntity.swing_values(prop) == (2, 1)
    prop.value_list = [{"value": 5, "description": "Swing"}, {"value": 7, "description": "Stop"}]
    assert ClimateEntity.swing_values(prop) == (5, 7)
    prop.value_list = [{"value": 3, "description": "Fixed"}]
    assert ClimateEntity.swing_values(prop) is None


async def test_swing_property_outside_the_climate_converter(make_device, load_miot_spec):
    """A property with no converter of its own (another service) still becomes the swing mode."""
    spec = load_miot_spec(f"{MODEL}.json")
    name = "private_service.return_to_middle"
    device = make_device(spec, model=MODEL, customizes={"swing_property": name})
    assert not any(getattr(c, "prop", None) is spec.get_property(name) for c in device.converters)

    entity = _climate(device)
    conv = entity._conv_swing
    assert entity._attr_supported_features & ClimateEntityFeature.SWING_MODE
    assert conv.prop is spec.get_property(name)
    assert entity._swing_values is None  # bool property
    assert conv.attr in entity.listen_attrs
    assert device.find_converter(conv.full_name) is conv

    entity.set_state({conv.attr: True})
    assert entity._attr_swing_mode == SWING_ON
    device.async_write = AsyncMock()
    await entity.async_set_swing_mode(SWING_OFF)
    device.async_write.assert_awaited_once_with({conv.full_name: False})


def test_unknown_swing_property_is_reported(make_device, load_miot_spec, caplog):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL, customizes={"swing_property": "fan.oscillating"})
    entity = _climate(device)
    assert not entity._attr_supported_features & ClimateEntityFeature.SWING_MODE
    assert entity._conv_swing is None
    assert "fan.oscillating" in caplog.text


def test_swing_property_wins_over_vertical_swing(hass, make_device):
    vertical = {
        "iid": 9,
        "type": "urn:miot-spec-v2:property:vertical-swing:00000018:zhimi-nb1:1",
        "description": "Vertical Swing",
        "format": "bool",
        "access": ["read", "write", "notify"],
    }
    device = make_device(_nb1_spec(hass, vertical), model=MODEL)
    entity = _climate(device)
    assert entity._conv_swing.prop.full_name == "heater.mode"
    assert entity._swing_values == (1, 0)

    entity.set_state({"heater.mode": 1, "heater.vertical_swing": False})
    assert entity._attr_swing_mode == SWING_ON


def test_vertical_swing_without_swing_property(hass, make_device):
    vertical = {
        "iid": 9,
        "type": "urn:miot-spec-v2:property:vertical-swing:00000018:zhimi-nb1:1",
        "description": "Vertical Swing",
        "format": "bool",
        "access": ["read", "write", "notify"],
    }
    device = make_device(_nb1_spec(hass, vertical), model=MODEL, customizes={})
    entity = _climate(device)
    assert entity._conv_swing.prop.full_name == "heater.vertical_swing"
    assert entity._swing_values is None
