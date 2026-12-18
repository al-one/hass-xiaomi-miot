"""Native-unit restoration and the device's raw cloud baseline."""

from datetime import datetime, timedelta
from types import SimpleNamespace, MethodType
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import State
from homeassistant.helpers.restore_state import RestoredExtraData

from custom_components.xiaomi_miot.core.converters import BaseConv
from custom_components.xiaomi_miot.core.device import Device, DeviceInfo
from custom_components.xiaomi_miot.core.hass_entity import XEntity
from custom_components.xiaomi_miot.core.utils import (
    local_zone, power_cost_period, parse_power_cost_records, power_cost_decreased,
    power_cost_record_dates,
)
from custom_components.xiaomi_miot.core.templates import template
from homeassistant.util import dt as dt_util
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec
from custom_components.xiaomi_miot.sensor import SensorEntity


@pytest.fixture(autouse=True)
def fixed_energy_time(freezer):
    """Keep relative day/month records independent of the execution date."""
    freezer.move_to('2026-09-29T12:00:00+00:00')


def make_sensor(hass, key, ratio):
    sensor = SensorEntity.__new__(SensorEntity)
    sensor.hass = hass
    sensor.conv = BaseConv(key, 'sensor')
    sensor.attr = sensor.conv.full_name
    sensor._attr_native_unit_of_measurement = 'kWh'
    sensor._attr_native_value = None
    sensor.custom_value_ratio = ratio
    # The entity is deliberately not added to a real platform in this unit
    # test; execute its registered cleanup to avoid leaking the midnight timer.
    sensor.async_on_remove = Mock(side_effect=lambda remove: remove())
    device = SimpleNamespace(props={}, data={}, log=Mock(), available=True)
    device._filter_power_cost_statistics = MethodType(Device._filter_power_cost_statistics, device)
    sensor.device = device
    return sensor


@pytest.mark.parametrize('key', ['power_cost_today', 'power_cost_month_2'])
@pytest.mark.parametrize('ratio', [0, 0.01, 0.001])
@pytest.mark.parametrize('extra_kind', ['none', 'legacy', 'native'])
async def test_restore_display_wh_as_native_kwh_and_raw_baseline(hass, key, ratio, extra_kind):
    sensor = make_sensor(hass, key, ratio)
    now = datetime.now(local_zone(hass))
    period = power_cost_period(sensor.attr, now)
    extra = None
    if extra_kind == 'legacy':
        extra = RestoredExtraData({sensor.attr: 17.5})
    elif extra_kind == 'native':
        extra = RestoredExtraData({
            'native_value': 17.5, 'native_unit_of_measurement': 'kWh',
            'power_cost_period': period,
        })
    sensor.async_get_last_extra_data = AsyncMock(return_value=extra)
    sensor.async_get_last_state = AsyncMock(return_value=State(
        'sensor.test_energy', '17500', {'unit_of_measurement': 'Wh'},
        last_changed=now,
    ))
    with patch.object(XEntity, 'async_added_to_hass', new=AsyncMock()):
        await sensor.async_added_to_hass()
    assert sensor.native_value == pytest.approx(17.5)
    assert sensor.device.props[key] == pytest.approx(17.5 / (ratio or 1))
    assert sensor.device._filter_power_cost_statistics({key: 0}, now) == {}
    assert sensor.get_state()['native_unit_of_measurement'] == 'kWh'
    assert sensor.attr not in sensor.get_state()


async def test_restore_previous_day_does_not_block_new_day(hass):
    sensor = make_sensor(hass, 'power_cost_today', 0.01)
    now = datetime.now(local_zone(hass))
    sensor.async_get_last_extra_data = AsyncMock(return_value=None)
    sensor.async_get_last_state = AsyncMock(return_value=State(
        'sensor.test_energy', '17.5', {'unit_of_measurement': 'kWh'},
        last_changed=now - timedelta(days=1),
    ))
    with patch.object(XEntity, 'async_added_to_hass', new=AsyncMock()):
        await sensor.async_added_to_hass()
    assert sensor.native_value is None
    assert sensor.device._filter_power_cost_statistics({'power_cost_today': 15}, now) == {'power_cost_today': 15}


