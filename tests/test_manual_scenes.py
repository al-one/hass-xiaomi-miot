import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot import DOMAIN
from custom_components.xiaomi_miot.button import ManualSceneButton
from custom_components.xiaomi_miot.core.manual_scenes import ManualScenes, manual_scene_button_names
from custom_components.xiaomi_miot.core.xiaomi_cloud import MiCloudException, MiotCloud


@pytest.fixture
async def scenes(hass):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.user_id = '1000'
    cloud.async_get_manual_scene_homes = AsyncMock(return_value=[
        {'id': '1', 'uid': '1000', 'name': 'Home'},
    ])
    cloud._async_request_manual_scene_api = AsyncMock(return_value=[
        {'scene_id': 11, 'scene_name': 'Sleep'},
    ])
    manager = ManualScenes(SimpleNamespace(
        id='synthetic', hass=hass, cloud=cloud, get_config=lambda key, default=None: default,
    ))
    manager._store = SimpleNamespace(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    yield manager, cloud
    await manager.async_close()


@pytest.mark.parametrize('failed', [True, False])
async def test_scene_lists_use_each_home_owner_and_isolate_failures(scenes, failed):
    manager, cloud = scenes
    cloud.async_get_manual_scene_homes.return_value.append(
        {'id': '2', 'uid': '2000', 'name': 'Shared home'},
    )
    request = cloud._async_request_manual_scene_api
    request.side_effect = [
        MiCloudException('failed') if failed else request.return_value,
        [{'scene_id': '22', 'scene_name': 'Work', 'room_id': '3'}],
    ]
    await manager.async_start()
    await manager._task
    assert (('1', '11') in manager.scenes) is not failed
    assert manager.get_scene(('2', '22')) == {
        'home_id': '2', 'owner_uid': '2000', 'home_name': 'Shared home',
        'scene_id': '22', 'scene_name': 'Work', 'room_id': '3',
    }
    request.assert_any_await('GetManualSceneList', {
        'home_id': '2', 'owner_uid': '2000', 'source': 'zkp', 'get_type': 2,
    })


async def test_manual_scene_api_requires_zero_code():
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value={'code': 0, 'result': []})

    assert await cloud._async_request_manual_scene_api('method', {}) == []

    cloud.async_request_api.return_value = {'code': 1, 'result': True}
    with pytest.raises(MiCloudException):
        await cloud._async_request_manual_scene_api('method', {})


@pytest.mark.parametrize('authorized', [True, False])
async def test_manual_scene_auth_refresh_retries_only_a_rejected_request(authorized):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_check_auth = AsyncMock(return_value=authorized)
    cloud.async_request_api = AsyncMock(side_effect=[
        {'code': 3}, {'code': 0, 'result': True},
    ])
    if authorized:
        assert await cloud._async_request_manual_scene_api('NewRunScene', {}) is True
    else:
        with pytest.raises(MiCloudException):
            await cloud._async_request_manual_scene_api('NewRunScene', {})
    cloud.async_check_auth.assert_awaited_once_with(notify=True)
    assert cloud.async_request_api.await_count == 1 + int(authorized)


@pytest.mark.parametrize('response', [
    {'message': 'auth err'}, {'code': 3, 'result': True}, {'code': -1, 'message': None},
    {'code': 3, 'error': 'ambiguous'}, {'code': 2.0}, {'code': 2, 'result': False},
])
async def test_ambiguous_auth_response_never_replays_scene(response):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value=response)
    cloud.async_check_auth = AsyncMock(return_value=True)
    with pytest.raises(MiCloudException):
        await cloud.async_run_manual_scene({'owner_uid': '1000', 'scene_id': '11'})
    cloud.async_check_auth.assert_not_awaited()
    cloud.async_request_api.assert_awaited_once()


