"""Unit tests for native HA CLEAN_AREA room cleaning on vacuums."""
import asyncio
from dataclasses import dataclass
import json
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.components.vacuum import VacuumActivity, VacuumEntityFeature
from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot import vacuum
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES
from custom_components.xiaomi_miot.core.miot_spec import MiotResult
from custom_components.xiaomi_miot.vacuum import (
    MiotOv42glVacuumEntity,
    MiotRoborockVacuumEntity,
    MiotVacuumEntity,
)


@dataclass
class _Segment:
    id: str
    name: str
    group: str | None = None


class _FakeProp:
    def __init__(self, name, siid=2, iid=1, srv='vacuum'):
        self.name = name
        self.siid = siid
        self.iid = iid
        self.full_name = f'{srv}.{name}'


class _FakeAction:
    def __init__(self, name, siid=2, iid=1):
        self.name = name
        self.siid = siid
        self.iid = iid


class _FakeService:
    def __init__(self, props=None, actions=None):
        self._props = {p.name: p for p in (props or [])}
        self._actions = {a.name: a for a in (actions or [])}

    def get_property(self, *names):
        for name in names:
            if name in self._props:
                return self._props[name]
        return None

    def get_action(self, *names):
        for name in names:
            if name in self._actions:
                return self._actions[name]
        return None


class _FakeSpec:
    def __init__(self, services):
        self.services = {i: s for i, s in enumerate(services)}


def _make_vacuum(hass, *, props=None, actions=None, extra_services=None, settings=None, device_props=None):
    entity = object.__new__(MiotVacuumEntity)
    entity.hass = hass
    entity._available = True
    entity._state_attrs = {}
    entity._supported_features = VacuumEntityFeature(0)
    srv = _FakeService(props=props, actions=actions)
    srv.spec = _FakeSpec([srv, *(extra_services or [])])
    entity._miot_service = srv
    entity.device = SimpleNamespace(
        did='test-did',
        cloud=SimpleNamespace(user_id='test-uid'),
        local=None,
        props=dict(device_props or {}),
        async_get_properties=AsyncMock(return_value={}),
    )
    cfg = dict(settings or {})
    entity.custom_config = lambda key, default=None: cfg.get(key, default)
    entity.async_call_action = AsyncMock(return_value=SimpleNamespace(is_success=True, error=None, spec_error=None))
    entity._setup_vacuum_rooms()
    return entity


@pytest.fixture(autouse=True)
def _patch_segment_api(monkeypatch):
    monkeypatch.setattr(vacuum, 'Segment', _Segment)
    monkeypatch.setattr(vacuum, '_CLEAN_AREA_FEATURE', VacuumEntityFeature(1 << 20))


async def test_b_class_default_room_information_and_clean(hass):
    raw_rooms = json.dumps({'rooms': [{'id': 1, 'name': '客厅'}, {'id': 2, 'name': ''}, {'id': 1, 'name': '重复'}]})
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
        device_props={'vacuum.room_information': raw_rooms},
    )
    assert entity._room_source == 'property'
    assert entity._room_property == 'room_information'
    assert entity._room_clean_action == 'start_vacuum_room_sweep'
    assert entity._supported_features & vacuum._CLEAN_AREA_FEATURE

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='1', name='客厅'), _Segment(id='2', name='Room 2')]

    await entity.async_clean_segments(['1', '2'])
    entity.async_call_action.assert_awaited_once()
    act, params = entity.async_call_action.call_args.args
    assert act.name == 'start_vacuum_room_sweep'
    assert params == ['1,2']


async def test_b_class_keeps_cached_segments_when_read_fails(hass):
    raw_rooms = json.dumps({'rooms': [{'id': 3, 'name': '卧室'}]})
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
        device_props={'vacuum.room_information': raw_rooms},
    )
    assert await entity.async_get_segments() == [_Segment(id='3', name='卧室')]
    entity.device.props.clear()
    assert await entity.async_get_segments() == [_Segment(id='3', name='卧室')]


async def test_valid_empty_room_list_clears_cached_segments(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_vacuum_room_sweep')],
    )
    key = 'vacuum.room_information'
    entity.device.async_get_properties.side_effect = [
        {key: '{"rooms": [{"id": 3, "name": "Bedroom"}]}'},
        {key: '{"rooms":'},
        {key: '{"rooms": [{"name": "Missing ID"}]}'},
        {key: '{"rooms": []}'},
        {'error': 'offline'},
    ]
    previous = [_Segment(id='3', name='Bedroom')]
    assert await entity.async_get_segments() == previous
    assert await entity.async_get_segments() == previous
    assert await entity.async_get_segments() == previous
    assert await entity.async_get_segments() == []
    assert await entity.async_get_segments() == []