@pytest.mark.parametrize('key,raw,ratio', [
    ('power_cost_today', 164, 0.01),
    ('power_cost_today_2', 14, 0.01),
    ('power_cost_today', 1522893, 0.000001),
    ('power_cost_month', 2752913, 0.000001),
])
@pytest.mark.parametrize('exact', [False, True])
async def test_restore_preserves_raw_precision_and_accepts_identical_sample(hass, key, raw, ratio, exact):
    sensor = make_sensor(hass, key, ratio)
    now = datetime.now(local_zone(hass))
    period = power_cost_period(sensor.attr, now)
    native = round(raw * ratio, 3)
    extra = {
        'native_value': native, 'native_unit_of_measurement': 'kWh',
        'power_cost_period': period,
    }
    if exact:
        extra.update(raw_value=raw, value_ratio=ratio)
    sensor.async_get_last_extra_data = AsyncMock(return_value=RestoredExtraData(extra))
    sensor.async_get_last_state = AsyncMock(return_value=State(
        'sensor.test_energy', str(native), {'unit_of_measurement': 'kWh'},
        last_changed=now,
    ))
    with patch.object(XEntity, 'async_added_to_hass', new=AsyncMock()):
        await sensor.async_added_to_hass()
    assert sensor.native_value == native
    if exact:
        assert sensor.device.props[key] == raw
        assert sensor.get_state()['raw_value'] == raw
    else:
        assert 'raw_value' not in sensor.get_state()
    assert sensor.device._filter_power_cost_statistics({key: 0}, now) == {}
    assert sensor.device._filter_power_cost_statistics({key: raw / 2}, now) == {}
    attrs = sensor.device._filter_power_cost_statistics({key: raw}, now)
    assert attrs == {key: raw}
    sensor.device.props.update(attrs)
    sensor.set_state({key: raw})
    assert sensor.native_value == native
    assert sensor.get_state()['raw_value'] == raw
    # Once a real sample establishes precision, even a sub-display decline is rejected.
    assert sensor.device._filter_power_cost_statistics({key: raw - 1}, now) == {}


def test_raw_roundoff_keeps_baseline_without_warning():
    key = 'power_cost_today'
    now = datetime.now().astimezone()
    device = SimpleNamespace(
        props={key: 14.000000000000002}, log=Mock(),
        data={'_power_cost_periods': {key: power_cost_period(key, now)}},
    )
    assert Device._filter_power_cost_statistics(device, {key: 14.0}, now) == device.props
    device.log.warning.assert_not_called()


@pytest.mark.parametrize('value,previous,decreased', [
    (1.64, 1.6400000000000001, False),
    (14.0, 14.000000000000002, False),
    (0, 1e-15, True),
    (1522893, 1523000, True),
    (16.8, 17.5, True),
])
def test_decrease_tolerance_is_only_arithmetic_roundoff(value, previous, decreased):
    assert power_cost_decreased(value, previous) is decreased


def test_legacy_precision_does_not_leak_across_periods():
    key = 'power_cost_today'
    now = datetime.now().astimezone()
    device = SimpleNamespace(
        props={key: 1523000}, log=Mock(),
        data={'_power_cost_periods': {key: power_cost_period(key, now - timedelta(days=1))},
              '_power_cost_restore_scales': {key: 0.000001}},
    )
    assert Device._filter_power_cost_statistics(device, {key: 0}, now) == {key: 0}
    assert key not in device.data['_power_cost_restore_scales']


@pytest.mark.parametrize('value', [None, '', 'bad', float('nan'), float('inf'), -1, True])
def test_invalid_cloud_statistics_never_replace_old_value(value):
    device = SimpleNamespace(props={'power_cost_today': 17.5}, data={}, log=Mock())
    now = datetime.now().astimezone()
    assert Device._filter_power_cost_statistics(device, {'power_cost_today': value, 'unrelated': 1}, now) == {'unrelated': 1}
    assert device.props['power_cost_today'] == 17.5


