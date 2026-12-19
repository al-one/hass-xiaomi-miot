"""Test Xiaomi Home alarm scenes through the Xiaomi Miot service."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot import DOMAIN, SERVICE_TO_METHOD_BASE, bind_services_to_entries
from custom_components.xiaomi_miot.remote import AcpartnerRemoteEntity

ENTITY_ID = 'remote.acpartner'


@pytest.fixture
def alarm_remote(hass):
    entity = AcpartnerRemoteEntity.__new__(AcpartnerRemoteEntity)
    entity._alarm_lock = asyncio.Lock()
    entity._config = {'miot_did': 'test-device'}
    entity.custom_config = lambda key: None
    entity.async_request_xiaomi_api = AsyncMock()
    hass.data[DOMAIN]['entities'][ENTITY_ID] = entity
    bind_services_to_entries(hass, SERVICE_TO_METHOD_BASE)
    return entity.async_request_xiaomi_api


def cloud_result(result):
    return {'code': 0, 'result': result}


SCENE_ID = '123456789012345'
SCENE = {
    'us_id': int(SCENE_ID), 'st_id': 8, 'identify': 'lumi_gateway_clock_timer',
    'authed': ['test-device'], 'name': 'Morning', 'type': 1, 'local_dev': 'test-device',
    'setting': {
        'enable_timer': '1', 'on_method': 'play_alarm_clock',
        'on_time': '30 7 18 12 *', 'on_param': ['on', '20', 100],
        'enable_timer_off': '0', 'off_time': '30 7 18 12 *',
    },
}


async def call_scene(hass, operation, **fields):
    return await hass.services.async_call(
        DOMAIN, 'acpartner_alarm_scene',
        {'entity_id': ENTITY_ID, 'operation': operation, **fields},
        blocking=True, return_response=True,
    )


async def test_scene_list_filters_out_other_devices(hass, alarm_remote):
    other = {**SCENE, 'us_id': 8, 'authed': ['other-device']}
    alarm_remote.return_value = cloud_result({'0': SCENE, '1': other})

    assert await call_scene(hass, 'list') == {'alarms': [{
        'us_id': SCENE_ID, 'name': 'Morning', 'schedule': '30 7 18 12 *', 'enabled': True,
    }]}


async def test_scene_update_preserves_date_and_sound_with_normalized_off_time(hass, alarm_remote):
    updated = {
        **SCENE,
        'setting': {**SCENE['setting'], 'on_time': '45 7 18 12 *', 'off_time': '45 7 18 12 *'},
    }
    alarm_remote.side_effect = [
        cloud_result([SCENE]),
        cloud_result({'status': 0, 'us_id': SCENE_ID}),
        cloud_result([updated]),
    ]

    result = await call_scene(hass, 'update', us_id=int(SCENE_ID), minute=45)
    assert result['schedule'] == '45 7 18 12 *'
    action = alarm_remote.await_args_list[1]
    assert action.args == ('scene/edit',)
    assert action.kwargs['data']['us_id'] == SCENE_ID
    assert 'local_dev' not in action.kwargs['data']
    assert 'type' not in action.kwargs['data']
    assert action.kwargs['data']['setting'] == {**SCENE['setting'], 'on_time': '45 7 18 12 *'}


async def test_scene_disable_refuses_id_outside_target_device(hass, alarm_remote):
    alarm_remote.return_value = cloud_result([SCENE])

    with pytest.raises(HomeAssistantError, match='not found'):
        await call_scene(hass, 'disable', us_id='42')
    assert [call.args[0] for call in alarm_remote.await_args_list] == ['scene/list']


async def test_scene_create_refuses_to_report_existing_id_as_new(hass, alarm_remote):
    alarm_remote.side_effect = [
        cloud_result([SCENE]),
        cloud_result({'status': 0, 'us_id': SCENE_ID}),
    ]

    with pytest.raises(HomeAssistantError, match='unexpected alarm scene ID'):
        await call_scene(hass, 'create', hour=7, minute=30, enabled=False)
    action = alarm_remote.await_args_list[1]
    assert action.kwargs['data']['us_id'] == '0'
    assert action.kwargs['data']['setting']['enable_timer'] == '0'



async def test_create_one_time_alarm_uses_xiaomi_month_and_day(hass, alarm_remote):
    saved = {
        **SCENE,
        'name': 'Alarm',
        'setting': {
            **SCENE['setting'],
            'enable_timer': '0', 'enable_timer_on': '1',
            'on_time': '15 8 2 1 *', 'off_time': '15 8 2 1 *',
            'off_method': 'play_alarm_clock', 'on_param': ['on', '20', 50],
            'off_param': '', 'on_filter': '', 'off_filter': '', 'timer_type': '0',
        },
    }
    alarm_remote.side_effect = [
        cloud_result([]),
        cloud_result({'status': 0, 'us_id': SCENE_ID}),
        cloud_result([saved]),
    ]
    with patch('custom_components.xiaomi_miot.remote.dt.now', return_value=datetime(2026, 12, 30)):
        result = await call_scene(
            hass, 'create', hour=8, minute=15, date='2027-01-02', enabled=False,
        )

    assert result['schedule'] == '15 8 2 1 *'
    assert alarm_remote.await_args_list[1].kwargs['data']['setting'] == saved['setting']


async def test_update_one_time_date_preserves_existing_hour_and_minute(hass, alarm_remote):
    saved = {**SCENE, 'setting': {**SCENE['setting'], 'on_time': '30 7 2 1 *'}}
    alarm_remote.side_effect = [
        cloud_result([SCENE]),
        cloud_result({'status': 0, 'us_id': SCENE_ID}),
        cloud_result([saved]),
    ]
    with patch('custom_components.xiaomi_miot.remote.dt.now', return_value=datetime(2026, 12, 30)):
        result = await call_scene(hass, 'update', us_id=SCENE_ID, date='2027-01-02')

    assert result['schedule'] == '30 7 2 1 *'


async def test_date_and_weekly_repeat_cannot_be_combined(hass, alarm_remote):
    with pytest.raises(vol.Invalid):
        await call_scene(hass, 'create', hour=8, minute=15, date='2027-01-02', days=31)
    alarm_remote.assert_not_awaited()


async def test_date_that_cannot_be_represented_without_year_is_rejected(hass, alarm_remote):
    alarm_remote.return_value = cloud_result([])
    with patch('custom_components.xiaomi_miot.remote.dt.now', return_value=datetime(2026, 12, 30)):
        with pytest.raises(HomeAssistantError, match='next 365 days'):
            await call_scene(hass, 'create', hour=8, minute=15, date='2028-01-02')
    assert [call.args[0] for call in alarm_remote.await_args_list] == ['scene/list']