async def test_property_rooms_are_fetched_on_demand_in_cloud_mode(make_device, load_miot_spec):
    spec = load_miot_spec('xiaomi.vacuum.ov42gl.json')
    device = make_device(spec, model='xiaomi.vacuum.ov42gl')
    config = {'username': 'test-user', 'conn_mode': 'cloud'}
    device.entry.get_config = config.get
    service = spec.get_service('vacuum')
    prop = service.get_property('room_information')
    device.cloud = SimpleNamespace(async_get_properties_for_mapping=AsyncMock(return_value=[{
        'siid': prop.siid,
        'piid': prop.iid,
        'code': 0,
        'value': json.dumps({'rooms': [{'id': 7, 'name': 'Kitchen'}]}),
    }]))

    entity = object.__new__(MiotVacuumEntity)
    entity.hass = device.hass
    entity.device = device
    entity._miot_service = service
    entity._supported_features = VacuumEntityFeature(0)
    entity.custom_config = device.custom_config
    entity._setup_vacuum_rooms()

    assert await entity.async_get_segments() == [_Segment(id='7', name='Kitchen')]


async def test_a_class_default_fallback_to_set_room_clean(hass):
    entity = _make_vacuum(
        hass,
        actions=[
            _FakeAction('get_map_room_list', siid=10, iid=13),
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
    )
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': [json.dumps({'room_list': [{'id': 11, 'name': 'Kitchen'}]})]}),
        SimpleNamespace(is_success=True, error=None, spec_error=None),
    ])
    assert entity._room_source == 'action'
    assert entity._room_action == 'get_map_room_list'
    assert entity._room_clean_action == 'set_room_clean'

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='11', name='Kitchen')]

    await entity.async_clean_segments(['11'])
    _, call_params = entity.async_call_action.call_args.args
    assert call_params == ['11']


async def test_custom_room_action_list_and_clean_params_template(hass):
    entity = _make_vacuum(
        hass,
        actions=[
            _FakeAction('get_map_room_list', siid=10, iid=13),
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
        device_props={'map.cur_map_id': 7},
        settings={
            'vacuum_room_action': ['get-map-room-list', '{{ attrs.get("map.cur_map_id", 0) }}', 'extra'],
            'vacuum_rooms_template': '{{ room_data.room_list | default([]) }}',
            'vacuum_room_clean_action': ['set-room-clean', '{{ area_ids | join(",") }}', 0, 1],
        },
    )
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': [json.dumps({'room_list': [{'id': 4, 'name': 'Study'}]})]}),
        SimpleNamespace(is_success=True, error=None, spec_error=None),
    ])
    assert await entity.async_get_segments() == [_Segment(id='4', name='Study')]
    first_act, first_params = entity.async_call_action.call_args_list[0].args
    assert first_act.name == 'get_map_room_list'
    assert first_params == [7, 'extra']

    await entity.async_clean_segments(['4', '5'])
    second_act, second_params = entity.async_call_action.call_args_list[1].args
    assert second_act.name == 'set_room_clean'
    assert second_params == ['4,5', 0, 1]

    # Single selected room must stay a string '4', not int 4.
    entity.async_call_action = AsyncMock(return_value=SimpleNamespace(is_success=True, error=None, spec_error=None))
    await entity.async_clean_segments(['4'])
    _, single_params = entity.async_call_action.call_args.args
    assert single_params == ['4', 0, 1]
    assert isinstance(single_params[0], str)


async def test_param_rendering_follows_spec_format_over_template_keywords(hass):
    spec_srv = SimpleNamespace(properties={
        15: SimpleNamespace(format='string'),
        16: SimpleNamespace(format='uint32'),
        17: SimpleNamespace(format=''),
    })
    spec_act = _FakeAction('set_room_clean', siid=2, iid=3)
    spec_act.ins = [15, 16, 17]
    spec_act.service = spec_srv

    entity = _make_vacuum(
        hass,
        actions=[spec_act],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': [
                'set_room_clean',
                '{{ area_ids[0] }}',
                '{{ area_ids | join("") | int }}',
                '{{ area_ids | join(",") }}',
            ],
        },
    )
    await entity.async_clean_segments(['4'])
    _, params = entity.async_call_action.call_args.args
    assert params == ['4', 4, '4']


