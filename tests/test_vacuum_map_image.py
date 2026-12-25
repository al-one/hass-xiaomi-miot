"""Tests for the vacuum map ImageEntity platform."""

import asyncio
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
from custom_components.xiaomi_miot.vacuum import MiotVacuumEntity
from custom_components.xiaomi_miot.core.const import DOMAIN, SUPPORTED_DOMAINS
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.core.vacuum_map import VacuumMapError, VacuumMapSource, _decode_map
from custom_components.xiaomi_miot.core.vacuum_map_codec import _aes_cbc_encrypt, derive_map_key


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


@pytest.mark.parametrize('mode', ['local', 'cloud'])
async def test_account_mode_reads_map_name_on_demand(make_device, load_miot_spec, mode):
    model = "xiaomi.vacuum.ov42gl"
    device = make_device(load_miot_spec(f"{model}.json"), model=model)
    device.entry.get_config = {"username": "test-user", "conn_mode": mode}.get
    prop = device.vacuum_map_property
    get_properties = AsyncMock(return_value=[{
        "siid": prop.siid, "piid": prop.iid, "code": 0, "value": '{"obj_name":"map-current"}',
    }])
    device.cloud = SimpleNamespace(user_id='test-user', default_server='cn')
    if mode == 'local':
        device.local = SimpleNamespace(async_get_properties_for_mapping=get_properties)
    else:
        device.cloud.async_get_properties_for_mapping = get_properties
    map_data = _sample_map_data()
    source = VacuumMapSource.for_device(device, device.hass)
    download = source.client.async_fetch = AsyncMock(return_value=map_data)

    assert await device.update_vacuum_map() == map_data
    download.assert_awaited_once_with(device.cloud, "map-current")
    get_properties.assert_awaited_once()
    assert prop.full_name not in device.props


@pytest.mark.parametrize('rate_limited', [False, True])
async def test_image_and_vacuum_share_map_request(hass, make_device, load_miot_spec, rate_limited):
    model = 'xiaomi.vacuum.ov42gl'
    device = make_device(load_miot_spec(f'{model}.json'), model=model)
    device.entry.get_config = {'username': 'test-user', 'conn_mode': 'cloud'}.get
    prop = device.vacuum_map_property
    device.props[prop.full_name] = 'map-a'
    image_requested = asyncio.Event()

    async def read_name(*args):
        image_requested.set()
        return [{'siid': prop.siid, 'piid': prop.iid, 'code': 0, 'value': 'map-a'}]

    device.cloud = SimpleNamespace(default_server='cn', user_id='test-user',
                                   async_get_properties_for_mapping=read_name)
    entity = object.__new__(MiotVacuumEntity)
    entity.hass = hass
    entity.device = device
    config = {'vacuum_map_type': 'interim_file', 'vacuum_map_name': 'map-a',
              'vacuum_map_template': '{{ map_obj }}'}
    entity.custom_config = config.get
    assert entity._setup_vacuum_map()

    entered, release = asyncio.Event(), asyncio.Event()
    map_data = _sample_map_data()

    async def fetch(*args):
        entered.set()
        await release.wait()
        if rate_limited:
            raise VacuumMapError('Rate limited', retry_after=120)
        return map_data

    download = entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    vacuum_task = asyncio.create_task(entity._async_fetch_vacuum_map_object(entity._vacuum_map_request()))
    await entered.wait()
    image_task = asyncio.create_task(device.update_vacuum_map())
    await image_requested.wait()
    release.set()
    room_map, image_map = await asyncio.gather(vacuum_task, image_task)
    assert room_map == image_map == (None if rate_limited else map_data)
    if rate_limited:
        assert await device.update_vacuum_map() is None
    download.assert_awaited_once_with(device.cloud, 'map-a')
    entity._remove_vacuum_map()


async def test_map_image_not_registered_without_coordinator(hass):
    _, device, _ = _make_entity(hass)
    device.vacuum_map_coordinator = None
    hass.data[DOMAIN] = {'add_entities': {}, 'entities': {}, 'miot_specs': {device.model: device.spec}}
    added = []
    await image_platform.async_setup_platform(
        hass, {'device': device, 'model': device.model, 'name': device.name}, added.extend,
    )
    assert added == []


@pytest.mark.asyncio
async def test_robot_map_image_renders_png_caches_and_updates_on_toggle(hass):
    entity, device, coordinator = _make_entity(hass)
    await entity.async_added_to_hass()

    assert entity.entity_id.startswith("image.")
    assert entity.content_type == "image/png"
    assert entity.image_last_updated is None
    assert entity.state is None
    assert not entity.available
    assert entity.entity_picture is None
    assert await entity.async_image() is None

    map_data = _sample_map_data()
    device.data["vacuum_map"] = map_data
    coordinator.notify()
    assert entity.available
    assert entity.entity_picture is not None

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

    # Layer custom_config options affect rendering and cache key
    entity.custom_config_bool = lambda key, default=False: False if key == "vacuum_map_show_robot" else default
    png3 = await entity.async_image()
    assert png3 is not None and png3 is not png1

    device.data['vacuum_map'] = {'rooms': []}
    coordinator.notify()
    assert not entity.available
    assert entity.entity_picture is None
    assert entity.image_last_updated is None
    assert await entity.async_image() is None


def test_decode_map_supports_encrypted_v2_envelope(monkeypatch):
    from custom_components.xiaomi_miot.core import vacuum_map

    model = "xiaomi.vacuum.ov42gl"
    did = "1144797208"
    payload = _sample_map_data()
    compressed = zlib.compress(json.dumps(payload).encode("utf-8"))
    encrypted = _aes_cbc_encrypt(compressed, derive_map_key(model, did))
    envelope = json.dumps({"version": 2, "data": base64.b64encode(encrypted).decode("ascii")}).encode("utf-8")

    assert _decode_map(bytearray(envelope), model=model, did=did) == payload

    monkeypatch.setattr(vacuum_map, "_MAX_JSON_BYTES", 16)
    with pytest.raises(vacuum_map.VacuumMapError):
        _decode_map(bytearray(envelope), model=model, did=did)
