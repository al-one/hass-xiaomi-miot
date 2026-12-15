"""Tests for Xiaomi Smart Pet Food Feeder 2 (iv2001 / pi2001) cloud API and mapping."""

import copy
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.xiaomi_miot import DOMAIN
from custom_components.xiaomi_miot.binary_sensor import BinarySensorEntity
from custom_components.xiaomi_miot.button import ButtonEntity
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.number import NumberEntity
from custom_components.xiaomi_miot.sensor import SensorEntity


MODEL_IV = "xiaomi.feeder.iv2001"
MODEL_PI = "xiaomi.feeder.pi2001"


def _raw_feeder_spec(model_suffix="iv2001"):
    return {
        "type": f"urn:miot-spec-v2:device:pet-feeder:0000A06C:xiaomi-{model_suffix}:1",
        "services": [
            {
                "iid": 2,
                "type": f"urn:miot-spec-v2:service:pet-feeder:00007847:xiaomi-{model_suffix}:1",
                "properties": [
                    {"iid": 1, "type": f"urn:miot-spec-v2:property:fault:00000009:xiaomi-{model_suffix}:1", "description": "Fault", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 6, "type": f"urn:miot-spec-v2:property:pet-food-left-level:0000010E:xiaomi-{model_suffix}:1", "description": "Pet Food Left Level", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 7, "type": f"urn:miot-spec-v2:property:target-feeding-measure:000000F1:xiaomi-{model_suffix}:1", "description": "Target Feeding Measure", "format": "uint8", "access": ["read", "write"], "value-range": [0, 150, 1]},
                    {"iid": 11, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 13, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 15, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 18, "type": f"urn:miot-spec-v2:property:eaten-food-measure:0000018B:xiaomi-{model_suffix}:1", "description": "Eaten Food Measure", "format": "uint16", "access": ["read", "notify"]},
                    {"iid": 20, "type": f"urn:miot-spec-v2:property:eaten-food-measure:0000018B:xiaomi-{model_suffix}:1", "description": "Eaten Food Measure", "format": "uint16", "access": ["read", "notify"]},
                    {"iid": 22, "type": f"urn:miot-spec-v2:property:eaten-food-measure:0000018B:xiaomi-{model_suffix}:1", "description": "Eaten Food Measure", "format": "uint16", "access": ["read", "notify"]},
                    {"iid": 23, "type": f"urn:miot-spec-v2:property:eaten-food-measure:0000018B:xiaomi-{model_suffix}:1", "description": "Eaten Food Measure", "format": "uint16", "access": ["read", "notify"]},
                    {"iid": 26, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 28, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 32, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "Status", "format": "uint8", "access": ["read", "notify"]},
                ],
                "actions": [
                    {"iid": 1, "type": f"urn:miot-spec-v2:action:pet-food-out:0000286D:xiaomi-{model_suffix}:1", "in": [7]},
                ],
            },
            {
                "iid": 4,
                "type": f"urn:miot-spec-v2:service:battery:00007805:xiaomi-{model_suffix}:1",
                "properties": [
                    {"iid": 1, "type": f"urn:miot-spec-v2:property:battery-level:00000014:xiaomi-{model_suffix}:1", "description": "Battery Level", "format": "bool", "access": ["read", "notify"]},
                ],
            },
            {
                "iid": 5,
                "type": f"urn:miot-spec-v2:service:pet-feeder-costom:00007801:xiaomi-{model_suffix}:1",
                "properties": [
                    {"iid": 5, "type": f"urn:xiaomi-spec:property:food-intake-rate:00000005:xiaomi-{model_suffix}:1", "description": "Percentage of meals eaten", "format": "uint8", "access": ["read", "write", "notify"], "value-range": [10, 90, 1]},
                    {"iid": 9, "type": f"urn:miot-spec-v2:property:status:00000007:xiaomi-{model_suffix}:1", "description": "state of affairs", "format": "uint8", "access": ["notify"]},
                    {"iid": 17, "type": f"urn:xiaomi-spec:property:device-timezone:0000000d:xiaomi-{model_suffix}:1", "description": "device-timezone", "format": "int32", "access": ["read", "notify"]},
                ],
            },
            {
                "iid": 6,
                "type": f"urn:miot-spec-v2:service:desiccant:00007848:xiaomi-{model_suffix}:1",
                "properties": [
                    {"iid": 1, "type": f"urn:miot-spec-v2:property:desiccant-left-level:0000010F:xiaomi-{model_suffix}:1", "description": "Desiccant Left Level", "format": "uint8", "access": ["read", "notify"]},
                    {"iid": 2, "type": f"urn:miot-spec-v2:property:desiccant-left-time:00000110:xiaomi-{model_suffix}:1", "description": "Desiccant Left Time", "format": "uint16", "access": ["read", "notify"]},
                ],
            },
        ],
    }


