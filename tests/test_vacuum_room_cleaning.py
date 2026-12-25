"""Unit tests for native HA CLEAN_AREA room cleaning on vacuums."""
from dataclasses import dataclass
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.components.vacuum import VacuumActivity, VacuumEntityFeature
from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot import vacuum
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
    assert entity._room_source == 'property:room_information'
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
        SimpleNamespace(is_success=True, out=[json.dumps({'room_list': [{'id': 11, 'name': 'Kitchen'}]})]),
        SimpleNamespace(is_success=True, error=None, spec_error=None),
    ])
    assert entity._room_source == 'action:get_map_room_list'
    assert entity._room_clean_action == 'set_room_clean'

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='11', name='Kitchen')]

    await entity.async_clean_segments(['11'])
    _, call_params = entity.async_call_action.call_args.args
    assert call_params == ['11']


async def test_custom_source_params_and_clean_params_template(hass):
    entity = _make_vacuum(
        hass,
        actions=[
            _FakeAction('get_map_room_list', siid=10, iid=13),
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
        device_props={'map.cur_map_id': 7},
        settings={
            'vacuum_room_source': 'action:get-map-room-list',
            'vacuum_room_source_params': '{{ [attrs.get("map.cur_map_id", 0)] }}',
            'vacuum_room_template': '{{ room_data.room_list | default([]) }}',
            'vacuum_room_clean_action': 'set-room-clean',
            'vacuum_room_clean_params': '{{ [area_ids | join(","), 0, 1] }}',
        },
    )
    entity.async_call_action = AsyncMock(side_effect=[
        SimpleNamespace(is_success=True, out=[json.dumps({'room_list': [{'id': 4, 'name': 'Study'}]})]),
        SimpleNamespace(is_success=True, error=None, spec_error=None),
    ])
    assert await entity.async_get_segments() == [_Segment(id='4', name='Study')]
    first_act, first_params = entity.async_call_action.call_args_list[0].args
    assert first_act.name == 'get_map_room_list'
    assert first_params == [7]

    await entity.async_clean_segments(['4', '5'])
    second_act, second_params = entity.async_call_action.call_args_list[1].args
    assert second_act.name == 'set_room_clean'
    assert second_params == ['4,5', 0, 1]


async def test_map_data_source_reuses_3101_payload(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean', siid=2, iid=5)],
        settings={
            'vacuum_room_source': 'map_data',
            'vacuum_room_template': '{{ room_data.rooms | default([]) }}',
            'vacuum_room_clean_action': 'start_clean',
            'vacuum_room_clean_params': '{{ [({"rooms": area_ids | map("int") | list} | tojson) ~ ""] }}',
        },
    )
    entity._map_data = {'rooms': [{'id': 1, 'name': 'Hall'}, {'id': True, 'name': 'Bad'}]}
    assert await entity.async_get_segments() == [_Segment(id='1', name='Hall')]

    await entity.async_clean_segments(['1', '2'])
    _, params = entity.async_call_action.call_args.args
    assert params == ['{"rooms": [1, 2]}']


async def test_map_data_source_fetches_raw_map_when_map_data_missing_rooms(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings={
            'vacuum_room_source': 'map_data',
            'vacuum_room_template': (
                '{% set ns = namespace(items=[]) %}'
                '{% for r in (room_data.room_attrs if room_data is mapping and room_data.get("room_attrs") is iterable and room_data.get("room_attrs") is not string else []) %}'
                '{% set ns.items = ns.items + [{"id": r.id | string, "name": r.room_name}] %}'
                '{% endfor %}'
                '{{ ns.items }}'
            ),
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
            'vacuum_room_clean_params': '{{ [area_ids | join(",")] }}',
        },
    )
    # Simulate user's custom vacuum_map_template that omits room_attrs.
    entity._map_data = {'x_to_dock': 10, 'y_to_dock': 20, 'map_id': 1}
    entity._vacuum_map_request = lambda: (SimpleNamespace(), '80002256/1144797208/0', 'cn', 'uid')
    entity._map_source = SimpleNamespace(fetch=AsyncMock(return_value={
        'room_attrs': [{'id': 3, 'room_name': '客厅'}, {'id': 9, 'room_name': '主卧'}],
    }))

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='3', name='客厅'), _Segment(id='9', name='主卧')]
    entity._map_source.fetch.assert_awaited_once()


async def test_clean_segments_errors(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean')],
        settings={
            'vacuum_room_source': 'map_data',
            'vacuum_room_clean_action': 'start_clean',
            'vacuum_room_clean_params': '{{ "not-a-list" }}',
        },
    )
    with pytest.raises(HomeAssistantError):
        await entity.async_clean_segments(['1'])

    entity._room_clean_params = '{{ [area_ids | join(",")] }}'
    entity.async_call_action = AsyncMock(return_value=SimpleNamespace(is_success=False, error='offline', spec_error=None))
    with pytest.raises(HomeAssistantError, match='offline'):
        await entity.async_clean_segments(['1'])


async def test_roborock_segments_and_clean(hass):
    entity = object.__new__(MiotRoborockVacuumEntity)
    entity._state_attrs = {'room_mapping': [[16, '100', '客厅'], [17, '101', '卧室']]}
    entity.device = SimpleNamespace(info=SimpleNamespace(model='roborock.vacuum.a15'))
    entity._attr_activity = VacuumActivity.CLEANING
    entity.async_pause = AsyncMock()
    entity.async_miio_command = AsyncMock()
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