def test_independent_periods_accept_only_matching_resets():
    now = datetime.now().astimezone()
    device = SimpleNamespace(
        props={'power_cost_today': 17.5, 'power_cost_today_2': 5, 'power_cost_month': 320},
        data={'_power_cost_periods': {
            'power_cost_today': now.strftime('%Y-%m-%d'),
            'power_cost_today_2': (now - timedelta(days=1)).strftime('%Y-%m-%d'),
            'power_cost_month': now.strftime('%Y-%m'),
        }}, log=Mock(),
    )
    attrs = {'power_cost_today': 16.8, 'power_cost_today_2': 0.15, 'power_cost_month': 319}
    assert Device._filter_power_cost_statistics(device, attrs, now) == {'power_cost_today_2': 0.15}
    assert attrs['power_cost_today'] == 16.8


def cloud_device(hass, responses, model='test.plug'):
    entry = SimpleNamespace(hass=hass, id='test-entry', cloud=None,
                            get_config=lambda key=None, default=None: default)
    device = Device(DeviceInfo({'did': 'test-device', 'model': model,
                                'mac': 'aa:bb:cc:dd:ee:ff'}), entry)
    device.cloud = SimpleNamespace(async_request_api=AsyncMock(side_effect=responses))
    device.dispatch = Mock()
    return device


def energy_command(key):
    return {'key': key, 'template': 'micloud_statistics_power_cost'}


def daily_record(value, days=0):
    now = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return {'time': int((now + timedelta(days=days)).timestamp()), 'value': value}


def test_record_parser_preserves_dates_and_does_not_mutate_response():
    records = [{'time': 123, 'value': 'bad'}, None, {'time': 456, 'value': '[0]'}]
    assert parse_power_cost_records(records) == [
        {'time': 123, 'value': []}, {}, {'time': 456, 'value': [0]},
    ]
    assert records[0]['value'] == 'bad'
    assert records[2]['value'] == '[0]'


@pytest.mark.parametrize('reverse', [False, True])
async def test_exact_duplicate_daily_records_are_counted_once(hass, reverse):
    records = [daily_record('[4]', -1), daily_record('[1]'), daily_record('[4]', -1)]
    if reverse:
        records.reverse()
    device = cloud_device(hass, [{'code': 0, 'result': records}])
    assert await device.update_cloud_statistics([energy_command('3.1')]) == {
        'power_cost_today': 1, 'power_cost_month': 5,
    }
    assert records[0]['value'].startswith('[')


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('same_timestamp', [False, True])
async def test_ambiguous_today_never_uses_order_or_maximum(hass, reverse, same_timestamp):
    first = daily_record('[2]')
    second = daily_record('[3]')
    if not same_timestamp:
        second['time'] += 60
    records = [first, second]
    if reverse:
        records.reverse()
    device = cloud_device(hass, [{'code': 0, 'result': records}])
    device.props.update(power_cost_today=1, power_cost_month=4)
    assert await device.update_cloud_statistics([energy_command('3.1')]) == {}
    assert device.props == {'power_cost_today': 1, 'power_cost_month': 4}
    device.dispatch.assert_not_called()


async def test_ambiguous_history_keeps_valid_today(hass):
    records = [daily_record('[2]', -1), daily_record('[3]', -1), daily_record('[1]')]
    device = cloud_device(hass, [{'code': 0, 'result': records}])
    assert await device.update_cloud_statistics([energy_command('3.1')]) == {'power_cost_today': 1}


async def test_missing_observed_day_blocks_even_an_increasing_partial_sum(hass):
    complete = [daily_record('[4]', -1), daily_record('[1]')]
    partial = [daily_record('[8]')]
    recovered = [daily_record('[4]', -1), daily_record('[9]')]
    device = cloud_device(hass, [
        {'code': 0, 'result': records} for records in (complete, partial, recovered)
    ])
    command = energy_command('3.1')
    assert (await device.update_cloud_statistics([command]))['power_cost_month'] == 5
    assert await device.update_cloud_statistics([command]) == {'power_cost_today': 8}
    assert device.props['power_cost_month'] == 5
    assert (await device.update_cloud_statistics([command]))['power_cost_month'] == 13
    assert next(iter(device.data['_power_cost_coverage'].values()))['reason'] is None
    assert device.cloud.async_request_api.await_count == 3


