"""Vacuum map publication and lifecycle regressions."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.components.vacuum import VacuumEntityFeature
from homeassistant.util import dt as dt_util

from custom_components.xiaomi_miot.core.vacuum_map import VacuumMapError
from custom_components.xiaomi_miot.core import vacuum_map
from custom_components.xiaomi_miot.vacuum import MiotVacuumEntity


def make_entity(hass, **overrides):
    entity = object.__new__(MiotVacuumEntity)
    entity.hass = hass
    entity.entity_id = 'vacuum.test'
    entity._available = True
    entity._state_attrs = {}
    entity._supported_features = VacuumEntityFeature(0)
    entity.async_write_ha_state = Mock()
    entity.device = SimpleNamespace(
        did='test-did', cloud=SimpleNamespace(user_id='test-uid', default_server='cn'), local_only=False,
        props={'vacuum_map.map_obj_name': '{"obj_name":"map-a"}'},
    )
    settings = {
        'vacuum_map_type': 'interim_file',
        'vacuum_map_name': "{{ (attrs['vacuum_map.map_obj_name'] | from_json).get('obj_name', '') }}",
        'vacuum_map_template': "{{ {'x': map_obj.position.x, 'y': map_obj.position.y} }}",
    }
    settings.update(overrides)
    entity.custom_config = lambda key, default=None: settings.get(key, default)
    entity._setup_vacuum_map()
    return entity


async def test_failed_map_property_does_not_reuse_old_object(hass):
    entity = make_entity(hass)
    entity._map_source.client.async_fetch = AsyncMock(return_value={'position': {'x': 0, 'y': 42}})
    entity._map_working = True
    await entity._async_refresh_vacuum_map()
    assert entity.extra_state_attributes['map_data'] == {'x': 0, 'y': 42}
    entity.device.props['vacuum_map.map_obj_name.error'] = '-1'
    await entity._async_refresh_vacuum_map()
    assert 'map_data' not in entity.extra_state_attributes
    entity._map_source.client.async_fetch.assert_awaited_once()


async def test_paused_vacuum_does_not_publish_in_flight_result(hass):
    entity = make_entity(hass)
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_):
        entered.set()
        await release.wait()
        return {'position': {'x': 5, 'y': 6}}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._map_working = True
    auto = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    entity._sync_vacuum_map_state('paused')
    release.set()
    await auto
    assert 'map_data' not in entity.extra_state_attributes
    entity.async_write_ha_state.assert_not_called()


async def test_state_machine_pause_discards_result_queued_before_callback(hass):
    entity = make_entity(hass)
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_):
        entered.set()
        await release.wait()
        return {'position': {'x': 5, 'y': 6}}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._map_working = True
    auto = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    # HA already stores the paused state, but the state-change callback is still queued.
    hass.states.async_set('vacuum.test', 'paused')
    release.set()
    await auto
    assert 'map_data' not in entity.extra_state_attributes
    entity.async_write_ha_state.assert_not_called()


async def test_removed_entity_discards_in_flight_result(hass):
    entity = make_entity(hass)
    entered = asyncio.Event()

    async def fetch(*_):
        entered.set()
        await asyncio.Future()

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._map_working = True
    auto = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    entity._remove_vacuum_map()
    await auto
    entity.async_write_ha_state.assert_not_called()


async def test_map_refresh_does_not_block_startup(hass):
    entity = make_entity(hass)
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_):
        entered.set()
        await release.wait()
        return {'position': {'x': 1, 'y': 2}}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._sync_vacuum_map_state('cleaning')
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    assert entity._map_tick_task in hass._background_tasks
    assert 'map_data' not in entity.extra_state_attributes
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity.extra_state_attributes['map_data'] == {'x': 1, 'y': 2}
    entity._remove_vacuum_map()


async def test_working_refreshes_and_leaving_work_stops(hass, freezer):
    entity = make_entity(hass)
    fetch = entity._map_source.client.async_fetch = AsyncMock(side_effect=[
        {'position': {'x': 0, 'y': 42}}, {'position': {'x': 5, 'y': 6}},
    ])
    entity._sync_vacuum_map_state('cleaning')
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity.extra_state_attributes['map_data'] == {'x': 0, 'y': 42}
    entity._state_attrs = {'battery': 80}
    assert entity.extra_state_attributes['map_data'] == {'x': 0, 'y': 42}

    entity._sync_vacuum_map_state('returning')
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity.extra_state_attributes['map_data'] == {'x': 5, 'y': 6}
    entity._sync_vacuum_map_state('docked')
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == 2
    assert entity.extra_state_attributes['map_data'] == {'x': 5, 'y': 6}
    entity._remove_vacuum_map()


@pytest.mark.parametrize('property_valid', [True, False])
async def test_stopping_clears_snapshot_when_cached_object_changes_or_is_invalid(hass, property_valid):
    entity = make_entity(hass)
    fetch = entity._map_source.client.async_fetch = AsyncMock(return_value={'position': {'x': 1, 'y': 2}})
    entity._sync_vacuum_map_state('cleaning')
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity.extra_state_attributes['map_data'] == {'x': 1, 'y': 2}
    if property_valid:
        entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-b"}'
    else:
        entity.device.props['vacuum_map.map_obj_name.error'] = '-1'

    entity._sync_vacuum_map_state('paused')
    assert 'map_data' not in entity.extra_state_attributes
    fetch.assert_awaited_once()
    entity._remove_vacuum_map()


async def test_zero_interval_disables_map_refresh(hass):
    entity = make_entity(hass, vacuum_map_interval=0)
    entity._sync_vacuum_map_state('cleaning')
    assert entity._map_source is None


async def test_parallel_automatic_refreshes_share_result(hass):
    first = make_entity(hass)
    second = make_entity(hass)
    second._remove_vacuum_map()
    second.device = first.device
    second._setup_vacuum_map()
    entered, release = asyncio.Event(), asyncio.Event()

    async def download(*_):
        entered.set()
        await release.wait()
        return {'position': {'x': 10, 'y': 20}}

    fetch = first._map_source.client.async_fetch = AsyncMock(side_effect=download)
    first._sync_vacuum_map_state('cleaning')
    await entered.wait()
    second._sync_vacuum_map_state('cleaning')
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    fetch.assert_awaited_once()
    assert first.extra_state_attributes['map_data'] == second.extra_state_attributes['map_data'] == {'x': 10, 'y': 20}
    first._remove_vacuum_map()
    second._remove_vacuum_map()


async def test_readded_entity_discards_old_refresh_even_with_shared_source(hass):
    entity = make_entity(hass)
    sibling = make_entity(hass)
    sibling._remove_vacuum_map()
    sibling.device = entity.device
    sibling._setup_vacuum_map()
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(*_):
        entered.set()
        await release.wait()
        return {'position': {'x': 5, 'y': 6}}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._map_working = True
    auto = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    entity._remove_vacuum_map()
    entity._setup_vacuum_map()
    release.set()
    await auto
    assert 'map_data' not in entity.extra_state_attributes
    entity.async_write_ha_state.assert_not_called()
    entity._remove_vacuum_map()
    sibling._remove_vacuum_map()


async def test_object_switch_during_failed_refresh_clears_published_map(hass):
    entity = make_entity(hass)
    entered, release = asyncio.Event(), asyncio.Event()

    async def fetch(_cloud, name):
        assert name == 'map-a'
        if not entered.is_set() and entity._map_data is None:
            return {'position': {'x': 1, 'y': 2}}
        entered.set()
        await release.wait()
        raise VacuumMapError('Download failed', retry_after=60)

    transport = entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    entity._map_working = True
    await entity._async_refresh_vacuum_map()
    assert entity.extra_state_attributes['map_data'] == {'x': 1, 'y': 2}
    auto = asyncio.create_task(entity._async_refresh_vacuum_map())
    await entered.wait()
    entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-b"}'
    release.set()
    await auto
    assert 'map_data' not in entity.extra_state_attributes
    assert transport.await_count == 2
    entity._remove_vacuum_map()


@pytest.mark.parametrize('retry_after', [None, 120])
async def test_new_object_bypasses_failure_backoff_but_not_rate_limit(hass, monkeypatch, retry_after):
    clock = Mock(return_value=1000)
    monkeypatch.setattr(vacuum_map, 'monotonic', clock)
    entity = make_entity(hass)
    fetch = entity._map_source.client.async_fetch = AsyncMock(side_effect=[
        VacuumMapError('Download failed', retry_after=retry_after),
        {'position': {'x': 5, 'y': 6}},
    ])
    entity._map_working = True
    await entity._async_refresh_vacuum_map()
    clock.return_value = 1010
    entity.device.props['vacuum_map.map_obj_name'] = '{"index":1,"obj_name":"map-a"}'
    await entity._async_refresh_vacuum_map()
    fetch.assert_awaited_once()

    entity.device.props['vacuum_map.map_obj_name'] = '{"obj_name":"map-b"}'
    await entity._async_refresh_vacuum_map()
    if retry_after is not None:
        fetch.assert_awaited_once()
        clock.return_value = 1000 + retry_after
        await entity._async_refresh_vacuum_map()
    assert [call.args[1] for call in fetch.await_args_list] == ['map-a', 'map-b']
    assert entity.extra_state_attributes['map_data'] == {'x': 5, 'y': 6}
    entity._remove_vacuum_map()


async def test_rate_limit_does_not_follow_cloud_scope_change(hass, monkeypatch):
    clock = Mock(return_value=1000)
    monkeypatch.setattr(vacuum_map, 'monotonic', clock)
    entity = make_entity(hass)
    fetch = entity._map_source.client.async_fetch = AsyncMock(side_effect=[
        VacuumMapError('Download failed', retry_after=120),
        {'position': {'x': 5, 'y': 6}},
    ])
    entity._map_working = True
    await entity._async_refresh_vacuum_map()
    clock.return_value = 1010
    entity.device.cloud.default_server = 'de'
    await entity._async_refresh_vacuum_map()
    assert [call.args[1] for call in fetch.await_args_list] == ['map-a', 'map-a']
    assert entity.extra_state_attributes['map_data'] == {'x': 5, 'y': 6}
    entity._remove_vacuum_map()


async def test_cloud_region_change_before_publication_discards_snapshot(hass):
    entity = make_entity(hass)
    entity._map_working = True

    async def fetch(cloud, _name):
        cloud.default_server = 'de'
        return {'position': {'x': 1, 'y': 2}}

    entity._map_source.client.async_fetch = AsyncMock(side_effect=fetch)
    await entity._async_refresh_vacuum_map()
    assert 'map_data' not in entity.extra_state_attributes
    entity.async_write_ha_state.assert_not_called()
    entity._remove_vacuum_map()
