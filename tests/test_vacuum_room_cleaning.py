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


@pytest.mark.parametrize('room_property', [False, True])
async def test_miot_room_cleaning_requires_explicit_configuration(hass, room_property):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')] if room_property else [],
        actions=[_FakeAction('get_map_room_list'), _FakeAction('start_room_sweep')],
    )
    assert not (entity.supported_features & vacuum._CLEAN_AREA_FEATURE)
    assert await entity.async_get_segments() == []
    with pytest.raises(HomeAssistantError, match='not configured'):
        await entity.async_clean_segments(['3'])
    entity.async_call_action.assert_not_awaited()


@pytest.mark.parametrize(('key', 'config'), [
    ('vacuum_room_property', {'vacuum_room_property': 'missing_rooms',
                             'vacuum_room_clean_action': 'start_room_sweep'}),
    ('vacuum_room_action', {'vacuum_room_action': 'missing_room_list',
                           'vacuum_room_clean_action': 'start_room_sweep'}),
    ('vacuum_room_clean_action', {'vacuum_room_property': 'room_information',
                                 'vacuum_room_clean_action': 'missing_room_sweep'}),
])
def test_invalid_miot_room_configuration_does_not_advertise_clean_area(hass, caplog, key, config):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_room_sweep')],
        settings=config,
    )
    assert not (entity.supported_features & vacuum._CLEAN_AREA_FEATURE)
    assert key in caplog.text
    assert config[key] in caplog.text


async def test_configured_room_information_and_clean(hass):
    raw_rooms = json.dumps({'rooms': [{'id': 1, 'name': '客厅'}, {'id': 2, 'name': ''}, {'id': 1, 'name': '重复'}]})
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_vacuum_room_sweep'},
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


async def test_room_action_refreshes_property_before_read_and_template_receives_fresh_attrs(hass):
    rooms = json.dumps({'rooms': [{'id': 8, 'name': 'Fresh'}]})
    refresh = _FakeAction('get_room_configs')
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[refresh, _FakeAction('start_vacuum_room_sweep')],
        settings={
            'vacuum_room_action': ['get_room_configs', ''],
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
            'vacuum_rooms_template': '{{ room_data.rooms if attrs["vacuum.room_information"] == room_data and attrs["vacuum.status"] == 1 else none }}',
        },
        device_props={'vacuum.room_information': '{"rooms":[]}', 'vacuum.status': 1},
    )
    calls = []

    async def refresh_rooms(action, params):
        calls.append(('action', action, params))
        return MiotResult({'code': 0, 'out': []})

    async def read_rooms(mapping, update_entity):
        calls.append(('property', mapping))
        return {'vacuum.room_information': rooms}

    entity.async_call_action.side_effect = refresh_rooms
    entity.async_get_properties = AsyncMock(side_effect=read_rooms)
    assert await entity.async_get_segments() == [_Segment(id='8', name='Fresh')]
    assert calls[0] == ('action', refresh, [''])
    assert calls[1][0] == 'property'


async def test_d102gl_config_lists_rooms_then_starts_with_plugin_payload(hass):
    settings = DEVICE_CUSTOMIZES['xiaomi.vacuum.d102gl']
    refresh = _FakeAction('get_room_configs')
    start = _FakeAction('start_vacuum_room_sweep')
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[refresh, start],
        extra_services=[_FakeService(props=[_FakeProp('current_map_id', srv='vacuum_map')])],
        settings=settings,
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":3,"name":"Kitchen"}]}',
        'vacuum_map.current_map_id': 1,
    })
    entity.async_call_action = AsyncMock(return_value=MiotResult({'code': 0, 'out': []}))

    rooms = await entity.async_get_segments()
    assert rooms == [_Segment(id='map:1:3', name='Kitchen')]
    entity.async_call_action.assert_awaited_once_with(refresh, [''])
    await entity.async_clean_segments([rooms[0].id])
    assert entity.async_call_action.await_args.args == (start, ['[3]'])


async def test_room_refresh_failure_preserves_cache_without_reading_stale_property(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('get_room_configs'), _FakeAction('start_vacuum_room_sweep')],
        settings={
            'vacuum_room_action': 'get_room_configs',
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
        },
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":8,"name":"Fresh"}]}'
    })
    entity.async_call_action.return_value = MiotResult({'code': 0, 'out': []})
    previous = await entity.async_get_segments()
    entity.async_call_action.return_value = MiotResult({'code': -1})
    entity.async_get_properties.reset_mock()
    assert await entity.async_get_segments() == previous
    entity.async_get_properties.assert_not_awaited()


async def test_explicit_map_id_keeps_same_map_cache_after_refresh_failure(hass):
    map_prop = _FakeProp('current_map_id', siid=10, iid=6, srv='vacuum_map')
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('get_room_configs'), _FakeAction('start_room_sweep')],
        extra_services=[_FakeService(props=[map_prop])],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_action': 'get_room_configs',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': '{{ attrs["vacuum_map.current_map_id"] }}'},
    )
    current = 1

    async def read(mapping, update_entity):
        values = {'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}',
                  'vacuum_map.current_map_id': current}
        return {name: values[name] for name in mapping}

    entity.async_get_properties = AsyncMock(side_effect=read)
    entity.async_call_action.return_value = MiotResult({'code': 0})
    previous = await entity.async_get_segments()
    entity.async_call_action.return_value = MiotResult({'code': 1})
    entity.async_get_properties.reset_mock()
    assert await entity.async_get_segments() == previous
    assert set(entity.async_get_properties.await_args.args[0]) == {'vacuum_map.current_map_id'}
    current = 2
    assert await entity.async_get_segments() == []


async def test_room_refresh_incomplete_does_not_read_stale_property(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('get_room_configs'), _FakeAction('start_room_sweep')],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_action': 'get_room_configs',
                  'vacuum_room_clean_action': 'start_room_sweep'},
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}'
    })
    entity.async_call_action.return_value = MiotResult({'code': 0})
    previous = await entity.async_get_segments()
    entity.async_get_properties.reset_mock()
    entity.async_call_action.return_value = MiotResult({'code': 1})
    assert await entity.async_get_segments() == previous
    entity.async_get_properties.assert_not_awaited()