async def test_sparse_first_observation_does_not_invent_missing_days(hass):
    device = cloud_device(hass, [{'code': 0, 'result': [daily_record('[0]')]}])
    assert await device.update_cloud_statistics([energy_command('3.1')]) == {
        'power_cost_today': 0, 'power_cost_month': 0,
    }
    state = next(iter(device.data['_power_cost_coverage'].values()))
    assert state['dates'] == {dt_util.now().date()}
    assert state['reason'] is None


@pytest.fixture
def issue_3060_time(fixed_energy_time, freezer):
    freezer.move_to('2026-11-14T12:00:00+00:00')


@pytest.mark.parametrize('key', ['3.1', '11.1'])
@pytest.mark.parametrize('missing_today', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
async def test_reported_sparse_history_recovers_without_a_false_zero(
    hass, issue_3060_time, caplog, key, missing_today, reverse,
):
    """Issue #3060 date layout, with synthetic values instead of usage data."""
    offsets = (list(range(-1, -21, -1)) + list(range(-28, -32, -1))
               if missing_today else list(range(0, -31, -1)))
    records = [daily_record('[1]', day) for day in offsets]
    if reverse:
        records.reverse()
    today = daily_record('[3]')
    recovery = [record for record in records if record['time'] != today['time']]
    recovery.append(today)
    device = cloud_device(hass, [
        {'code': 0, 'result': records}, {'code': 0, 'result': recovery},
    ])
    caplog.set_level('DEBUG', logger=device.log.name)
    command = energy_command(key)
    attrs = await device.update_cloud_statistics([command])
    assert len(records) == (24 if missing_today else 31)
    assert attrs['power_cost_month'] == (13 if missing_today else 14)
    assert ('power_cost_today' not in attrs if missing_today else attrs['power_cost_today'] == 1)
    assert next(iter(device.data['_power_cost_coverage'].values()))['reason'] is None
    assert any('No valid power statistics for current day' in record.message
               for record in caplog.records) is missing_today
    assert await device.update_cloud_statistics([command]) == {
        'power_cost_today': 3, 'power_cost_month': 16,
    }
    assert device.cloud.async_request_api.await_count == 2
    assert all(isinstance(record['value'], str) for record in records)


async def test_missing_today_keeps_same_day_baseline_until_a_valid_observation(hass):
    device = cloud_device(hass, [
        {'code': 0, 'result': [daily_record('[4]', -1), daily_record('[1]')]},
        {'code': 0, 'result': [daily_record('[4]', -1)]},
        {'code': 0, 'result': [daily_record('[4]', -1), daily_record('[2]')]},
    ])
    command = energy_command('3.1')
    assert await device.update_cloud_statistics([command]) == {
        'power_cost_today': 1, 'power_cost_month': 5,
    }
    device.dispatch.reset_mock()
    assert await device.update_cloud_statistics([command]) == {}
    assert device.props == {'power_cost_today': 1, 'power_cost_month': 5}
    device.dispatch.assert_not_called()
    assert next(iter(device.data['_power_cost_coverage'].values()))['reason'] == 'missing_records'
    assert await device.update_cloud_statistics([command]) == {
        'power_cost_today': 2, 'power_cost_month': 6,
    }


async def test_missing_today_platform_recovers_without_recreating_entities(hass, make_device):
    spec = MiotSpec(hass, {
        'type': 'urn:miot-spec-v2:device:outlet:0000A002:test-energy:1', 'services': [],
    })
    device = make_device(spec, model='test.energy', customizes={
        'sensor_attributes': 'power_cost_today,power_cost_month',
        'unit_of_measurement': 'kWh', 'device_class': 'energy',
        'state_class': 'total_increasing', 'value_ratio': 0.01,
    })
    device.available = True
    device.cloud = SimpleNamespace(async_request_api=AsyncMock(side_effect=[
        {'code': 0, 'result': [daily_record('[4]', -1)]},
        {'code': 0, 'result': [daily_record('[4]', -1), daily_record('[3]')]},
    ]))
    daily = SensorEntity(device, device.find_converter('sensor.power_cost_today'))
    monthly = SensorEntity(device, device.find_converter('sensor.power_cost_month'))
    identities = (daily.unique_id, monthly.unique_id)
    assert await async_setup_component(hass, 'sensor', {})
    component = hass.data['sensor']
    await component.async_add_entities([daily, monthly])
    try:
        await device.update_cloud_statistics([energy_command('3.1')])
        await hass.async_block_till_done()
        assert hass.states.get(daily.entity_id).state == 'unavailable'
        assert hass.states.get(monthly.entity_id).state == '0.04'
        await device.update_cloud_statistics([energy_command('3.1')])
        await hass.async_block_till_done()
        assert hass.states.get(daily.entity_id).state == '0.03'
        assert hass.states.get(monthly.entity_id).state == '0.07'
        assert (daily.unique_id, monthly.unique_id) == identities
        assert device.available
    finally:
        await component.async_remove_entity(daily.entity_id)
        await component.async_remove_entity(monthly.entity_id)
    assert daily.on_device_update not in device.listeners
    assert monthly.on_device_update not in device.listeners


@pytest.mark.parametrize('zone', ['Asia/Shanghai', 'America/New_York'])
@pytest.mark.parametrize('instant', ['2026-03-08T03:05:00', '2026-11-01T01:30:00'])
def test_coverage_uses_local_dates_and_ignores_other_periods(zone, instant):
    now = datetime.fromisoformat(instant).replace(tzinfo=ZoneInfo(zone))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    records = parse_power_cost_records([
        {'time': int(midnight.timestamp()), 'value': '[0]'},
        {'time': int((midnight + timedelta(days=1)).timestamp()), 'value': '[999]'},
        {'time': 1, 'value': '[999]'},
        {'time': 'invalid', 'value': '[999]'},
        {'time': int(midnight.timestamp()), 'value': '[null]'},
    ])
    assert power_cost_record_dates(records, now) == ({now.date()}, set())


@pytest.fixture
def energy_zone(request, fixed_energy_time):
    original = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo(getattr(request, 'param', 'Europe/Sofia')))
    try:
        yield
    finally:
        dt_util.set_default_time_zone(original)


