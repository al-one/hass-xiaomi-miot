"""MA1 uses local miIO commands and reports a four-field clean property."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.xiaomi_miot.core.miio2miot import Miio2MiotHelper
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.switch import SwitchEntity

MODEL = 'xiaomi.aircondition.ma1'


@pytest.fixture
def ac(hass, make_device):
    spec = MiotSpec(hass, {
        'type': 'urn:miot-spec-v2:device:air-conditioner:0000A004:xiaomi-ma1:4',
        'services': [{
            'iid': 9, 'type': 'urn:xiaomi-spec:service:maintenance:00007801:xiaomi-ma1:1',
            'properties': [{
                'iid': 1, 'type': 'urn:xiaomi-spec:property:clean:00000001:xiaomi-ma1:1',
                'format': 'string', 'access': ['read', 'notify', 'write'],
            }],
        }],
    })
    device = make_device(spec, model=MODEL)
    device.local = AsyncMock()
    device.miio2miot = Miio2MiotHelper.from_model(hass, MODEL, spec)
    device.entry.adders['switch'] = Mock()
    device.available = True
    device.update_main_status = AsyncMock()
    return device


@pytest.fixture
def switch(ac):
    ac.add_entities('switch')
    entity, = ac.entities.values()
    assert type(entity) is SwitchEntity
    return entity


async def test_poll_and_progress(ac, switch, freezer):
    helper = ac.miio2miot
    assert helper.miio_props.count('clean') == 1
    ac.local.async_get_prop.return_value = ['1,50,2,0' if p == 'clean' else 0 for p in helper.miio_props]
    results = await helper.async_get_miot_props(ac.local, ac.miot_mapping())
    ac.dispatch(ac.decode(results))
    assert switch.is_on
    attrs = switch.extra_state_attributes
    assert attrs['stage'] == 'freezing'
    assert attrs['progress'] == 50
    assert attrs['can_stop'] is False
    finish = datetime.fromisoformat(attrs['estimated_finish'])
    assert finish == dt_util.now().replace(microsecond=0) + timedelta(minutes=15)
    freezer.tick(timedelta(seconds=30))
    ac.dispatch(ac.decode(results))
    assert datetime.fromisoformat(switch.extra_state_attributes['estimated_finish']) == finish


@pytest.mark.parametrize('raw, on, stage', [
    ('0,0,0,1', False, 'idle'), ('1,10,1,1', True, 'condensing'),
    ('1,65,3,1', True, 'defrosting'), ('1,90,4,0', True, 'drying'),
    ('0,100,4,1', False, 'completed'), ('1,-1,9,1', True, 'unknown'),
])
def test_state(switch, raw, on, stage):
    switch.set_state({switch.attr: raw})
    assert switch.is_on is on
    assert switch.extra_state_attributes['stage'] == stage
    if not on or '-1' in raw:
        assert switch.extra_state_attributes['estimated_finish'] is None


@pytest.mark.parametrize('enable, replies', [
    (True, [['0,0,0,1'], [0], ['ok']]),
    (False, [['1,25,1,1'], ['ok']]),
])
async def test_control(ac, switch, enable, replies):
    switch.set_state({switch.attr: '0,0,0,1' if enable else '1,25,1,1'})
    send = ac.local.async_send
    send.side_effect = replies
    await (switch.async_turn_on() if enable else switch.async_turn_off())
    send.assert_awaited_with('set_clean', [int(enable)], tries=1)
    assert type(send.await_args.args[1][0]) is int
    assert switch.is_on is enable
    assert send.await_count == len(replies)
    assert switch.extra_state_attributes['estimated_finish'] is None
    ac.local.async_get_prop.assert_not_called()
    ac.update_main_status.assert_not_awaited()


@pytest.mark.parametrize('enable, replies', [
    (True, [['0,0,0,1'], [1]]), (False, [['1,70,3,0']]),
    (True, [['1,100,4,1']]), (True, [['1,foo,1,1']]), (False, [['1,101,2,1']]), (True, [[]]),
])
async def test_reject_unsafe_or_invalid(ac, switch, enable, replies):
    ac.local.async_send.side_effect = replies
    with pytest.raises(HomeAssistantError):
        await (switch.async_turn_on() if enable else switch.async_turn_off())
    assert all(c.args[0] == 'get_prop' for c in ac.local.async_send.await_args_list)


@pytest.mark.parametrize('enable, status', [
    (True, '1,10,1,1'), (False, '0,0,0,1'), (False, '1,100,4,1'),
])
async def test_no_repeated_commands(ac, switch, enable, status):
    ac.local.async_send.return_value = [status]
    await (switch.async_turn_on() if enable else switch.async_turn_off())
    ac.local.async_send.assert_awaited_once_with('get_prop', ['clean'])
    assert switch.is_on is enable


async def test_failed_ack(ac, switch):
    ac.local.async_send.side_effect = [['1,10,1,1'], ['error']]
    switch.set_state({switch.attr: '1,10,1,1'})
    with pytest.raises(HomeAssistantError, match='acknowledge'):
        await switch.async_turn_off()
    assert switch.is_on is True
    ac.update_main_status.assert_not_awaited()


def test_missing_or_invalid_status(ac, switch):
    ac.dispatch(ac.decode({'siid': 9, 'piid': 1, 'value': '1,50,2,0'}))
    assert switch.is_on
    ac.dispatch(ac.decode({'siid': 9, 'piid': 1, 'value': 'malformed'}))
    assert switch.is_on is None
    assert 'estimated_finish' not in switch.extra_state_attributes


def test_no_cloud_only_switch(ac):
    ac.entry.get_config = lambda k, default=None: {'username': 'test', 'conn_mode': 'cloud'}.get(k, default)
    ac.local = ac.miio2miot = None
    ac.add_entities('switch')
    assert not ac.entities


def test_reuse_existing_switch(ac):
    conv = ac.find_converter('switch.maintenance.clean')
    ac.add_converter_by_property(conv.prop, domain='switch')
    ac.add_entities('switch')
    entity, = ac.entities.values()
    assert type(entity) is SwitchEntity
    assert entity.conv is conv


async def test_no_unguarded_cloud_fallback(ac, switch):
    ac.entry.get_config = lambda k, default=None: {'username': 'test', 'conn_mode': 'auto'}.get(k, default)
    ac.cloud = AsyncMock()
    ac._local_state = False
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    ac.cloud.async_set_props.assert_not_called()


def test_sibling_mappings(ac):
    for model in ('ma2', 'ma4', 'ma5', 'ma6', 'ma9'):
        helper = Miio2MiotHelper.from_model(ac.hass, 'xiaomi.aircondition.' + model, ac.spec)
        assert 'clean' not in helper.miio_props
        assert helper.has_setter(2, piid=1)