async def test_room_refresh_failure_respects_cur_map_id_cache(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=1), _FakeProp('cur_map_id', iid=2)],
        actions=[_FakeAction('get_room_configs'), _FakeAction('start_vacuum_room_sweep')],
        settings={
            'vacuum_room_action': 'get_room_configs',
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
        },
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":8,"name":"Fresh"}]}',
        'vacuum.cur_map_id': 1,
    })
    entity.async_call_action.return_value = MiotResult({'code': 0, 'out': []})
    previous = await entity.async_get_segments()
    assert previous == [_Segment(id='map:1:8', name='Fresh')]

    entity.async_call_action.return_value = MiotResult({'code': -1})
    entity.async_get_properties = AsyncMock(return_value={'vacuum.cur_map_id': 1})
    assert await entity.async_get_segments() == previous
    assert set(entity.async_get_properties.await_args.args[0]) == {'vacuum.cur_map_id'}

    entity.async_get_properties = AsyncMock(return_value={'vacuum.cur_map_id': 2})
    assert await entity.async_get_segments() == []


def test_missing_property_refresh_action_does_not_advertise_clean_area(hass, caplog):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_vacuum_room_sweep')],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_action': 'missing_refresh',
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
        },
    )
    assert not (entity.supported_features & vacuum._CLEAN_AREA_FEATURE)
    assert 'vacuum_room_action' in caplog.text
    assert 'missing_refresh' in caplog.text


async def test_b_class_keeps_cached_segments_when_read_fails(hass):
    raw_rooms = json.dumps({'rooms': [{'id': 3, 'name': '卧室'}]})
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
        settings={'vacuum_room_property': 'room_information'},
        device_props={'vacuum.room_information': raw_rooms},
    )
    assert await entity.async_get_segments() == [_Segment(id='3', name='卧室')]
    entity.device.props.clear()
    assert await entity.async_get_segments() == [_Segment(id='3', name='卧室')]


@pytest.mark.parametrize('source', ['property', 'action'])
async def test_miot_room_cache_does_not_follow_map_switch(hass, source):
    map_id = _FakeProp('cur_map_id', siid=10, iid=2, srv='map')
    map_service = _FakeService(props=[map_id])
    get_rooms = _FakeAction('get_map_room_list', siid=10, iid=13)
    get_rooms.ins = [map_id.iid]
    get_rooms.service = map_service
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')] if source == 'property' else [],
        actions=[get_rooms, _FakeAction('start_room_sweep')],
        extra_services=[map_service],
        settings={
            'vacuum_room_property' if source == 'property' else 'vacuum_room_action':
                'room_information' if source == 'property' else 'get_map_room_list',
            'vacuum_room_clean_action': 'start_room_sweep',
        },
    )
    current_map = 1
    rooms = '[{"id": 3, "name": "First floor"}]'

    async def read_properties(mapping, update_entity):
        values = {'map.cur_map_id': current_map, 'vacuum.room_information': rooms}
        return {name: values[name] for name in mapping}

    async def list_rooms(action, params):
        assert params == [current_map]
        return MiotResult({'code': 0, 'out': [rooms] if rooms is not None else []})

    clean = AsyncMock(return_value=MiotResult({'code': 0}))

    async def call_action(action, params):
        if action is get_rooms:
            return await list_rooms(action, params)
        return await clean(action, params)

    entity.device.async_get_properties = AsyncMock(side_effect=read_properties)
    entity.async_call_action = AsyncMock(side_effect=call_action)
    first = (await entity.async_get_segments())[0]
    assert first.name == 'First floor'
    await entity.async_clean_segments([first.id])
    assert clean.await_args.args[1] == ['3']
    clean.reset_mock()
    rooms = None
    assert await entity.async_get_segments() == [first]
    current_map = None
    assert await entity.async_get_segments() == []
    current_map = 2
    assert await entity.async_get_segments() == []
    rooms = '[{"id": 3, "name": "Second floor"}]'
    second = (await entity.async_get_segments())[0]
    assert second.name == 'Second floor'
    assert second.id != first.id
    for stale in (first.id, '3'):
        with pytest.raises(HomeAssistantError, match='current map'):
            await entity.async_clean_segments([stale])
    current_map = None
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments([second.id])
    clean.assert_not_awaited()


async def test_explicit_map_id_template_reads_fresh_property_before_clean(hass):
    map_prop = _FakeProp('current_map_id', siid=10, iid=6, srv='vacuum_map')
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_vacuum_room_sweep')],
        extra_services=[_FakeService(props=[map_prop])],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_vacuum_room_sweep',
            'vacuum_map_id': '{{ attrs["vacuum_map.current_map_id"] }}',
        },
    )
    map_id = 1

    async def read(mapping, update_entity):
        values = {'vacuum.room_information': '{"rooms":[{"id":3,"name":"Kitchen"}]}',
                  'vacuum_map.current_map_id': map_id}
        return {name: values[name] for name in mapping}

    entity.async_get_properties = AsyncMock(side_effect=read)
    first = (await entity.async_get_segments())[0]
    assert first.id == 'map:1:3'
    assert set(entity.async_get_properties.await_args_list[0].args[0]) == {
        'vacuum.room_information', 'vacuum_map.current_map_id'
    }
    assert entity.async_get_properties.await_count == 1
    map_id = 2
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments([first.id])
    entity.async_call_action.assert_not_awaited()
    second = (await entity.async_get_segments())[0]
    assert second.id == 'map:2:3'
    map_id = None
    assert await entity.async_get_segments() == []
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments([second.id])


