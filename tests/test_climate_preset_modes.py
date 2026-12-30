"""Climate devices that only have a mode property, such as bath heaters (#3098)."""

from unittest.mock import AsyncMock

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.climate.const import HVACAction, HVACMode

from custom_components.xiaomi_miot.climate import ClimateEntity
from custom_components.xiaomi_miot.core.converters import MiotClimateConv
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec

BATH_HEATER_MODES = [
    "Idle", "Fan", "Heat", "Ventilate", "Dry", "Defog", "Quick Heat", "Quick Defog",
]


def bath_heater_spec(hass, modes, with_power=False):
    properties = [
        {
            "iid": 1,
            "type": "urn:miot-spec-v2:property:mode:00000008:test-heater:1",
            "description": "Mode",
            "format": "uint8",
            "access": ["read", "write", "notify"],
            "value-list": [
                {"value": value, "description": name} for value, name in enumerate(modes)
            ],
        },
        {
            "iid": 2,
            "type": "urn:miot-spec-v2:property:target-temperature:00000021:test-heater:1",
            "description": "Target Temperature",
            "format": "uint8",
            "access": ["read", "write", "notify"],
            "unit": "celsius",
            "value-range": [25, 45, 1],
        },
    ]
    if with_power:
        properties.append({
            "iid": 3,
            "type": "urn:miot-spec-v2:property:on:00000006:test-heater:1",
            "description": "Switch Status",
            "format": "bool",
            "access": ["read", "write", "notify"],
        })
    return MiotSpec(hass, {
        "type": "urn:miot-spec-v2:device:bath-heater:0000A028:test-heater:1",
        "description": "Bath Heater",
        "services": [{
            "iid": 2,
            "type": "urn:miot-spec-v2:service:ptc-bath-heater:0000783B:test-heater:1",
            "description": "PTC Bath Heater",
            "properties": properties,
        }],
    })


@pytest.fixture
def make_climate(hass, make_device):
    def _make(modes=BATH_HEATER_MODES, with_power=False):
        device = make_device(bath_heater_spec(hass, modes, with_power))
        device.async_write = AsyncMock()
        conv = next(c for c in device.converters if isinstance(c, MiotClimateConv))
        return ClimateEntity(device, conv)

    return _make


def report_mode(entity, mode):
    entity.set_state({entity._conv_mode.full_name: mode})


@pytest.mark.parametrize(("preset", "hvac_mode", "hvac_action"), [
    ("Quick Heat", HVACMode.HEAT, HVACAction.HEATING),
    ("Ventilate", HVACMode.FAN_ONLY, HVACAction.FAN),
    ("Defog", HVACMode.DRY, HVACAction.DRYING),
    ("Quick Defog", HVACMode.DRY, HVACAction.DRYING),
])
async def test_preset_is_not_reported_as_off(make_climate, preset, hvac_mode, hvac_action):
    entity = make_climate()
    report_mode(entity, "Idle")
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.hvac_action == HVACAction.OFF

    report_mode(entity, preset)

    assert entity.preset_mode == preset
    assert entity.hvac_mode == hvac_mode
    assert entity.hvac_action == hvac_action


async def test_turn_off_while_a_preset_is_running(make_climate):
    entity = make_climate()
    report_mode(entity, "Idle")
    report_mode(entity, "Quick Heat")

    assert entity.supported_features & ClimateEntityFeature.TURN_OFF
    await entity.async_turn_off()

    entity.device.async_write.assert_awaited_once_with({entity._conv_mode.full_name: "Idle"})


async def test_leave_a_preset_for_the_plain_mode(make_climate):
    entity = make_climate()
    report_mode(entity, "Quick Heat")

    await entity.async_set_hvac_mode(HVACMode.HEAT)

    entity.device.async_write.assert_awaited_once_with({entity._conv_mode.full_name: "Heat"})


async def test_unknown_preset_keeps_the_running_mode(make_climate):
    entity = make_climate(["Idle", "Fan", "Heat", "Baby Care"])
    report_mode(entity, "Fan")
    report_mode(entity, "Baby Care")
    assert entity.hvac_mode == HVACMode.FAN_ONLY

    report_mode(entity, "Idle")
    report_mode(entity, "Baby Care")
    assert entity.preset_mode == "Baby Care"
    assert entity.hvac_mode not in (None, HVACMode.OFF)
    assert entity.hvac_mode in entity.hvac_modes


async def test_only_presets_never_reports_off(make_climate):
    entity = make_climate(["Idle", "Baby Care"])
    report_mode(entity, "Idle")
    report_mode(entity, "Baby Care")
    assert entity.preset_mode == "Baby Care"
    assert entity.hvac_mode is None


async def test_power_property_still_decides(make_climate):
    entity = make_climate(with_power=True)
    power = entity._conv_power.full_name
    mode = entity._conv_mode.full_name

    entity.set_state({power: False, mode: "Quick Heat"})
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.preset_mode is None

    entity.set_state({power: True, mode: "Quick Heat"})
    assert entity.hvac_mode == HVACMode.AUTO
    assert entity.preset_mode == "Quick Heat"