@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('instant, early_next_day', [
    ('2026-12-15T09:43:00+02:00', False),
    ('2026-12-15T21:30:00+02:00', True),
])
async def test_v2eur_cloud_day_labels(hass, freezer, energy_zone, instant, early_next_day, mixed):
    """#3060: cloud midnight +08 labels a local day, not an instant in Sofia."""
    freezer.move_to(instant)
    records = [
        {'time': 1797264000, 'value': '[30]'},  # Dec 15
        {'time': 1797177600, 'value': '[20]'},  # Dec 14
        {'time': 1796054400, 'value': '[10]'},  # Dec 1
    ]
    if early_next_day:
        records.insert(0, {'time': 1797350400, 'value': '[40]'})
    if mixed:
        # A November timestamp off by one minute must not reassign December.
        records.insert(0, {'time': 1795968060, 'value': '[99]'})
    device = cloud_device(hass, [{'code': 0, 'result': records}], model='cuco.plug.v2eur')
    attrs = await device.update_cloud_statistics()
    assert attrs == {'power_cost_today': 30, 'power_cost_month': 60}
    coverage = device.data['_power_cost_coverage'][('stat_day_v3', '11.1', 32, 31)]
    assert coverage['dates'] == {datetime(2026, 12, d).date() for d in (1, 14, 15)}
    device.cloud.async_request_api.assert_awaited_once()
    assert records[-1] == {'time': 1796054400, 'value': '[10]'}