async def test_action_source_refresh_failure_preserves_only_current_map_cache(hass):
    map_prop = _FakeProp('cur_map_id', siid=10, iid=2, srv='map')
    action = _FakeAction('get_map_room_list', siid=10, iid=13)
    action.ins = [map_prop.iid]
    action.service = _FakeService(props=[map_prop])
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_room_sweep')],
        extra_services=[action.service],
        settings={'vacuum_room_action': 'get_map_room_list',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': '{{ attrs["map.cur_map_id"] }}'},
    )
    current = 1

    async def read(mapping, update_entity):
        return {'map.cur_map_id': current}

    entity.async_get_properties = AsyncMock(side_effect=read)
    entity.async_call_action.return_value = MiotResult({'code': 0, 'out': ['[{"id":3,"name":"Kitchen"}]']})
    previous = await entity.async_get_segments()
    entity.async_call_action.return_value = MiotResult({'code': -1})
    assert await entity.async_get_segments() == previous
    current = 2
    assert await entity.async_get_segments() == []


async def test_action_source_keeps_map_id_input_when_configured(hass):
    map_prop = _FakeProp('cur_map_id', siid=10, iid=2, srv='map')
    action = _FakeAction('get_map_room_list', siid=10, iid=13)
    action.ins = [map_prop.iid]
    action.service = _FakeService(props=[map_prop])
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_room_sweep')],
        extra_services=[action.service],
        settings={'vacuum_room_action': 'get_map_room_list',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': '{{ attrs["map.cur_map_id"] }}'},
    )
    entity.async_get_properties = AsyncMock(return_value={'map.cur_map_id': 2})
    entity.async_call_action.return_value = MiotResult({'code': 0, 'out': ['[{"id":3,"name":"Kitchen"}]']})
    assert await entity.async_get_segments() == [_Segment(id='map:2:3', name='Kitchen')]
    entity.async_call_action.assert_awaited_once_with(action, [2])


async def test_action_source_uses_configured_map_id_and_rejects_stale_binding(hass):
    action = _FakeAction('list_rooms')
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_room_sweep')],
        settings={'vacuum_room_action': 'list_rooms',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': '{{ attrs["map.current_map_id"] }}'},
        extra_services=[_FakeService(props=[_FakeProp('current_map_id', srv='map')])],
    )
    map_id = 1

    async def read(mapping, update_entity):
        return {'map.current_map_id': map_id}

    entity.async_get_properties = AsyncMock(side_effect=read)
    entity.async_call_action.return_value = MiotResult({'code': 0, 'out': ['[{"id":4,"name":"Office"}]']})
    assert await entity.async_get_segments() == [_Segment(id='map:1:4', name='Office')]
    map_id = 2
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['map:1:4'])


@pytest.mark.parametrize('bad_tpl', [
    '{{ attrs[key] }}',
    '{{ attrs.get(key) }}',
    '{{ attrs }}',
    '{% set a = attrs %}{{ a["vacuum.current_map_id"] }}',
    '{{ attrs["vacuum.missing_prop"] }}',
])
async def test_map_id_attrs_template_rejects_dynamic_or_unknown_attrs(hass, bad_tpl):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information'), _FakeProp('current_map_id')],
        actions=[_FakeAction('start_room_sweep')],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': bad_tpl},
        device_props={'vacuum.current_map_id': 1},
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}',
        'vacuum.current_map_id': 1,
    })
    assert entity._room_map_id_mapping() is None
    assert await entity.async_get_segments() == []
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['map:1:4'])
    entity.async_call_action.assert_not_awaited()


async def test_unreadable_configured_map_id_never_uses_cached_attrs(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information'), _FakeProp('current_map_id')],
        actions=[_FakeAction('start_room_sweep')],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_map_id': '{{ attrs["vacuum.current_map_id"] }}'},
        device_props={'vacuum.current_map_id': 1},
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}'
    })
    assert await entity.async_get_segments() == []
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['map:1:4'])
    entity.async_call_action.assert_not_awaited()


async def test_map_id_from_attrs_is_rechecked_after_prepare(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information'), _FakeProp('current_map_id')],
        actions=[_FakeAction('stop_clean'), _FakeAction('start_room_sweep')],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_room_clean_prepare': {'action': 'stop_clean'},
                  'vacuum_map_id': '{{ attrs["vacuum.current_map_id"] }}'},
    )
    entity._find_spec_action('stop_clean').ins = []
    values = [1, 2]

    async def read(mapping, update_entity):
        return {'vacuum.current_map_id': values.pop(0)}

    entity.async_get_properties = AsyncMock(side_effect=read)
    entity.async_call_action.return_value = MiotResult({'code': 0})
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['map:1:3'])
    assert entity.async_call_action.await_count == 1
    assert entity.async_call_action.await_args.args[0].name == 'stop_clean'


async def test_fixed_map_id_is_bound_without_reading_map_property(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_vacuum_room_sweep')],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_vacuum_room_sweep',
                  'vacuum_map_id': 7},
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":3,"name":"Kitchen"}]}'
    })
    assert await entity.async_get_segments() == [_Segment(id='map:7:3', name='Kitchen')]
    await entity.async_clean_segments(['map:7:3'])
    entity.async_call_action.assert_awaited_once()
    assert entity.async_call_action.await_args.args[1] == ['3']