async def test_run_manual_scene_uses_scene_owner_and_scope():
    cloud = MiotCloud.__new__(MiotCloud)
    cloud._async_request_manual_scene_api = AsyncMock(return_value=True)

    result = await cloud.async_run_manual_scene({
        'owner_uid': '1000',
        'scene_id': '11',
        'home_id': '1',
        'room_id': '3',
    })

    assert result is True
    cloud._async_request_manual_scene_api.assert_awaited_once_with(
        'NewRunScene',
        {
            'owner_uid': '1000',
            'scene_id': '11',
            'scene_type': 2,
            'home_id': '1',
            'room_id': '3',
        },
    )


async def test_manual_scene_buttons_share_one_device(scenes):
    manager, cloud = scenes
    cloud._async_request_manual_scene_api.return_value.append({'scene_id': '22', 'scene_name': 'Work'})
    await manager.async_start()
    await manager._task
    first, second = [ManualSceneButton(cloud, scene, manager.name(key), manager)
                     for key, scene in manager.scenes.items()]
    assert first.device_info['identifiers'] == second.device_info['identifiers'] == {
        (DOMAIN, f'{cloud.unique_id}-manual-scenes'),
    }
    assert first.icon == 'mdi:cloud-outline'
    cloud._async_request_manual_scene_api.return_value = True
    await first.async_press()
    cloud._async_request_manual_scene_api.assert_awaited_with('NewRunScene', {
        'home_id': '1', 'owner_uid': '1000', 'scene_id': '11', 'scene_type': 2,
    })
    manager.cloud_status(False)
    assert not first.available and first.icon == 'mdi:cloud-off-outline'


def test_manual_scene_button_names_disambiguate_homes():
    scenes = [
        {'scene_id': '11', 'scene_name': 'Sleep', 'home_id': '1', 'home_name': ''},
        {'scene_id': '22', 'scene_name': 'Sleep', 'home_id': '2', 'home_name': ''},
        {'scene_id': '33', 'scene_name': 'Work', 'home_id': '3', 'home_name': 'Home'},
        {'scene_id': '44', 'scene_name': 'Work', 'home_id': '4', 'home_name': 'Home'},
        {'scene_id': '55', 'scene_name': 'Away', 'home_id': '5', 'home_name': 'Family'},
    ]

    assert manual_scene_button_names(scenes) == [
        '1 Sleep',
        '2 Sleep',
        'Home Work 3-33',
        'Home Work 4-44',
        'Family Away',
    ]


@pytest.mark.parametrize('outcome,key', [
    (False, 'scene_failed'), (MiCloudException('unconfirmed'), 'scene_result_unknown'),
])
async def test_button_reports_failure_without_replaying(scenes, outcome, key):
    manager, cloud = scenes
    await manager.async_start()
    await manager._task
    button = ManualSceneButton(cloud, manager.get_scene(('1', '11')), 'Sleep', manager)
    cloud.async_run_manual_scene = AsyncMock(side_effect=[outcome])
    with pytest.raises(HomeAssistantError) as err:
        await button.async_press()
    assert err.value.translation_key == key
    cloud.async_run_manual_scene.assert_awaited_once()


@pytest.mark.parametrize('response', [None, [], ['bad'], 'bad', {'code': 0}, {'code': -1}])
async def test_manual_scene_api_rejects_malformed_responses(response):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value=response)
    with pytest.raises(MiCloudException):
        await cloud._async_request_manual_scene_api('method', {})


@pytest.mark.parametrize('bad', [
    [None], [{'scene_id': True, 'scene_name': 'Invalid'}],
    [{'scene_id': '11', 'scene_name': []}],
    [{'scene_id': '11', 'scene_name': 'Wrong home', 'home_id': '2'}],
    [{'scene_id': '12', 'scene_name': 'Wrong owner', 'owner_uid': '2000'}],
    [{'scene_id': '13', 'scene_name': 'One'}, {'scene_id': '13', 'scene_name': 'Different'}],
])
async def test_malformed_home_is_not_partially_accepted_and_recovers(scenes, bad):
    manager, cloud = scenes
    valid = {'scene_id': '14', 'scene_name': 'Valid'}
    cloud._async_request_manual_scene_api.side_effect = [[valid, *bad], [valid, valid]]
    await manager.async_start()
    await manager._task
    assert not manager.scenes
    manager.request_refresh()
    await manager._task
    assert set(manager.scenes) == {('1', '14')}


