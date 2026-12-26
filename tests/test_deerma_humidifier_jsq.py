"""deerma.humidifier.jsq: expose water/tank status as binary sensors."""

from custom_components.xiaomi_miot.core.utils import get_customize_via_model

MODEL = "deerma.humidifier.jsq"


def _props(device, domain):
    return {c.prop.name for c in device.converters if c.domain == domain and getattr(c, "prop", None)}


def test_jsq_customize_keeps_chunk_and_adds_binary_sensors():
    cfg = get_customize_via_model(MODEL)

    assert cfg["chunk_properties"] == 1
    assert cfg["binary_sensor_properties"] == "water_status,tank_status"
    # inherited from the deerma.humidifier.* wildcard
    assert cfg["switch_properties"] == "alarm"


def test_jsq_binary_sensor_entities(make_device, load_miot_spec):
    device = make_device(load_miot_spec(f"{MODEL}.json"), model=MODEL)

    assert _props(device, "binary_sensor") == {"water_status", "tank_status"}
    assert "water_status" not in _props(device, "sensor")
    assert "tank_status" not in _props(device, "sensor")