async def test_valid_empty_room_list_clears_cached_segments(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_vacuum_room_sweep')],
        settings={'vacuum_room_property': 'room_information'},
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


async def test_ov42gl_explicit_configuration_reads_and_cleans_rooms_in_cloud_mode(make_device, load_miot_spec):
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
    entity.async_call_action = AsyncMock(return_value=MiotResult({'code': 0}))
    entity._setup_vacuum_rooms()

    assert entity.supported_features & vacuum._CLEAN_AREA_FEATURE
    assert await entity.async_get_segments() == [_Segment(id='7', name='Kitchen')]
    await entity.async_clean_segments(['7'])
    entity.async_call_action.assert_awaited_once_with(service.get_action('start_vacuum_room_sweep'), ['7'])


async def test_a_class_default_fallback_to_set_room_clean(hass):
    map_id = _FakeProp('cur_map_id', siid=10, iid=2, srv='map')
    map_service = _FakeService(props=[map_id])
    get_rooms = _FakeAction('get_map_room_list', siid=10, iid=13)
    get_rooms.ins = [map_id.iid]
    get_rooms.service = map_service
    entity = _make_vacuum(
        hass,
        actions=[
            get_rooms,
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
        extra_services=[map_service],
        settings={'vacuum_room_action': 'get_map_room_list',
                  'vacuum_room_clean_action': 'set_room_clean'},
    )
    entity.device.async_get_properties.return_value = {'map.cur_map_id': 42}
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': [{'piid': 17, 'value': '[{"id":11,"name":"Kitchen"}]'}]}),
        SimpleNamespace(is_success=True, error=None, spec_error=None),
    ])
    assert entity._room_source == 'action'
    assert entity._room_action == 'get_map_room_list'
    assert entity._room_clean_action == 'set_room_clean'

    segments = await entity.async_get_segments()
    assert [segment.name for segment in segments] == ['Kitchen']
    entity.async_call_action.assert_awaited_once_with(get_rooms, [42])

    await entity.async_clean_segments([segments[0].id])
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


@pytest.mark.parametrize(('prepare', 'code', 'error'), [
    ({'property': 'sweep_type', 'value': 7}, 0, None),
    ({'property': 'sweep_type', 'value': 7}, -1, 'Failed to prepare room sweep'),
    ({'property': 'sweep_type'}, 0, 'Invalid vacuum_room_clean_prepare'),
    ({'property': 'unknown', 'value': 7}, 0, 'Room cleaning preparation property not found'),
])
async def test_room_clean_prepares_device_only_with_valid_config(hass, prepare, code, error):
    action = _FakeAction('set_room_clean', siid=7, iid=3)
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('sweep_type', iid=8)],
        actions=[action],
        settings={
            'vacuum_room_clean_prepare': prepare,
            'vacuum_room_clean_action': ['set_room_clean', '{{ area_ids | join(",") }}', 0, 1],
        },
    )
    entity.device.async_set_miot_property = AsyncMock(return_value=MiotResult({'code': code}))

    async def start(act, params):
        entity.device.async_set_miot_property.assert_awaited_once_with(2, 8, 7)
        assert act is action
        assert params == ['10', 0, 1]
        return MiotResult({'code': 0})

    entity.async_call_action = AsyncMock(side_effect=start)
    if error is None:
        await entity.async_clean_segments(['10'])
        entity.async_call_action.assert_awaited_once()
    else:
        with pytest.raises(HomeAssistantError, match=error):
            await entity.async_clean_segments(['10'])
        entity.async_call_action.assert_not_awaited()
        if code == 0:
            entity.device.async_set_miot_property.assert_not_awaited()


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
    entity._map_source.fetch = AsyncMock(return_value=None)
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
    entity._map_source.fetch = AsyncMock(return_value=None)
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


async def test_same_map_name_refreshes_rooms_without_reviving_stale_snapshot(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
        device_props={'vacuum_map.map_obj_name': 'map-a'},
    )
    entity.device.local_only = False
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    entity._map_data = {'rooms': [{'id': 3, 'name': 'Old name'}]}
    entity._map_data_key = entity._vacuum_map_request()
    entity._map_source.fetch = AsyncMock(side_effect=[
        {'room_attrs': [{'id': 3, 'room_name': 'New name'}]},
        None,
        {'room_attrs': []},
        None,
    ])

    assert await entity.async_get_segments() == [_Segment(id='3', name='New name')]
    assert await entity.async_get_segments() == [_Segment(id='3', name='New name')]
    assert await entity.async_get_segments() == []
    assert await entity.async_get_segments() == []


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
    entity._map_source.fetch = AsyncMock(return_value=None)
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


async def test_cloud_map_id_change_does_not_fall_back_to_previous_snapshot(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name': '{{ uid ~ "/" ~ did ~ "/0" }}',
            'vacuum_map_id': '{{ map_data.mapId }}',
            'vacuum_rooms_template': '{{ room_data.rooms if room_data.rooms is defined else none }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    old = {'mapId': 1, 'rooms': [{'id': 3, 'name': 'Old'}]}
    entity._map_data = old
    entity._map_data_key = entity._vacuum_map_request()
    entity._map_source.fetch = AsyncMock(return_value={'mapId': 2})
    assert await entity.async_get_segments() == []


async def test_configured_map_id_ignores_stale_error_and_matches_full_name_across_services(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=1), _FakeProp('current_map_id', siid=2, iid=2, srv='vacuum')],
        extra_services=[_FakeService(props=[_FakeProp('current_map_id', siid=6, iid=3, srv='vacuum_map')])],
        actions=[_FakeAction('start_room_sweep')],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_room_sweep',
            'vacuum_map_id': '{{ attrs["vacuum_map.current_map_id"] }}',
        },
        device_props={'vacuum_map.current_map_id.error': -4004},
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}',
        'vacuum_map.current_map_id': 9,
    })
    assert await entity.async_get_segments() == [_Segment(id='map:9:4', name='Office')]
    assert entity.async_get_properties.await_args.args[0]['vacuum_map.current_map_id'] == {'siid': 6, 'piid': 3}


async def test_configured_map_id_extracts_attrs_get_and_multiple_properties(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=1)],
        extra_services=[_FakeService(props=[
            _FakeProp('floor_id', siid=6, iid=2, srv='vacuum_map'),
            _FakeProp('map_ver', siid=6, iid=3, srv='vacuum_map'),
        ])],
        actions=[_FakeAction('start_room_sweep')],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_room_sweep',
            'vacuum_map_id': '{{ attrs.get("vacuum_map.floor_id") ~ "-" ~ attrs["vacuum_map.map_ver"] }}',
        },
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":4,"name":"Office"}]}',
        'vacuum_map.floor_id': 2,
        'vacuum_map.map_ver': 5,
    })
    assert await entity.async_get_segments() == [_Segment(id='map:"2-5":4', name='Office')]
    assert set(entity.async_get_properties.await_args.args[0]) == {
        'vacuum.room_information', 'vacuum_map.floor_id', 'vacuum_map.map_ver',
    }