@pytest.mark.parametrize('response', [
    {'code': False, 'result': True}, {'code': 0.0, 'result': True},
    {'code': 0, 'error': {'code': -1}, 'result': True},
])
async def test_manual_scene_api_rejects_ambiguous_success_envelopes(response):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value=response)
    with pytest.raises(MiCloudException):
        await cloud._async_request_manual_scene_api('NewRunScene', {})
    assert cloud.async_request_api.await_count == 1


@pytest.mark.parametrize('result', ['true', 1, {'unexpected': True}, [True], None])
async def test_manual_scene_execution_requires_boolean_result(result):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud._async_request_manual_scene_api = AsyncMock(return_value=result)
    with pytest.raises(MiCloudException):
        await cloud.async_run_manual_scene({'owner_uid': '1000', 'scene_id': '11'})
    assert cloud._async_request_manual_scene_api.await_count == 1


@pytest.mark.parametrize('field,value', [
    ('scene_id', True), ('scene_id', ''), ('scene_id', {}),
    ('owner_uid', False), ('home_id', []), ('room_id', True),
])
async def test_manual_scene_invalid_execution_identity_is_not_sent(field, value):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud._async_request_manual_scene_api = AsyncMock(return_value=True)
    scene = {'owner_uid': '1000', 'scene_id': '11', field: value}
    with pytest.raises(MiCloudException):
        await cloud.async_run_manual_scene(scene)
    cloud._async_request_manual_scene_api.assert_not_awaited()


async def test_manual_scene_rejects_overlap_and_releases_guard_after_cancellation():
    cloud = MiotCloud.__new__(MiotCloud)
    entered = asyncio.Event()

    async def execute(*args):
        entered.set()
        await asyncio.Event().wait()

    cloud._async_request_manual_scene_api = AsyncMock(side_effect=execute)
    scene = {'owner_uid': '1000', 'home_id': '1', 'scene_id': '11'}
    first = asyncio.create_task(cloud.async_run_manual_scene(scene))
    await entered.wait()
    try:
        with pytest.raises(MiCloudException, match='already running'):
            await cloud.async_run_manual_scene(dict(scene))
        assert cloud._async_request_manual_scene_api.await_count == 1
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    assert not cloud._manual_scene_in_flight
    cloud._async_request_manual_scene_api = AsyncMock(return_value=True)
    assert await cloud.async_run_manual_scene(scene) is True


async def test_different_manual_scenes_do_not_share_an_execution_lock():
    cloud = MiotCloud.__new__(MiotCloud)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(*args):
        entered.set()
        await release.wait()
        return True

    cloud._async_request_manual_scene_api = AsyncMock(side_effect=execute)
    tasks = []
    try:
        for scene_id in ('11', '12'):
            tasks.append(asyncio.create_task(cloud.async_run_manual_scene({
                'owner_uid': '1000', 'home_id': '1', 'scene_id': scene_id,
            })))
        await entered.wait()
        await asyncio.sleep(0)
        assert cloud._async_request_manual_scene_api.await_count == 2
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert not cloud._manual_scene_in_flight


@pytest.mark.parametrize('response', [
    None, [], {'code': False, 'result': {'homelist': []}},
    {'code': 3, 'result': {'homelist': []}}, {'code': 0, 'result': {}},
    {'code': 0, 'result': {'homelist': [None]}},
])
async def test_complete_home_discovery_rejects_failure_instead_of_empty(response):
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value=response)
    with pytest.raises(MiCloudException):
        await cloud.async_get_manual_scene_homes()


