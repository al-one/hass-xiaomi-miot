"""A climate device that is off stays off on updates without a power value (#3089)."""

from homeassistant.components.climate.const import HVACAction, HVACMode

from custom_components.xiaomi_miot.climate import ClimateEntity
from custom_components.xiaomi_miot.core.converters import MiotClimateConv


def test_climate_mode_only_update_keeps_off(make_device, load_miot_spec):
    device = make_device(load_miot_spec("xiaomi.aircondition.ma2.json"))
    conv = next(c for c in device.converters if isinstance(c, MiotClimateConv))
    entity = ClimateEntity(device, conv)
    power = entity._conv_power.full_name
    mode = entity._conv_mode.full_name

    entity.set_state({power: False, mode: "Cool"})
    entity.set_state({mode: "Cool"})

    assert entity._attr_hvac_mode == HVACMode.OFF
    assert entity._attr_hvac_action == HVACAction.OFF
    assert entity._attr_state == HVACMode.OFF
    assert entity._attr_preset_mode is None

    entity.set_state({power: True, mode: "Cool"})

    assert entity._attr_hvac_mode == HVACMode.COOL
    assert entity._attr_hvac_action == HVACAction.COOLING
