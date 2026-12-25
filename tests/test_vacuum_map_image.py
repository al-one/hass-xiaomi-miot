"""Tests for the vacuum map ImageEntity platform."""

import base64
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import zlib

import pytest

from custom_components.xiaomi_miot import camera as camera_platform
from custom_components.xiaomi_miot import image as image_platform
from custom_components.xiaomi_miot.core.const import DOMAIN, SUPPORTED_DOMAINS
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec


FIXTURE = Path(__file__).parent / "fixtures" / "xiaomi.vacuum.ov42gl.json"


def _sample_map_data(width=4, height=4):
    grid = bytes([0, 1, 2, 2] * height)
    return {
        "width": width,
        "height": height,
        "origin_x": -100,
        "origin_y": -200,
        "resolution": 50,
        "map_data": base64.b64encode(zlib.compress(grid)).decode("ascii"),
        "map_room_info": [{"grid_id": 2, "color": 1}],
        "have_pile": 0,
        "position": {"x": 0, "y": 0, "yaw": 0},
        "paths": [],
        "fb_regions": [],
        "fb_walls": [],
    }


def _make_fake_coordinator():
    listeners = []

    class FakeCoordinator:
        def async_add_listener(self, cb):
            listeners.append(cb)
            return lambda: listeners.remove(cb) if cb in listeners else None

        def notify(self):
            for cb in list(listeners):
                cb()

    return FakeCoordinator()


def _make_entity(hass, map_data=None):
    spec = MiotSpec(hass, json.loads(FIXTURE.read_text()))
    vsrv = spec.get_service("vacuum")
    coordinator = _make_fake_coordinator()
    device = SimpleNamespace(
        model="xiaomi.vacuum.ov42gl",
        did="123456",
        name="H50 Pro",
        name_model="H50 Pro(xiaomi.vacuum.ov42gl)",
        unique_id="aa:bb:cc:dd:ee:ff",
        info=SimpleNamespace(
            unique_id="aa:bb:cc:dd:ee:ff",
            mac="aa:bb:cc:dd:ee:ff",
            model="xiaomi.vacuum.ov42gl",
            name="H50 Pro",
            firmware_version="1.0.0",
            hardware_version="1.0.0",
            home_room="",
            miot_type=spec.type,
            miio_info=SimpleNamespace(
                model="xiaomi.vacuum.ov42gl",
                mac_address="aa:bb:cc:dd:ee:ff",
                firmware_version="1.0.0",
                hardware_version="1.0.0",
                raw={},
            ),
        ),
        data={"vacuum_map": map_data} if map_data is not None else {},
        vacuum_map_coordinator=coordinator,
        entry=SimpleNamespace(get_config=lambda key, default=None: default),
        hass=hass,
        hass_device_info={},
        miot_device=None,
        miot_entity=None,
        miio2miot=None,
        _exclude_miot_properties=[],
        _unreadable_properties=[],
        use_local=False,
        use_cloud=True,
        available=True,
        entry_id="test_entry",
        config={},
        log=logging.getLogger(__name__),
        spec=spec,
        props={},
        local=None,
        cloud=None,
        coordinators=[],
        custom_config=lambda key, default=None: default,
        custom_config_bool=lambda key, default=False: default,
        custom_config_list=lambda key, default=None: default,
        custom_config_integer=lambda key, default=None: default,
        custom_config_number=lambda key, default=None: default,
        add_entities=lambda *args, **kwargs: None,
        add_listener=lambda *args, **kwargs: None,
    )
    config = {
        "hass": hass,
        "name": "H50 Pro",
        "device": device,
        "model": device.model,
        "unique_id": device.unique_id,
    }
    entity = image_platform.RobotMapImageEntity(hass, config, vsrv)
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    return entity, device, coordinator


def test_image_platform_registered_and_camera_removed():
    assert "image" in SUPPORTED_DOMAINS
    assert not hasattr(camera_platform, "RobotMapCamera")


@pytest.mark.asyncio
async def test_robot_map_image_renders_png_caches_and_updates_on_toggle(hass):
    entity, device, coordinator = _make_entity(hass)
    await entity.async_added_to_hass()

    assert entity.entity_id.startswith("image.")
    assert entity.content_type == "image/png"
    assert entity.image_last_updated is None
    assert entity.state is None
    assert await entity.async_image() is None

    map_data = _sample_map_data()
    device.data["vacuum_map"] = map_data
    coordinator.notify()

    first_updated = entity.image_last_updated
    assert first_updated is not None
    assert entity.state == first_updated.isoformat()
    assert entity.extra_state_attributes["width"] == 4
    assert entity.extra_state_attributes["height"] == 4

    png1 = await entity.async_image()
    assert png1 is not None and png1.startswith(b"\x89PNG\r\n\x1a\n")

    # Same object reference hits render cache and does not churn timestamp
    coordinator.notify()
    assert entity.image_last_updated == first_updated
    png2 = await entity.async_image()
    assert png2 is png1

    # Toggling a layer switch invalidates image_last_updated and re-renders
    base_switch = entity._toggle_entity_ids()[0]
    hass.states.async_set(base_switch, "off")
    await hass.async_block_till_done()
    assert entity.image_last_updated >= first_updated
    png3 = await entity.async_image()
    assert png3 is not None and png3 is not png1