async def test_action_source_exception_preserves_same_map_cache_with_vacuum_map_id(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('current_map_id', siid=6, iid=3, srv='vacuum_map')],
        actions=[_FakeAction('get_rooms'), _FakeAction('start_room_sweep')],
        settings={
            'vacuum_room_action': 'get_rooms',
            'vacuum_room_clean_action': 'start_room_sweep',
            'vacuum_map_id': '{{ attrs["vacuum_map.current_map_id"] }}',
        },
    )
    entity.async_get_properties = AsyncMock(return_value={'vacuum_map.current_map_id': 1})
    entity.async_call_action = AsyncMock(return_value=MiotResult({
        'code': 0, 'out': ['{"rooms":[{"id":5,"name":"Hall"}]}'],
    }))
    previous = await entity.async_get_segments()
    assert previous == [_Segment(id='map:1:5', name='Hall')]

    entity.async_call_action = AsyncMock(side_effect=TimeoutError('timeout'))
    assert await entity.async_get_segments() == previous

    entity.async_get_properties = AsyncMock(return_value={'vacuum_map.current_map_id': 2})
    assert await entity.async_get_segments() == []


async def test_xtl_missing_fields_preserves_cache_and_empty_clears(xtl_vacuum):
    device, service = xtl_vacuum
    device.cloud = SimpleNamespace(user_id='test-uid', default_server='cn')
    device.async_call_action = AsyncMock(return_value=MiotResult({'code': 0, 'out': ['test-uid/test-device/0']}))
    entity = MiotVacuumEntity({'device': device}, service)
    assert entity._setup_vacuum_map() is True

    entity._map_source.fetch = AsyncMock(return_value={
        'mapId': 1,
        'fields': [0, 0, 0, '[{"room_id": 5, "room_name": "Kitchen"}, {"room_id": null, "room_name": "Null"}, {"room_id": true, "room_name": "Bool"}]'],
    })
    assert await entity.async_get_segments() == [_Segment(id='map:1:5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'fields': [0, 0]})
    assert await entity.async_get_segments() == []

    entity._map_source.fetch = AsyncMock(return_value={'mapId': 1, 'fields': [0, 0, 0, '{}']})
    assert await entity.async_get_segments() == [_Segment(id='map:1:5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'mapId': 1, 'fields': [0, 0, 0, '[null, 123]']})
    assert await entity.async_get_segments() == [_Segment(id='map:1:5', name='Kitchen')]

    entity._map_source.fetch = AsyncMock(return_value={'mapId': 1, 'fields': [0, 0, 0, '[]']})
    assert await entity.async_get_segments() == []


@pytest.fixture
def xtl_vacuum(make_device, load_miot_spec):
    spec = load_miot_spec('xtl.vacuum.xm2216.json')
    device = make_device(spec, model='xtl.vacuum.xm2216')
    return device, spec.get_service('vacuum')


@pytest.mark.parametrize(('action_result', 'expected_obj'), [
    (MiotResult({'code': 0, 'out': [{'piid': 38, 'value': 'account/device/current'}]}), 'account/device/current'),
    (MiotResult({'code': 0, 'out': []}), 'test-account/test-device/0'),
    (MiotResult({'code': 1, 'out': []}), None),
    (MiotResult({'code': -1}), None),
])
async def test_xtl_account_local_rooms_require_current_map_action(xtl_vacuum, action_result, expected_obj):
    device, service = xtl_vacuum
    device.cloud = SimpleNamespace(user_id='test-account', default_server='cn')
    device.async_call_action = AsyncMock(return_value=action_result)
    entity = MiotVacuumEntity({'device': device}, service)
    assert device.local_only
    assert entity.supported_features & vacuum._CLEAN_AREA_FEATURE
    assert entity._setup_vacuum_map()
    entity._map_source.client.async_fetch = AsyncMock(return_value={
        'mapId': 1,
        'fields': ['', '', '', '[{"room_id": 7, "name": "Kitchen  "}]'],
    })
    segments = await entity.async_get_segments()
    device.async_call_action.assert_awaited_once_with(17, 12, None)
    if expected_obj is None:
        assert segments == []
        entity._map_source.client.async_fetch.assert_not_awaited()
    else:
        assert segments == [_Segment(id='map:1:7', name='Kitchen')]
        entity._map_source.client.async_fetch.assert_awaited_once_with(device.cloud, expected_obj)


@pytest.mark.parametrize('bad_action', ['get_map_data', 123])
async def test_missing_map_name_action_disables_map_setup(hass, bad_action):
    action = _FakeAction('other_action')
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': bad_action,
            'vacuum_map_name': '{{ action_results[0] if action_results else "" }}',
            'vacuum_map_template': '{{ {"map_id": map_obj.mapId} }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    assert not (entity.supported_features & vacuum._CLEAN_AREA_FEATURE)
    assert entity._setup_vacuum_map() is False
    assert entity._map_source is None


async def test_pending_map_name_action_cannot_start_room_cleaning(xtl_vacuum):
    device, service = xtl_vacuum
    device.cloud = SimpleNamespace(user_id='test-account', default_server='cn')
    device.async_call_action = AsyncMock(return_value=MiotResult({'code': 1, 'out': []}))
    entity = MiotVacuumEntity({'device': device}, service)
    assert entity._setup_vacuum_map()
    entity._map_source.client.async_fetch = AsyncMock(return_value={
        'mapId': 1, 'fields': ['', '', '', '[{"room_id":3,"name":"Old"}]'],
    })
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['map:1:3'])
    entity._map_source.client.async_fetch.assert_not_awaited()
    device.async_call_action.assert_awaited_once_with(17, 12, None)


async def test_map_id_template_with_ha_loopcontrols_can_bind_rooms(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information')],
        actions=[_FakeAction('start_room_sweep')],
        settings={
            'vacuum_room_property': 'room_information',
            'vacuum_room_clean_action': 'start_room_sweep',
            'vacuum_map_id': '{% for item in map_data or [1] %}{% if item == 1 %}{{ item }}{% break %}{% endif %}{% endfor %}',
        },
    )
    entity.async_get_properties = AsyncMock(return_value={
        'vacuum.room_information': '{"rooms":[{"id":3,"name":"Kitchen"}]}'
    })
    assert await entity.async_get_segments() == [_Segment(id='map:1:3', name='Kitchen')]


async def test_map_refresh_discards_old_action_map_after_room_lookup_switch(hass):
    action = _FakeAction('get_map_data')
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': 'get_map_data',
            'vacuum_map_name': '{{ action_results[0] }}',
            'vacuum_map_template': '{{ {"map_id": map_obj.mapId} }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.entity_id = 'vacuum.test_map_switch'
    entity.async_write_ha_state = Mock()
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    entity._map_working = True
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': ['map-a']}),
        MiotResult({'code': 0, 'out': ['map-b']}),
    ])
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(_cloud, name):
        assert name == 'map-a'
        entered.set()
        await release.wait()
        return {'mapId': 1, 'rooms': [{'id': 3, 'name': 'Old'}]}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    refreshing = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    assert await entity.async_get_segments() == []
    release.set()
    await refreshing
    assert entity._map_data is None
    entity._map_source.client.async_fetch.assert_awaited_once()


async def test_old_action_map_refresh_cannot_clear_newer_published_map(hass):
    action = _FakeAction('get_map_data')
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': 'get_map_data',
            'vacuum_map_name': '{{ action_results[0] }}',
            'vacuum_map_template': '{{ {"map_id": map_obj.mapId} }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.entity_id = 'vacuum.test_map_switch'
    entity.async_write_ha_state = Mock()
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    entity._map_working = True
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': ['map-a']}),
        MiotResult({'code': 0, 'out': ['map-b']}),
    ])
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(_cloud, _name):
        entered.set()
        await release.wait()
        return {'mapId': 1}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    refreshing = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    key = await entity._async_vacuum_map_request()
    entity._publish_vacuum_map({'map_id': 2}, key)
    release.set()
    await refreshing
    assert entity._map_data == {'map_id': 2}
    assert entity._map_data_key == key