async def test_map_data_source_reuses_3101_payload(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean', siid=2, iid=5)],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name': '{{ uid ~ "/" ~ did ~ "/0" }}',
            'vacuum_rooms_template': '{{ room_data.rooms | default([]) }}',
            'vacuum_room_clean_action': ['start_clean', '{{ {"rooms": area_ids | map("int") | list} | tojson }}'],
        },
    )
    assert entity._room_source == 'vacuum_map'
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True
    assert entity._map_output is None
    assert entity._map_interval.total_seconds() == 0

    entity._map_data = {'rooms': [{'id': 1, 'name': 'Hall'}, {'id': True, 'name': 'Bad'}]}
    entity._map_data_key = entity._vacuum_map_request()
    assert await entity.async_get_segments() == [_Segment(id='1', name='Hall')]

    await entity.async_clean_segments(['1', '2'])
    _, params = entity.async_call_action.call_args.args
    assert params == ['{"rooms": [1, 2]}']


async def test_map_data_source_fetches_raw_map_when_map_data_missing_rooms(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
        device_props={'vacuum_map.map_obj_name': '{"obj_name":"80002256/1144797208/0"}'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True
    # Simulate user's custom vacuum_map_template that omits room_attrs/rooms.
    entity._map_data = {'x_to_dock': 10, 'y_to_dock': 20, 'map_id': 1}
    entity._map_data_key = entity._vacuum_map_request()
    entity._map_source.fetch = AsyncMock(return_value={
        'room_attrs': [{'id': 3, 'room_name': '客厅'}, {'id': 9, 'room_name': '主卧'}],
    })

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]
    entity._map_source.fetch.assert_awaited_once()


async def test_c107_device_customize_templates_end_to_end(hass):
    cfg = DEVICE_CUSTOMIZES['xiaomi.vacuum.c107']
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=cfg,
        device_props={'vacuum_map.map_obj_name': '{"index":1,"obj_name":"80002256/1144797208/0"}'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True
    key = entity._vacuum_map_request()
    assert key is not None and key[1] == '80002256/1144797208/0'

    map_obj = {
        'map_id': 1786869614,
        'pile_x': 100,
        'pile_y': 200,
        'position': {'x': 150, 'y': 260},
        'room_attrs': [
            {'id': 3, 'room_name': '客厅'},
            {'id': 9, 'room_name': '主卧'},
            {'id': None, 'room_name': 'NullId'},
            {'id': True, 'room_name': 'BoolId'},
        ],
    }
    entity._map_data = entity._map_output.async_render({'map_obj': map_obj})
    entity._map_data_key = key
    assert entity._map_data == {
        'map_id': 1786869614,
        'rooms': [
            {'id': 3, 'name': '客厅'},
            {'id': 9, 'name': '主卧'},
            {'id': None, 'name': 'NullId'},
            {'id': True, 'name': 'BoolId'},
        ],
        'x_to_dock': 50,
        'y_to_dock': 60,
    }
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]

    entity._map_data = None
    entity._map_data_key = None
    entity._map_source.fetch = AsyncMock(return_value=map_obj)
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]

    # Missing, dict-typed, or all-invalid list room_attrs must preserve cache; explicit empty list clears cache.
    entity._map_source.fetch = AsyncMock(return_value={'map_id': 1786869614})
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]
    entity._map_source.fetch = AsyncMock(return_value={'map_id': 1786869614, 'room_attrs': {}})
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]
    entity._map_source.fetch = AsyncMock(return_value={'map_id': 1786869614, 'room_attrs': [None, 123]})
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]
    entity._map_source.fetch = AsyncMock(return_value={'map_id': 1786869614, 'room_attrs': []})
    assert await entity.async_get_segments() == []

    await entity.async_clean_segments(['3', '9'])
    _, params = entity.async_call_action.call_args.args
    assert params == ['[3, 9]']