@pytest.mark.parametrize('stamp, expected', [
    (1797199200, {'power_cost_today': 30, 'power_cost_month': 60}),  # Dec 14 local midnight
    (1797285600, {}),  # Dec 15 local midnight: same day, distinct raw timestamp
    (1796313660, {'power_cost_today': 30}),  # Neither midnight: withhold the month
    (1796054460, {'power_cost_today': 30}),  # Dec 1 at 00:01 UTC+8, still November locally
])
async def test_v2eur_mixed_records(hass, freezer, energy_zone, stamp, expected):
    freezer.move_to('2026-12-15T09:43:00+02:00')
    label = {'time': 1797264000, 'value': '[30]'}
    other = {'time': stamp, 'value': '[30]'}
    device = cloud_device(hass, [{'result': [label, other, label]}], model='cuco.plug.v2eur')
    assert await device.update_cloud_statistics() == expected
    assert label == {'time': 1797264000, 'value': '[30]'}


@pytest.mark.parametrize('energy_zone, instant, stamp', [
    ('Europe/Sofia', '2026-12-01T00:01:00+02:00', 1796054400),
    ('Europe/Sofia', '2026-03-29T04:15:00+03:00', 1774713600),
    ('Europe/Sofia', '2026-10-25T03:15:00+02:00', 1792857600),
    ('Asia/Shanghai', '2026-12-15T09:43:00+08:00', 1797264000),
    ('Asia/Tokyo', '2026-12-15T00:10:00+09:00', 1797260400),  # Actual local midnight
], indirect=['energy_zone'])
async def test_v2eur_midnight_and_dst(hass, freezer, energy_zone, instant, stamp):
    freezer.move_to(instant)
    record = {'time': stamp, 'value': '[0]'}
    device = cloud_device(hass, [{'result': [record, record]}], model='cuco.plug.v2eur')
    assert await device.update_cloud_statistics() == {'power_cost_today': 0, 'power_cost_month': 0}


@pytest.mark.parametrize('model, kind', [
    ('test.plug', 'stat_day_v3'),
    ('cuco.plug.v2eur', 'stat_day'),
    ('cuco.plug.v2eur', 'total_day'),
])
async def test_other_statistics_keep_local_timestamps(hass, freezer, energy_zone, model, kind):
    freezer.move_to('2026-12-15T09:43:00+02:00')
    device = cloud_device(hass, [{'result': [{'time': 1797264000, 'value': '[3]'}]}], model)
    command = {**energy_command('11.1'), 'type': kind}
    assert await device.update_cloud_statistics([command]) == {'power_cost_month': 3}


async def test_daily_keys_share_the_post_request_calendar(hass, freezer, energy_zone):
    freezer.move_to('2026-12-31T23:59:59+02:00')

    async def request(api, params):
        if params['key'] == '11.1':
            return {'result': [{'time': 1798646400, 'value': '[30]'}]}
        freezer.move_to('2027-01-01T00:00:01+02:00')
        return {'result': [{'time': 1798732800, 'value': '[2]'}]}

    device = cloud_device(hass, request, model='cuco.plug.v2eur')
    attrs = await device.update_cloud_statistics([energy_command('11.1'), energy_command('3.1')])
    assert attrs == {'power_cost_today_2': 2, 'power_cost_month_2': 2}
    assert 'power_cost_today' not in device.props


async def test_daily_coverage_is_independent_between_statistics_keys(hass):
    device = cloud_device(hass, [
        {'code': 0, 'result': [daily_record('[4]', -1)]},
        {'code': 0, 'result': [daily_record('[1]')]},
        {'code': 0, 'result': [daily_record('[2]')]},
        {'code': 0, 'result': [daily_record('[3]')]},
    ])
    commands = [energy_command('3.1'), energy_command('11.1')]
    await device.update_cloud_statistics(commands)
    attrs = await device.update_cloud_statistics(commands)
    assert attrs == {'power_cost_today': 2, 'power_cost_today_2': 3, 'power_cost_month_2': 3}
    assert device.props['power_cost_month'] == 4


