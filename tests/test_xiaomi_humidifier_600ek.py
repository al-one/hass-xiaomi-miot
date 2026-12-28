"""xiaomi.humidifier.600ek: entities for the properties and actions of the public spec.

The fixture is the public instance:
https://miot-spec.org/miot-spec-v2/instance?type=urn:miot-spec-v2:device:humidifier:0000A00E:xiaomi-600ek:2:0000D061
"""

from custom_components.xiaomi_miot.core.miot_local_devices import MIOT_LOCAL_MODELS
from custom_components.xiaomi_miot.core.utils import get_customize_via_model
from custom_components.xiaomi_miot.humidifier import HumidifierEntity

MODEL = "xiaomi.humidifier.600ek"


def _names(device, domain):
    names = set()
    for conv in device.converters:
        if conv.domain != domain:
            continue
        if obj := getattr(conv, "prop", None) or getattr(conv, "action", None):
            names.add(obj.full_name)
    return names


def test_600ek_customize_keeps_inherited_values():
    cfg = get_customize_via_model(MODEL)

    # inherited from `*.humidifier.*` and not overridden
    assert cfg["interval_seconds"] == 120
    assert cfg["chunk_coordinators"][0] == {
        "interval": 20, "props": "humidifier.on,mode,target_humidity,fan_level",
    }
    assert "miot_local" not in cfg


def test_600ek_is_local_model():
    assert MODEL in MIOT_LOCAL_MODELS


def test_600ek_entities(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)

    assert _names(device, "sensor") == {
        "environment.relative_humidity",
        "humidifier.fault",
        "humidifier.air_dry_remain_time",
        "clean.self_clean",
        "clean.clean_left_time",
        "delay.delay_remain_time",
        "dm_service.filter_clean",
    }
    assert _names(device, "switch") == {
        "alarm",
        "physical_controls_locked",
        "humidifier.overwet_protect",
        "screen.on",
        "delay",
    }
    assert _names(device, "select") == {"screen.brightness"}
    assert _names(device, "number") == {"delay.delay_time"}
    assert _names(device, "button") == {
        "dm_service.loop_mode",
        "clean.start_self_clean",
        "clean.stop_self_clean",
    }


def test_600ek_humidifier_modes(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)
    conv = next(c for c in device.converters if c.domain == "humidifier")
    entity = HumidifierEntity(device, conv)

    assert entity._attr_available_modes == ["Off", "Constant Humidity", "Sleep", "Strong", "Air-dry"]
    assert (entity.min_humidity, entity.max_humidity) == (40, 70)