async def test_map_room_switch_ignores_stale_map_data_and_in_flight_result(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
        device_props={'vacuum_map.map_obj_name': '{"obj_name":"map-floor-1"}'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True
    floor1_key = entity._vacuum_map_request()
    entity._map_data = {'rooms': [{'id': '1', 'name': 'Floor1'}]}
    entity._map_data_key = floor1_key
    assert await entity.async_get_segments() == [_Segment(id='1', name='Floor1')]

    # Switch to floor 2 while _map_data still holds floor 1 and download is in flight.
    entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-floor-2"}'
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_fetch(*_):
        entered.set()
        await release.wait()
        return {'room_attrs': [{'id': 2, 'room_name': 'Floor2'}]}

    entity._map_source.fetch = AsyncMock(side_effect=slow_fetch)
    task = asyncio.create_task(entity.async_get_segments())
    await entered.wait()
    # Map switches again mid-flight -> stale floor 2 result must be discarded.
    entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-floor-3"}'
    release.set()
    assert await task == []

    # Cached floor 3 + switch to floor 4 while download FAILS must not return floor 3 cache.
    entity._map_data = None
    entity._map_data_key = None
    entity._map_source.fetch = AsyncMock(return_value={'room_attrs': [{'id': 3, 'room_name': 'Floor3'}]})
    assert await entity.async_get_segments() == [_Segment(id='3', name='Floor3')]

    entered2, release2 = asyncio.Event(), asyncio.Event()

    async def failing_fetch(*_):
        entered2.set()
        await release2.wait()
        return None

    entity._map_source.fetch = AsyncMock(side_effect=failing_fetch)
    task2 = asyncio.create_task(entity.async_get_segments())
    await entered2.wait()
    entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-floor-4"}'
    # Floor 4 already populates cache while floor 3's request is still in flight.
    floor4_key = entity._vacuum_map_request()
    entity._map_data = {'rooms': [{'id': 4, 'name': 'Floor4'}]}
    entity._map_data_key = floor4_key
    assert await entity.async_get_segments() == [_Segment(id='4', name='Floor4')]
    release2.set()
    assert await task2 == []
    # Stale floor 3 request finishing must NOT wipe floor 4's cache.
    assert entity._room_segments_key == floor4_key
    assert entity._room_segments_cache == [_Segment(id='4', name='Floor4')]

    # When falling back to raw map for floor 4, stale floor 1 _map_data must be passed as None.
    seen_map_data = []
    orig_render = entity._render_room_template

    def capture_render(tpl, ctx, **kw):
        seen_map_data.append(ctx.get('map_data'))
        return orig_render(tpl, ctx, **kw)

    entity._render_room_template = capture_render
    entity._map_data = {'rooms': [{'id': '1', 'name': 'Floor1'}]}
    entity._map_data_key = floor1_key
    entity._map_source.fetch = AsyncMock(return_value={'room_attrs': [{'id': 4, 'room_name': 'Floor4'}]})
    assert await entity.async_get_segments() == [_Segment(id='4', name='Floor4')]
    assert seen_map_data == [None]


async def test_invalid_map_interval_keeps_on_demand_room_fetch(hass):
    cfg = dict(DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'])
    cfg['vacuum_map_interval'] = 'bad'
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=cfg,
        device_props={'vacuum_map.map_obj_name': '{"obj_name":"map-a"}'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True
    assert entity._map_interval.total_seconds() == 0
    entity._map_source.fetch = AsyncMock(return_value={'room_attrs': [{'id': 3, 'room_name': '客厅'}]})
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅')]


async def test_map_room_shares_in_flight_task_and_respects_backoff(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
        device_props={'vacuum_map.map_obj_name': '{"obj_name":"map-a"}'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True

    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_fetch(*_):
        entered.set()
        await release.wait()
        return {'room_attrs': [{'id': 3, 'room_name': '客厅'}]}

    entity._map_source.fetch = AsyncMock(side_effect=slow_fetch)
    t1 = asyncio.create_task(entity.async_get_segments())
    await entered.wait()
    t2 = asyncio.create_task(entity.async_get_segments())
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == [_Segment(id='3', name='客厅')]
    assert r2 == [_Segment(id='3', name='客厅')]
    entity._map_source.fetch.assert_awaited_once()

    # Rate limit backoff must skip immediate re-fetch and keep cached segments.
    entity._map_source.fetch.reset_mock()
    entity._map_source.rate_limit_until = monotonic() + 60
    assert await entity.async_get_segments() == [_Segment(id='3', name='客厅')]
    entity._map_source.fetch.assert_not_awaited()


async def test_xtl_missing_fields_preserves_cache_and_empty_clears(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean', siid=2, iid=5)],
        settings=DEVICE_CUSTOMIZES['xtl.vacuum.xm2216'],
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map() is True

    entity._map_source.fetch = AsyncMock(return_value={
        'fields': [0, 0, 0, '[{"room_id": 5, "room_name": "Kitchen"}, {"room_id": null, "room_name": "Null"}, {"room_id": true, "room_name": "Bool"}]'],
    })
    assert await entity.async_get_segments() == [_Segment(id='5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'fields': [0, 0]})
    assert await entity.async_get_segments() == [_Segment(id='5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'fields': [0, 0, 0, '{}']})
    assert await entity.async_get_segments() == [_Segment(id='5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'fields': [0, 0, 0, '[null, 123]']})
    assert await entity.async_get_segments() == [_Segment(id='5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'fields': [0, 0, 0, '[]']})
    assert await entity.async_get_segments() == []


async def test_local_only_does_not_advertise_clean_area_for_vacuum_map_source(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
    )
    entity._supported_features = VacuumEntityFeature(0)
    entity.device.local_only = True
    entity._setup_vacuum_rooms()
    assert not (entity._supported_features & vacuum._CLEAN_AREA_FEATURE)

    # Property-based source still advertises CLEAN_AREA in local_only mode.
    local_entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
    )
    local_entity._supported_features = VacuumEntityFeature(0)
    local_entity.device.local_only = True
    local_entity._setup_vacuum_rooms()
    assert local_entity._supported_features & vacuum._CLEAN_AREA_FEATURE


async def test_clean_segments_errors(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean')],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': ['start_clean', '{{ 1 / 0 }}'],
        },
    )
    with pytest.raises(HomeAssistantError):
        await entity.async_clean_segments(['1'])

    entity._room_clean_param_items = None
    entity.async_call_action = AsyncMock(return_value=SimpleNamespace(is_success=False, error='offline', spec_error=None))
    with pytest.raises(HomeAssistantError, match='offline'):
        await entity.async_clean_segments(['1'])


async def test_roborock_segments_and_clean(hass):
    entity = object.__new__(MiotRoborockVacuumEntity)
    entity._state_attrs = {'room_mapping': [[16, '100', '客厅'], [17, '101', '卧室']]}
    entity.device = SimpleNamespace(info=SimpleNamespace(model='roborock.vacuum.a15'))
    entity._attr_activity = VacuumActivity.CLEANING
    entity.async_pause = AsyncMock()
    entity.async_miio_command = AsyncMock(return_value=['ok'])
    entity.get_room_mapping = AsyncMock()

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='16', name='客厅'), _Segment(id='17', name='卧室')]

    await entity.async_clean_segments(['16', '17'])
    entity.async_pause.assert_awaited_once()
    entity.async_miio_command.assert_awaited_once_with('app_segment_clean', [{'segments': [16, 17], 'repeat': 1}])

    entity.device.info.model = 'roborock.vacuum.m1s'
    entity._attr_activity = VacuumActivity.DOCKED
    entity.async_pause.reset_mock()
    entity.async_miio_command.reset_mock()
    await entity.async_clean_segments(['16', 'bad', '16'])
    entity.async_pause.assert_not_awaited()
    entity.async_miio_command.assert_awaited_once_with('app_segment_clean', [16])

    entity.async_miio_command = AsyncMock(return_value={'error': 'Unsupported'})
    with pytest.raises(HomeAssistantError, match='Unsupported'):
        await entity.async_clean_segments(['16'])


async def test_action_empty_out_preserves_cache_and_explicit_empty_list_clears(hass):
    entity = _make_vacuum(
        hass,
        actions=[
            _FakeAction('get_map_room_list', siid=10, iid=13),
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
    )
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': [json.dumps({'room_list': [{'id': 11, 'name': 'Kitchen'}]})]}),
        MiotResult({'code': 0, 'out': []}),
        MiotResult({'code': 0, 'out': ['[]']}),
    ])
    assert await entity.async_get_segments() == [_Segment(id='11', name='Kitchen')]
    # No output parameters (out: []) preserves cached segments.
    assert await entity.async_get_segments() == [_Segment(id='11', name='Kitchen')]
    # Explicit empty room list (out: ['[]']) clears cached segments.
    assert await entity.async_get_segments() == []


async def test_ov42gl_setup_room_entities_only_adds_rename_texts(hass):
    entity = object.__new__(MiotOv42glVacuumEntity)
    entity.hass = hass
    entity._subs = {}
    entity._unique_id = 'test-did'
    entity._name = 'H50 Pro'
    entity._attr_device_info = {'model': 'xiaomi.vacuum.ov42gl'}
    srv = _FakeService(actions=[_FakeAction('set_room_clean_configs')])
    srv.spec = SimpleNamespace(generate_entity_id=lambda _: 'ov42gl_ab12')
    entity._miot_service = srv
    entity._async_fetch_rooms = AsyncMock(return_value=[(1, 'Living')])
    add_buttons = Mock()
    add_switches = Mock()
    add_texts = Mock()
    entity.device = SimpleNamespace(
        name='H50 Pro',
        did='test-did',
        entry=SimpleNamespace(adders={'button': add_buttons, 'switch': add_switches, 'text': add_texts}),
    )
    entity._make_rename_room_action = lambda rid, act: AsyncMock()

    await entity._async_setup_room_entities()
    assert list(entity._subs.keys()) == ['rename_room_1']
    add_buttons.assert_not_called()
    add_switches.assert_not_called()
    add_texts.assert_called_once()