async def test_coverage_survives_empty_responses_and_resets_only_at_new_month(hass, freezer):
    freezer.move_to('2026-09-29T12:00:00+00:00')
    first = daily_record('[4]')
    device = cloud_device(hass, [
        {'code': 0, 'result': [first]}, {'code': 0, 'result': []},
        {'code': 0, 'result': []}, {'code': 0, 'result': []},
    ])
    command = energy_command('3.1')
    await device.update_cloud_statistics([command])
    assert await device.update_cloud_statistics([command]) == {}
    freezer.move_to('2026-09-30T12:00:00+00:00')
    assert await device.update_cloud_statistics([command]) == {}
    state = next(iter(device.data['_power_cost_coverage'].values()))
    assert state['dates'] == {datetime.fromtimestamp(first['time'], dt_util.now().tzinfo).date()}
    freezer.move_to('2026-10-01T12:00:00+00:00')
    assert await device.update_cloud_statistics([command]) == {}
    state = next(iter(device.data['_power_cost_coverage'].values()))
    assert state == {'period': '2026-10', 'dates': set(), 'reason': None}
    assert device.props['power_cost_month'] == 4


def test_decrease_warnings_are_throttled_until_recovery():
    key = 'power_cost_month'
    now = datetime.now().astimezone()
    device = SimpleNamespace(props={key: 40}, data={
        '_power_cost_periods': {key: power_cost_period(key, now)},
    }, log=Mock())
    for value in (30, 31, 32):
        assert Device._filter_power_cost_statistics(device, {key: value}, now) == {}
    assert device.log.warning.call_count == 1
    assert device.log.debug.call_count == 2
    assert Device._filter_power_cost_statistics(device, {key: 40}, now) == {key: 40}
    assert Device._filter_power_cost_statistics(device, {key: 39}, now) == {}
    assert device.log.warning.call_count == 2


@pytest.mark.parametrize('response', [None, {}, [], {'code': 1, 'result': []},
                                     {'code': -1, 'result': []}, {'result': {}}, {'result': []}])
async def test_bad_or_empty_responses_keep_existing_values(hass, response):
    device = cloud_device(hass, [response])
    device.props.update(power_cost_today=17.5, power_cost_month=320)
    device.available = False
    assert await device.update_cloud_statistics([energy_command('3.1')]) == {}
    assert device.props == {'power_cost_today': 17.5, 'power_cost_month': 320}
    assert device.available is False
    device.dispatch.assert_not_called()


@pytest.mark.parametrize('value', ['not-json', '', '[]', '[null]', '[true]',
                                  '["bad"]', '[NaN]', '[Infinity]', '[-1]', '{}'])
def test_bad_record_does_not_invalidate_other_daily_value(hass, value):
    result = template('micloud_statistics_power_cost', hass).async_render({
        'result': parse_power_cost_records([daily_record(value), daily_record('[1.2]')]),
    })
    assert result == {'power_cost_today': 1.2, 'power_cost_month': None}


async def test_failed_first_command_keeps_second_command_suffix(hass):
    device = cloud_device(hass, [TimeoutError(), {'code': 0, 'result': [daily_record('[2]')]}])
    attrs = await device.update_cloud_statistics([energy_command('3.1'), energy_command('11.1')])
    assert attrs == {'power_cost_today_2': 2, 'power_cost_month_2': 2}
    assert device.props == attrs
    assert device.cloud.async_request_api.await_count == 2


def test_missing_today_is_not_zero_and_future_day_is_excluded(hass):
    result = template('micloud_statistics_power_cost', hass).async_render({
        'result': parse_power_cost_records([daily_record('[4]', -1), daily_record('[999]', 1)]),
    })
    assert result['power_cost_today'] is None
    assert result['power_cost_month'] == 4


@pytest.mark.parametrize('key', ['power_cost_today', 'power_cost_month'])
@pytest.mark.parametrize('new_value', [0, 0.15, 1.2])
def test_period_change_accepts_nonzero_first_sample(key, new_value):
    now = datetime.now().astimezone()
    device = SimpleNamespace(props={key: 450}, data={'_power_cost_periods': {key: 'previous'}}, log=Mock())
    assert Device._filter_power_cost_statistics(device, {key: new_value}, now) == {key: new_value}