async def test_confirmed_empty_home_snapshot_is_valid_and_needs_no_device_poll():
    cloud = MiotCloud.__new__(MiotCloud)
    cloud.async_request_api = AsyncMock(return_value={'code': 0, 'result': {'homelist': []}})
    assert await cloud.async_get_manual_scene_homes() == []
    cloud.async_request_api.assert_awaited_once()


async def test_home_timeout_propagates_without_notifying_another_session(hass):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.service_token = 'synthetic'
    manager = SimpleNamespace(cloud=object(), cloud_status=Mock())
    cloud.hass_entry = SimpleNamespace(manual_scenes=manager)
    cloud.async_request_rc4_api = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await cloud.get_home_devices(raise_timeout=True)
    manager.cloud_status.assert_not_called()
    manager.cloud = cloud
    with pytest.raises(MiCloudException):
        await cloud.async_get_manual_scene_homes()
    manager.cloud_status.assert_called_once_with(False)


async def test_passive_status_recovery_uses_valid_existing_traffic(hass):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.service_token = 'synthetic'
    manager = SimpleNamespace(cloud=cloud, cloud_status=Mock())
    cloud.hass_entry = SimpleNamespace(manual_scenes=manager)
    cloud.async_request_rc4_api = AsyncMock(side_effect=[
        TimeoutError(), '{"code":0,"error":"failed"}', '{"code":0,"result":[]}',
    ])
    assert await cloud.async_request_api('synthetic/read', {}, debug=False) is None
    await cloud.async_request_api('synthetic/read', {}, debug=False)
    manager.cloud_status.assert_called_once_with(False)
    await cloud.async_request_api('synthetic/read', {}, debug=False)
    assert [call.args for call in manager.cloud_status.call_args_list] == [(False,), (True,)]


@pytest.mark.parametrize('marker', ['error', 'invalid', 'message'])
async def test_scene_reply_uses_envelope_not_embedded_words(hass, monkeypatch, caplog, marker):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.service_token = 'synthetic'
    payload = f'opaque{marker}sample'
    response = SimpleNamespace(status=200, text=AsyncMock(return_value=payload))
    post = AsyncMock(return_value=response)
    cloud.api_session = Mock(return_value=SimpleNamespace(post=post))
    cloud.rc4_params = Mock(return_value={'_nonce': 'synthetic'})
    cloud.signed_nonce = Mock(return_value='synthetic')
    decode = Mock(return_value=b'{"code":0,"result":[]}')
    monkeypatch.setattr(MiotCloud, 'decrypt_data', decode)
    home = {'home_id': '1', 'owner_uid': '1000'}
    assert await cloud.async_get_manual_scene_home(home) == []
    response.text.return_value = '  {"code":0,"result":[]}'
    assert await cloud.async_get_manual_scene_home(home) == []
    decode.assert_called_once_with('synthetic', payload)
    assert post.await_count == 2
    assert payload not in caplog.text


async def test_one_home_timeout_is_not_an_account_outage(hass, caplog):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.service_token = 'synthetic'
    manager = SimpleNamespace(cloud=cloud, cloud_status=Mock())
    cloud.hass_entry = SimpleNamespace(manual_scenes=manager)
    cloud.async_request_rc4_api = AsyncMock(side_effect=TimeoutError())
    cloud.attrs['timeouts'] = 5
    with pytest.raises(MiCloudException):
        await cloud.async_get_manual_scene_home({'home_id': '1', 'owner_uid': '1000'})
    manager.cloud_status.assert_not_called()
    assert 'owner_uid' not in caplog.text


async def test_scene_cancellation_is_not_swallowed_or_retried(hass):
    cloud = MiotCloud(hass, 'demo', 'synthetic', 'cn')
    cloud.service_token = 'synthetic'
    cloud.async_request_rc4_api = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await cloud.async_run_manual_scene({'owner_uid': '1000', 'home_id': '1', 'scene_id': '11'})
    assert not cloud._manual_scene_in_flight
    cloud.async_request_rc4_api.assert_awaited_once()