async def test_pending_same_map_lookup_does_not_abort_cleaning(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('get_map_data'), _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': 'get_map_data',
            'vacuum_map_name': '{{ action_results[0] }}',
            'vacuum_map_id': '{{ map_data.mapId }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    pending, release, downloading = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def action(_act, *args):
        nonlocal calls
        calls += 1
        if calls == 2:
            pending.set()
            await release.wait()
        return MiotResult({'code': 0, 'out': ['map-a']})

    async def fetch(_cloud, _name):
        downloading.set()
        await pending.wait()
        return {'mapId': 1, 'rooms': [{'id': 3, 'name': 'Kitchen'}]}

    entity.async_call_action = AsyncMock(side_effect=action)
    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    cleaning = asyncio.create_task(entity.async_clean_segments(['map:1:3']))
    await downloading.wait()
    listing = asyncio.create_task(entity.async_get_segments())
    await pending.wait()
    try:
        await cleaning
        release.set()
        assert await listing == [_Segment(id='map:1:3', name='Kitchen')]
        assert entity.async_call_action.await_args.args[0].name == 'start_clean'
    finally:
        release.set()
        await asyncio.gather(cleaning, listing, return_exceptions=True)


async def test_superseded_room_lookup_keeps_newer_room_cache(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('get_map_data'), _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': 'get_map_data',
            'vacuum_map_name': '{{ action_results[0] }}',
            'vacuum_map_id': '{{ map_data.mapId }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def action(_act):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
            return MiotResult({'code': 0, 'out': ['map-a']})
        return MiotResult({'code': 0, 'out': ['map-b']})

    entity.async_call_action = AsyncMock(side_effect=action)
    entity._map_source.client.async_fetch = AsyncMock(return_value={
        'mapId': 2, 'rooms': [{'id': 7, 'name': 'Study'}],
    })
    older = asyncio.create_task(entity.async_get_segments())
    await entered.wait()
    newer = await entity.async_get_segments()
    assert newer == [_Segment(id='map:2:7', name='Study')]
    release.set()
    assert await older == []
    assert entity._room_segments_cache == newer
    assert entity._room_segments_key == entity._map_requested_key


async def test_stale_action_request_cannot_clear_newer_published_map(hass):
    action = _FakeAction('get_map_data')
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_clean')],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': 'get_map_data',
            'vacuum_map_name': '{{ action_results[0] }}',
            'vacuum_map_template': '{{ {"map_id": map_obj.mapId} }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.entity_id = 'vacuum.test_map_switch'
    entity.async_write_ha_state = Mock()
    entity.device.cloud.default_server = 'cn'
    assert entity._setup_vacuum_map()
    entity._map_working = True
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def call_action(_act):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
            return MiotResult({'code': 0, 'out': ['map-a']})
        return MiotResult({'code': 0, 'out': ['map-b']})

    entity.async_call_action = AsyncMock(side_effect=call_action)
    refreshing = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    newer_key = await entity._async_vacuum_map_request()
    entity._publish_vacuum_map({'map_id': 2}, newer_key)
    release.set()
    await refreshing
    assert entity._map_data == {'map_id': 2}
    assert entity._map_data_key == newer_key


async def test_map_name_action_results_template_works_for_rooms_and_map_refresh(hass):
    action = _FakeAction('get_map_data', siid=17, iid=12)
    entity = _make_vacuum(
        hass,
        actions=[action, _FakeAction('start_clean', siid=17, iid=1)],
        settings={
            'vacuum_map_type': 'interim_file',
            'vacuum_map_name_action': ['get_map_data', 'current'],
            'vacuum_map_name': '{{ action_results[0].obj_name if action_results and action_results[0] is mapping else "" }}',
            'vacuum_map_template': '{{ {"map_id": map_obj.mapId} }}',
            'vacuum_rooms_template': '{{ room_data.rooms }}',
            'vacuum_room_clean_action': 'start_clean',
        },
    )
    entity.entity_id = 'vacuum.test_map_action'
    entity.async_write_ha_state = Mock()
    entity.device.cloud.default_server = 'cn'
    entity.async_call_action = AsyncMock(return_value=MiotResult({
        'code': 0,
        'out': [{'piid': 38, 'value': '{"obj_name":"uid/did/42"}'}],
    }))
    assert entity._setup_vacuum_map() is True
    entity._map_source.client.async_fetch = AsyncMock(return_value={
        'mapId': 42,
        'rooms': [{'id': 3, 'name': 'Study'}],
    })

    assert await entity.async_get_segments() == [_Segment(id='3', name='Study')]
    entity.async_call_action.assert_awaited_once_with(action, ['current'])
    entity._map_source.client.async_fetch.assert_awaited_once_with(entity.device.cloud, 'uid/did/42')

    entity._map_working = True
    entity._map_source.client.async_fetch.reset_mock()
    entity._map_source._next_allowed_at = 0
    entity._map_source._retry_at = 0
    await entity._async_refresh_vacuum_map()
    assert entity._map_data == {'map_id': 42}
    entity._map_source.client.async_fetch.assert_awaited_once_with(entity.device.cloud, 'uid/did/42')


@pytest.mark.parametrize(('segment_ids', 'map_ids', 'stop_code', 'expected'), [
    (['map:1:3', 'map:1:4'], [1, 1], 0, 'clean'),
    (['map:1:3', 'map:1:4'], [1, 1], -1, 'clean'),
    (['map:1:3', 'map:1:4'], [1, 1], None, 'clean'),
    (['map:1:3'], [1, 2], -1, 'stop'),
    (['map:1:3'], [2], 0, 'reject'),
    (['map:1:3'], [None], 0, 'reject'),
    (['3'], [1], 0, 'reject'),
])
async def test_xtl_room_clean_prepares_with_stop_action(xtl_vacuum, monkeypatch, segment_ids, map_ids, stop_code, expected):
    device, service = xtl_vacuum
    device.cloud = SimpleNamespace(user_id='test-account', default_server='cn')
    entity = MiotVacuumEntity({'device': device}, service)
    assert entity._setup_vacuum_map()
    entity._map_source.client.async_fetch = AsyncMock(side_effect=[{'mapId': value} for value in map_ids])
    calls = []

    async def action(siid, aiid, params):
        if aiid == 12:
            return MiotResult({'code': 0, 'out': ['test-account/test-device/0']})
        calls.append((siid, aiid, params))
        if aiid == 3 and stop_code is None:
            raise RuntimeError('stop failed')
        return MiotResult({'code': stop_code if aiid == 3 else 0})

    async def sleep(delay):
        calls.append(('sleep', delay))

    monkeypatch.setattr(vacuum.asyncio, 'sleep', sleep)
    device.async_call_action = action
    expected_prepare = [(17, 3, None), ('sleep', 2)] if stop_code == 0 else [(17, 3, None)]
    if expected != 'clean':
        with pytest.raises(HomeAssistantError, match='current map'):
            await entity.async_clean_segments(segment_ids)
        assert calls == (expected_prepare if expected == 'stop' else [])
    else:
        await entity.async_clean_segments(segment_ids)
        assert calls[:-1] == expected_prepare
        siid, aiid, params = calls[-1]
        assert (siid, aiid) == (17, 1)
        assert params[0] == 3
        assert json.loads(params[1]) == [3, 4]


@pytest.mark.parametrize(('invalid_step', 'error'), [
    ({'action': 'missing'}, 'preparation action not found'),
    ({'action': 'start_clean', 'params': [3]}, r'start_clean.*expects 2.*got 1'),
    ({'action': 'stop_clean', 'params': [1]}, r'stop_clean.*expects 0.*got 1'),
])
async def test_invalid_later_prepare_step_does_not_stop_device(xtl_vacuum, invalid_step, error):
    device, service = xtl_vacuum
    entity = MiotVacuumEntity({'device': device}, service)
    original = entity.custom_config
    entity.custom_config = lambda key, default=None: (
        [{'action': 'stop_clean'}, invalid_step]
        if key == 'vacuum_room_clean_prepare' else original(key, default)
    )
    device.async_call_action = AsyncMock(return_value=MiotResult({'code': 0}))
    with pytest.raises(HomeAssistantError, match=error):
        await entity._async_prepare_room_clean()
    device.async_call_action.assert_not_awaited()


async def test_xtl_vacuum_stop_ends_task(xtl_vacuum):
    device, service = xtl_vacuum
    entity = MiotVacuumEntity({'device': device}, service)
    device.async_call_action = AsyncMock(return_value=MiotResult({'code': 0}))
    await entity.async_stop()
    device.async_call_action.assert_awaited_once_with(17, 3, None)


async def test_no_cloud_does_not_advertise_clean_area_for_vacuum_map_source(hass):
    entity = _make_vacuum(
        hass,
        actions=[_FakeAction('start_vacuum_room_sweep', siid=2, iid=16)],
        settings=DEVICE_CUSTOMIZES['xiaomi.vacuum.c107'],
    )
    entity._supported_features = VacuumEntityFeature(0)
    entity.device.local_only = True
    entity.device.cloud = None
    entity._setup_vacuum_rooms()
    assert not (entity._supported_features & vacuum._CLEAN_AREA_FEATURE)

    # Property-based source still advertises CLEAN_AREA in local_only mode.
    local_entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information', iid=16)],
        actions=[_FakeAction('start_vacuum_room_sweep', iid=16)],
        settings={'vacuum_room_property': 'room_information',
                  'vacuum_room_clean_action': 'start_vacuum_room_sweep'},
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


@pytest.mark.parametrize('has_local', [False, True])
def test_roborock_clean_area_requires_local_transport(make_device, load_miot_spec, has_local):
    spec = load_miot_spec('xiaomi.vacuum.ov42gl.json')
    device = make_device(spec, model='roborock.vacuum.a15')
    device.local = SimpleNamespace() if has_local else None
    entity = MiotRoborockVacuumEntity({'device': device}, spec.get_service('vacuum'))

    assert bool(entity.supported_features & vacuum._CLEAN_AREA_FEATURE) is has_local


async def test_roborock_segments_and_clean(hass):
    entity = object.__new__(MiotRoborockVacuumEntity)
    entity._state_attrs = {'room_mapping': [[16, '100', '客厅'], [17, '101', '卧室']]}
    entity.device = SimpleNamespace(info=SimpleNamespace(model='roborock.vacuum.a15'))
    entity._attr_activity = VacuumActivity.CLEANING
    entity.async_pause = AsyncMock()
    entity.async_miio_command = AsyncMock(return_value=['ok'])
    entity.get_room_mapping = AsyncMock(return_value=entity._state_attrs['room_mapping'])

    segments = await entity.async_get_segments()
    assert segments == [_Segment(id='16:100', name='客厅'), _Segment(id='17:101', name='卧室')]

    await entity.async_clean_segments([segment.id for segment in segments])
    entity.async_pause.assert_awaited_once()
    entity.async_miio_command.assert_awaited_once_with('app_segment_clean', [{'segments': [16, 17], 'repeat': 1}])

    entity.device.info.model = 'roborock.vacuum.m1s'
    entity._attr_activity = VacuumActivity.DOCKED
    entity.async_pause.reset_mock()
    entity.async_miio_command.reset_mock()
    await entity.async_clean_segments(['16:100', '16:100'])
    entity.async_pause.assert_not_awaited()
    entity.async_miio_command.assert_awaited_once_with('app_segment_clean', [16])

    entity.async_miio_command = AsyncMock(return_value={'error': 'Unsupported'})
    with pytest.raises(HomeAssistantError, match='Unsupported'):
        await entity.async_clean_segments(['16:100'])


async def test_roborock_does_not_clean_reused_segment_id_on_another_floor(hass):
    entity = object.__new__(MiotRoborockVacuumEntity)
    entity._state_attrs = {'room_mapping': [[16, '100', 'First floor']]}
    entity.device = SimpleNamespace(info=SimpleNamespace(model='roborock.vacuum.a15'))
    entity._attr_activity = VacuumActivity.DOCKED
    entity.get_room_mapping = AsyncMock(return_value=[[16, '200', 'Second floor']])
    entity.async_miio_command = AsyncMock(return_value=['ok'])

    for segment_id in ('16:100', '16'):
        with pytest.raises(HomeAssistantError, match='current map'):
            await entity.async_clean_segments([segment_id])
    entity.async_miio_command.assert_not_awaited()
    assert await entity.async_get_segments() == [_Segment(id='16:200', name='Second floor')]


async def test_miot_room_clean_rechecks_map_after_prepare(hass):
    entity = _make_vacuum(
        hass,
        props=[_FakeProp('room_information'), _FakeProp('cur_map_id', srv='map'), _FakeProp('sweep_type')],
        actions=[_FakeAction('start_room_sweep')],
        settings={'vacuum_room_property': 'room_information', 'vacuum_room_clean_action': 'start_room_sweep',
                  'vacuum_room_clean_prepare': {'property': 'sweep_type', 'value': 7}},
    )
    entity.device.async_get_properties.side_effect = [
        {'map.cur_map_id': 1, 'vacuum.room_information': [{'id': 3, 'name': 'Room'}]},
        {'map.cur_map_id': 1},
        {'map.cur_map_id': 2},
    ]
    entity.device.async_set_miot_property = AsyncMock(return_value=MiotResult({'code': 0}))
    segment, = await entity.async_get_segments()
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments([segment.id])
    entity.device.async_set_miot_property.assert_awaited_once()
    entity.async_call_action.assert_not_awaited()


async def test_roborock_room_clean_rechecks_map_after_pause():
    entity = object.__new__(MiotRoborockVacuumEntity)
    entity.device = SimpleNamespace(info=SimpleNamespace(model='roborock.vacuum.a15'))
    entity._attr_activity = VacuumActivity.CLEANING
    entity.get_room_mapping = AsyncMock(side_effect=[[[16, '100']], [[16, '200']]])
    entity.async_pause = AsyncMock()
    entity.async_miio_command = AsyncMock(return_value=['ok'])
    with pytest.raises(HomeAssistantError, match='current map'):
        await entity.async_clean_segments(['16:100'])
    entity.async_pause.assert_awaited_once()
    entity.async_miio_command.assert_not_awaited()


async def test_action_empty_out_preserves_cache_and_explicit_empty_list_clears(hass):
    entity = _make_vacuum(
        hass,
        actions=[
            _FakeAction('get_map_room_list', siid=10, iid=13),
            _FakeAction('set_room_clean', siid=2, iid=3),
        ],
        settings={'vacuum_room_action': 'get_map_room_list'},
    )
    entity.async_call_action = AsyncMock(side_effect=[
        MiotResult({'code': 0, 'out': [json.dumps({'room_list': [{'id': 11, 'name': 'Kitchen'}]})]}),
        MiotResult({'code': 0, 'out': []}),
        MiotResult({'code': 0, 'out': [{'piid': 17, 'value': '[]'}]}),
    ])
    assert await entity.async_get_segments() == [_Segment(id='11', name='Kitchen')]
    # No output parameters (out: []) preserves cached segments.
    assert await entity.async_get_segments() == [_Segment(id='11', name='Kitchen')]
    # An output parameter containing an empty room list clears cached segments.
    assert await entity.async_get_segments() == []


def test_ov42gl_subclass_removed():
    assert not hasattr(vacuum, 'MiotOv42glVacuumEntity')