@pytest.fixture
def feeder_device(hass, make_device):
    async def create(model=MODEL_IV, mode="auto"):
        suffix = model.split(".")[-1]
        spec = MiotSpec(hass, copy.deepcopy(_raw_feeder_spec(suffix)))
        path = Path("custom_components/xiaomi_miot/core/miot_specs_extend.json")
        extension = json.loads(path.read_text(encoding="utf-8"))[model]
        device = make_device(spec, model=model, customizes={
            **DEVICE_CUSTOMIZES[model], "extend_miot_specs": extension,
        })
        config = {"username": "test-user", "conn_mode": mode}
        device.entry.get_config = lambda key=None, default=None: config.get(key, default)
        hass.data[DOMAIN]["miot_specs"][model] = spec
        device.spec = None
        device.converters.clear()
        await device.get_spec()
        device.init_converters()
        return device
    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "local", "cloud"])
async def test_iv2001_selection_exclusions_and_battery_bool(feeder_device, mode):
    device = await feeder_device(MODEL_IV, mode=mode)

    sensor_mis = {c.mi for c in device.converters if c.domain == "sensor"}
    assert "prop.2.22" in sensor_mis
    assert "prop.2.18" not in sensor_mis
    assert "prop.2.20" not in sensor_mis
    assert "prop.2.23" not in sensor_mis
    assert "prop.2.28" not in sensor_mis
    assert "prop.4.1" not in sensor_mis  # bool battery_level excluded from sensor
    assert any(c.attr == "eaten_today" and c.domain == "sensor" for c in device.converters)

    binary_convs = [c for c in device.converters if c.domain == "binary_sensor" and c.mi == "prop.4.1"]
    assert len(binary_convs) == 1
    assert BinarySensorEntity(device, binary_convs[0]).device_class == "battery"

    bowl_conv = next(c for c in device.converters if c.domain == "sensor" and c.mi == "prop.2.22")
    bowl_entity = SensorEntity(device, bowl_conv)
    assert bowl_entity.icon == "mdi:bowl-mix"
    if mode != "cloud":
        assert bowl_entity.entity_id.endswith("_bowl_food_weight")

    measure_conv = next(c for c in device.converters if c.domain == "number" and c.mi == "prop.2.7")
    measure_entity = NumberEntity(device, measure_conv)
    assert measure_entity.native_unit_of_measurement == "g"
    assert measure_entity.device_class == "weight"
    if mode != "cloud":
        assert measure_entity.native_min_value == 10
        assert measure_entity.native_max_value == 150
        assert measure_entity.native_step == 10

    intake_conv = next(c for c in device.converters if c.domain == "number" and c.mi == "prop.5.5")
    intake_entity = NumberEntity(device, intake_conv)
    assert intake_entity.native_unit_of_measurement == "%"
    if mode != "cloud":
        assert intake_entity.entity_id.endswith("_low_intake_threshold")
        assert intake_entity.native_min_value == 10
        assert intake_entity.native_max_value == 90
        assert intake_entity.native_step == 10

    mapping = device.miot_mapping()
    mapped_props = {(v["siid"], v["piid"]) for v in mapping.values()}
    assert (2, 22) in mapped_props
    assert (2, 18) not in mapped_props
    assert (2, 20) not in mapped_props
    assert (2, 23) not in mapped_props
    assert (6, 1) not in mapped_props
    assert (6, 2) not in mapped_props


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "cloud"])
async def test_pi2001_selects_bowl_weight_and_excludes_dead_props(feeder_device, mode):
    device = await feeder_device(MODEL_PI, mode=mode)

    sensor_mis = {c.mi for c in device.converters if c.domain == "sensor"}
    assert "prop.2.22" in sensor_mis
    assert "prop.2.18" not in sensor_mis
    assert "prop.2.20" not in sensor_mis
    assert "prop.2.23" not in sensor_mis
    assert any(c.attr == "eaten_today" and c.domain == "sensor" for c in device.converters)