@pytest.mark.parametrize('zone', ['Asia/Shanghai', 'America/New_York'])
@pytest.mark.parametrize('instant', ['2026-01-01T00:00:00', '2028-02-29T12:00:00', '2026-03-08T03:05:00', '2026-11-01T01:30:00'])
def test_daily_template_uses_local_calendar_boundaries(hass, freezer, zone, instant):
    original_zone = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo(zone))
    now = datetime.fromisoformat(instant).replace(tzinfo=ZoneInfo(zone))
    freezer.move_to(now)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        result = template('micloud_statistics_power_cost', hass).async_render({
            'result': parse_power_cost_records([{'time': int(midnight.timestamp()), 'value': '[0]'}]),
        })
        assert result == {'power_cost_today': 0, 'power_cost_month': 0}
    finally:
        dt_util.set_default_time_zone(original_zone)


@pytest.mark.parametrize('key', ['power_cost_today', 'power_cost_month'])
@pytest.mark.parametrize('legacy', [True, False])
async def test_actual_platform_restore_update_and_unload(hass, make_device, freezer, key, legacy):
    freezer.move_to(datetime(2026, 9, 29, 23, 59, tzinfo=local_zone(hass)))
    spec = MiotSpec(hass, {
        'type': 'urn:miot-spec-v2:device:outlet:0000A002:test-energy:1',
        'services': [],
    })
    device = make_device(spec, model='test.energy', customizes={
        'unit_of_measurement': 'kWh', 'device_class': 'energy',
        'state_class': 'total_increasing', 'value_ratio': 0.01,
        'sensor_attributes': key,
    })
    device.available = True
    sensor = SensorEntity(device, device.find_converter(f'sensor.{key}'))
    now = datetime.now(local_zone(hass))
    extra = {sensor.attr: 17.5} if legacy else {
        'native_value': 17.5, 'native_unit_of_measurement': 'kWh',
        'power_cost_period': power_cost_period(sensor.attr, now),
    }
    mock_restore_cache_with_extra_data(hass, [(State(
        sensor.entity_id, '17500', {'unit_of_measurement': 'Wh'}, last_changed=now,
    ), extra)])
    assert await async_setup_component(hass, 'sensor', {})
    component = hass.data['sensor']
    await component.async_add_entities([sensor])
    await hass.async_block_till_done()
    assert sensor.native_value == 17.5
    assert hass.states.get(sensor.entity_id).state == '17.5'
    assert device.props[key] == 1750
    assert device._filter_power_cost_statistics({key: 0}, now) == {}
    attrs = device._filter_power_cost_statistics({key: 1780}, now)
    device.props.update(attrs)
    device.dispatch(device.decode_attrs(attrs))
    await hass.async_block_till_done()
    assert sensor.native_value == 17.8
    # An ordinary midnight resets only the day; month-end resets both.
    for instant in (datetime(2026, 9, 30), datetime(2026, 10, 1)):
        freezer.move_to(instant.replace(tzinfo=local_zone(hass)))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        expected = 17.8 if key == 'power_cost_month' and instant.month == 9 else 0
        assert sensor.native_value == expected
        assert device.props[key] == pytest.approx(expected / 0.01)
        assert device.data['_power_cost_periods'][key] == power_cost_period(sensor.attr, dt_util.now())
    await component.async_remove_entity(sensor.entity_id)
    await hass.async_block_till_done()
    # HA retains a registry placeholder; the active entity and listener are gone.
    assert hass.states.get(sensor.entity_id).state == 'unavailable'
    assert sensor not in component.entities
    assert sensor.on_device_update not in device.listeners
    period = device.data['_power_cost_periods'][key]
    freezer.move_to(datetime(2026, 11, 1, tzinfo=local_zone(hass)))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert device.data['_power_cost_periods'][key] == period