@pytest.mark.asyncio
async def test_iv2001_pet_feeder_cloud_updates_caches_and_isolates_errors(feeder_device):
    device = await feeder_device(MODEL_IV, mode="auto")
    device.info.data["did"] = "123456789"
    device.__dict__.pop("did", None)
    device.info.data["uid"] = "10001"
    device.info.data["home_id"] = "20002"
    device.props["device_timezone-5-17"] = 28800

    calls = []

    async def fake_request_api(api, data, **kwargs):
        calls.append(api)
        if api == "eco/pet-feeder-new/petFeederEventApi/getHasEatRecord":
            assert data["deviceId"] == "123456789"
            assert data["userId"] == "10001"
            assert data["timeZoneOffSetSeconds"] == 28800
            return {"code": 0, "result": 42}
        if api == "v2/home/standard_consumable_items":
            assert data["home_id"] == 20002
            assert data["owner_id"] == 10001
            return {
                "code": 0,
                "result": {
                    "items": [
                        {
                            "consumes_data": [
                                {
                                    "did": "123456789",
                                    "details": [
                                        {"prop": "prop.6.1", "state": 1, "value": 85, "left_time": "600.0"},
                                    ],
                                }
                            ]
                        }
                    ]
                },
            }
        return {}

    device.cloud = SimpleNamespace(
        user_id="10001",
        async_request_api=AsyncMock(side_effect=fake_request_api),
    )

    attrs = await device.update_pet_feeder_cloud()
    assert attrs["eaten_today"] == 42
    assert attrs["desiccant.desiccant_left_level"] == 85
    assert attrs["desiccant.desiccant_left_time"] == 25
    assert calls == [
        "eco/pet-feeder-new/petFeederEventApi/getHasEatRecord",
        "v2/home/standard_consumable_items",
    ]

    # Second call within 6h reuses cached desiccant without re-calling consumables API.
    calls.clear()
    attrs2 = await device.update_pet_feeder_cloud()
    assert calls == ["eco/pet-feeder-new/petFeederEventApi/getHasEatRecord"]
    assert attrs2["desiccant.desiccant_left_level"] == 85

    # Offline device stays unavailable when live request fails and only cache exists.
    device.available = False
    device.cloud.async_request_api = AsyncMock(side_effect=RuntimeError("network down"))
    attrs3 = await device.update_pet_feeder_cloud()
    assert attrs3 == {}
    assert device.available is False

    # After 6h cache expiry, consumables API is called again.
    device.data["_pet_feeder_consumables_at"] -= timedelta(hours=7)
    device.cloud.async_request_api = AsyncMock(side_effect=fake_request_api)
    calls.clear()
    await device.update_pet_feeder_cloud()
    assert "v2/home/standard_consumable_items" in calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_measure", "expected_portions"),
    [
        (None, 1),
        (0, 1),
        (1, 1),
        (10, 1),
        (20, 2),
        (150, 15),
        (200, 15),
    ],
)
async def test_pet_food_out_action_params_converts_grams_to_portions(
    feeder_device, raw_measure, expected_portions
):
    device = await feeder_device(MODEL_IV, mode="auto")
    if raw_measure is not None:
        device.props["target_feeding_measure-2-7"] = raw_measure
    device.async_write = AsyncMock()

    conv = next(c for c in device.converters if c.domain == "button" and c.mi == "action.2.1")
    button = ButtonEntity(device, conv)
    await button.async_press()

    device.async_write.assert_awaited_once_with({button.attr: [expected_portions]})
