"""Support for Xiaomi vacuums."""
import asyncio
import json
import logging
from datetime import timedelta
from math import isfinite
from time import monotonic

from homeassistant.components.vacuum import (  # noqa: F401
    DOMAIN as ENTITY_DOMAIN,
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,  # v2022.5
)
try:
    from homeassistant.components.vacuum import Segment
except ImportError:  # HA < 2026.3
    Segment = None
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.time import TimeEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template

from . import (
    DOMAIN,
    CONF_MODEL,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    MiotEntity,
    MIOT_LOCAL_MODELS,
    BaseSubEntity,
    async_setup_config_entry,
    bind_services_to_entries,
)
from .core.utils import DeviceException
from .core.miot_spec import (
    MiotSpec,
    MiotService,
)
from .core.vacuum_zones import (
    ZONE_TYPE_NO_SWEEP_AND_MOP,
    ZONE_TYPE_LABELS,
    LABEL_TO_ZONE_TYPE,
    build_zone_lists,
    remove_zone_lists,
    zone_write_payloads,
    describe_zones,
    parse_zone_property_values,
)
from .core.vacuum_maps import (
    MAX_SAVED_MAPS,
    parse_map_management,
    parse_backup_map_list,
    map_label,
    saved_maps,
    find_current_map,
    find_backup_for_map,
    set_map_name_payload,
)
from .core.vacuum_schedule import (
    decode_schedule,
    schedule_enabled,
    set_schedule_enabled,
    schedule_time,
    set_schedule_time,
    schedule_mode_label,
    set_schedule_mode,
    schedule_day_enabled,
    set_schedule_day,
    unpack_dnd_schedule,
    pack_dnd_schedule,
    SCHEDULE_DAY_BITS,
    SCHEDULE_MODE_LABELS,
)
from .core.vacuum_area_sweep import (
    MAX_AREAS,
    build_area_list,
    describe_areas,
    area_sweep_payload,
)
from .core.converters import FAULT_LABELS, BASE_STATION_MODE_LABELS
from .core.vacuum_map import VacuumMapClient, VacuumMapError, vacuum_map_cloud_scope

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'
SCAN_INTERVAL = timedelta(seconds=60)

SERVICE_TO_METHOD = {}

_WORKING = {VacuumActivity.CLEANING, VacuumActivity.RETURNING}
_CLEAN_AREA_FEATURE = getattr(VacuumEntityFeature, 'CLEAN_AREA', None)
_MAP_FETCH_SKIPPED = object()


class _VacuumMapSource:
    """Share a single download and retry schedule across a device's vacuum entities."""

    def __init__(self, hass):
        self.client = VacuumMapClient(hass)
        self.users = 0
        self.task = None
        self.key = None
        self.generation = 0
        self.retry_at = 0
        self.rate_limit_until = 0
        self.failures = 0

    def clear(self):
        self.client.clear()
        if self.task and not self.task.done():
            self.task.cancel()
        self.generation += 1
        self.retry_at = 0
        self.failures = 0

    def release(self, task):
        if self.task is task:
            self.task = None

    async def fetch(self, cloud, name, retry_interval):
        try:
            result = await self.client.async_fetch(cloud, name)
        except VacuumMapError as exc:
            self.failures += 1
            delay = min(300, retry_interval * 2 ** min(self.failures, 8))
            now = monotonic()
            self.retry_at = now + delay
            if exc.retry_after is not None:
                self.rate_limit_until = now + exc.retry_after
            _LOGGER.debug('Vacuum map refresh failed: %s', exc)
            return None
        self.failures = 0
        self.retry_at = 0
        return result


async def async_setup_entry(hass, config_entry, async_add_entities):
    HassEntry.init(hass, config_entry).new_adder(ENTITY_DOMAIN, async_add_entities)
    await async_setup_config_entry(hass, config_entry, async_setup_platform, async_add_entities, ENTITY_DOMAIN)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    hass.data.setdefault(DATA_KEY, {})
    hass.data[DOMAIN]['add_entities'][ENTITY_DOMAIN] = async_add_entities
    config['hass'] = hass
    model = str(config.get(CONF_MODEL) or '')
    spec = hass.data[DOMAIN]['miot_specs'].get(model)
    entities = []
    if isinstance(spec, MiotSpec):
        for srv in spec.get_services(ENTITY_DOMAIN, 'mopping_machine'):
            if not srv.get_property('status'):
                continue
            if model in MIOT_LOCAL_MODELS:
                entities.append(MiotVacuumEntity(config, srv))
            elif 'roborock.' in model or 'rockrobo.' in model:
                entities.append(MiotRoborockVacuumEntity(config, srv))
            elif 'viomi.' in model:
                entities.append(MiotViomiVacuumEntity(config, srv))
            elif srv.get_property('room_information') and srv.get_action('start_vacuum_room_sweep'):
                # Detected by capability (this exact room-sweep property/
                # action pair), not a hardcoded model check - covers
                # xiaomi.vacuum.ov42gl (H50 Pro) and any other model sharing
                # the same spec shape.
                entities.append(MiotOv42glVacuumEntity(config, srv))
            else:
                entities.append(MiotVacuumEntity(config, srv))
    for entity in entities:
        hass.data[DOMAIN]['entities'][entity.unique_id] = entity
    async_add_entities(entities, update_before_add=True)
    bind_services_to_entries(hass, SERVICE_TO_METHOD)


class MiotVacuumEntity(MiotEntity, StateVacuumEntity):
    _entity_domain = ENTITY_DOMAIN
    _attr_activity = None
    _map_source = None
    _map_data = None
    _map_data_key = None
    _map_epoch = 0
    _map_auto_epoch = 0
    _map_auto_waiter = None
    _map_tick_task = None
    _map_output = None
    _room_source = None
    _room_property = None
    _room_action = None
    _room_action_params = None
    _rooms_template = None
    _room_clean_action = None
    _room_clean_param_items = None
    _room_segments_cache = None
    _room_segments_key = None

    def __init__(self, config: dict, miot_service: MiotService):
        super().__init__(miot_service, config=config, logger=_LOGGER)

        self._prop_power = miot_service.get_property('on', 'power')
        self._prop_status = miot_service.get_property('status')
        self._act_start = miot_service.get_action('start_sweep', 'start_mop')
        self._act_pause = miot_service.get_action('pause_sweeping', 'pause')
        self._act_stop = miot_service.get_action('stop_sweeping')
        self._act_locate = miot_service.get_action('find_device', 'position')
        self._prop_mode = miot_service.get_property('mode', 'clean_mode')
        self._prop_fan = self._prop_mode
        for srv in [*miot_service.spec.get_services('sweep', 'clean'), miot_service]:
            if prop := srv.get_property('fan_level', 'speed_level', 'suction_state', 'fan_mode', 'mode'):
                self._prop_fan = prop
                break
        self._prop_battery = miot_service.get_property('battery_level')
        self._srv_battery = miot_service.spec.get_service('battery')
        if self._srv_battery:
            self._prop_battery = self._srv_battery.get_property('battery_level')
        self._srv_audio = miot_service.spec.get_service('audio', 'voice')
        if self._srv_audio and not self._act_locate:
            self._act_locate = self._srv_audio.get_action('find_device', 'position')
        self._act_charge = None
        for srv in [*miot_service.spec.get_services('battery', 'go_charging'), miot_service]:
            act = srv.get_action('start_charge', 'start_charging')
            if act:
                self._act_charge = act
                break

        if self._prop_power:
            self._supported_features |= VacuumEntityFeature.TURN_ON
            self._supported_features |= VacuumEntityFeature.TURN_OFF
        if self._act_start:
            self._supported_features |= VacuumEntityFeature.START
        if self._act_pause:
            self._supported_features |= VacuumEntityFeature.PAUSE
        if self._act_stop:
            self._supported_features |= VacuumEntityFeature.STOP
        if self._act_charge:
            self._supported_features |= VacuumEntityFeature.RETURN_HOME
        if self._prop_fan:
            self._supported_features |= VacuumEntityFeature.FAN_SPEED
        if self._prop_status:
            self._supported_features |= VacuumEntityFeature.STATUS
            self._supported_features |= VacuumEntityFeature.STATE
        if self._act_locate:
            self._supported_features |= VacuumEntityFeature.LOCATE
        self._supported_features |= VacuumEntityFeature.SEND_COMMAND
        self._setup_vacuum_rooms()

    def _find_spec_property(self, name: str):
        spec = getattr(self._miot_service, 'spec', None)
        if not name or not self._miot_service:
            return None
        candidates = (name, name.replace('-', '_'), name.replace('_', '-'))
        if prop := self._miot_service.get_property(*candidates):
            return prop
        if spec:
            for srv in spec.services.values():
                if prop := srv.get_property(*candidates):
                    return prop
        return None

    def _find_spec_action(self, name: str):
        spec = getattr(self._miot_service, 'spec', None)
        if not name or not self._miot_service:
            return None
        candidates = (name, name.replace('-', '_'), name.replace('_', '-'))
        if act := self._miot_service.get_action(*candidates):
            return act
        if spec:
            for srv in spec.services.values():
                if act := srv.get_action(*candidates):
                    return act
        return None

    @staticmethod
    def _parse_action_spec(value):
        if isinstance(value, str):
            name = value.strip()
            return (name, None) if name else (None, None)
        if isinstance(value, (list, tuple)) and value:
            first = value[0]
            if isinstance(first, str) and first.strip():
                return first.strip(), list(value[1:])
        return None, None

    def _setup_vacuum_rooms(self):
        room_prop = self.custom_config('vacuum_room_property')
        room_action_name, room_action_params = self._parse_action_spec(self.custom_config('vacuum_room_action'))
        rooms_template = self.custom_config('vacuum_rooms_template')
        clean_action_name, clean_action_params = self._parse_action_spec(self.custom_config('vacuum_room_clean_action'))

        prop_name = room_prop.strip() if isinstance(room_prop, str) and room_prop.strip() else None
        source = None
        if prop_name:
            source = 'property'
        elif room_action_name:
            source = 'action'
        elif (clean_action_name or rooms_template) and self.custom_config('vacuum_map_type') == 'interim_file':
            map_name = self.custom_config('vacuum_map_name')
            if isinstance(map_name, str) and map_name.strip():
                source = 'vacuum_map'

        # Built-in zero-config defaults for the two most common MIoT room schemas.
        if not source and not clean_action_name:
            if self._find_spec_property('room_information'):
                if self._find_spec_action('start_vacuum_room_sweep'):
                    source = 'property'
                    prop_name = 'room_information'
                    clean_action_name = 'start_vacuum_room_sweep'
                elif self._find_spec_action('start_room_sweep'):
                    source = 'property'
                    prop_name = 'room_information'
                    clean_action_name = 'start_room_sweep'
            elif self._find_spec_action('get_map_room_list'):
                if self._find_spec_action('start_room_sweep'):
                    source = 'action'
                    room_action_name = 'get_map_room_list'
                    clean_action_name = 'start_room_sweep'
                elif self._find_spec_action('set_room_clean'):
                    source = 'action'
                    room_action_name = 'get_map_room_list'
                    clean_action_name = 'set_room_clean'

        self._room_source = source
        self._room_property = prop_name
        self._room_action = room_action_name
        self._room_action_params = room_action_params
        self._rooms_template = rooms_template if isinstance(rooms_template, str) and rooms_template.strip() else None
        self._room_clean_action = clean_action_name
        self._room_clean_param_items = clean_action_params

        can_use_room_source = bool(self._room_source)
        if self._room_source == 'vacuum_map':
            can_use_room_source = (
                getattr(self.device, 'cloud', None) is not None
                and not getattr(self.device, 'local_only', False)
            )
        if can_use_room_source and self._room_clean_action and _CLEAN_AREA_FEATURE is not None:
            self._supported_features |= _CLEAN_AREA_FEATURE

    def _render_room_param_items(self, items: list, context: dict, action=None):
        ins = getattr(action, 'ins', None) or []
        srv = getattr(action, 'service', None)
        srv_props = getattr(srv, 'properties', None) if srv else None
        rendered = []
        for idx, item in enumerate(items):
            if isinstance(item, str) and ('{{' in item or '{%' in item):
                in_prop = srv_props.get(ins[idx]) if isinstance(srv_props, dict) and idx < len(ins) else None
                fmt = getattr(in_prop, 'format', None) or None
                if fmt == 'string' or (fmt is None and ('tojson' in item or 'join(' in item)):
                    val = self._render_room_template(item, context, parse_result=False)
                else:
                    val = self._render_room_template(item, context)
                    if fmt is None and isinstance(val, tuple):
                        val = self._render_room_template(item, context, parse_result=False)
                if val is None:
                    return None
                rendered.append(val)
            else:
                rendered.append(item)
        return rendered

    def _render_room_template(self, tpl_str: str, context: dict, *, parse_result: bool = True):
        if not tpl_str or not self.hass:
            return None
        try:
            return Template(tpl_str, self.hass).async_render(context, parse_result=parse_result)
        except TemplateError:
            _LOGGER.debug('Vacuum room template failed')
            return None

    @staticmethod
    def _parse_maybe_json(value):
        if isinstance(value, str):
            text = value.strip()
            if text and text[0] in ('{', '['):
                try:
                    return json.loads(text)
                except (TypeError, ValueError):
                    return value
        return value

    @staticmethod
    def _extract_room_action_output(result):
        out = result.get('out')
        if not isinstance(out, list) or not out:
            return None
        if len(out) == 1:
            return MiotVacuumEntity._parse_maybe_json(out[0])
        return MiotVacuumEntity._parse_maybe_json(out)

    @staticmethod
    def _normalize_room_segments(raw) -> list | None:
        """Return None for invalid room data, distinct from an empty room list."""
        if isinstance(raw, str):
            raw = MiotVacuumEntity._parse_maybe_json(raw)
        if isinstance(raw, dict):
            for key in ('rooms', 'room_list', 'roomList', 'segments'):
                if isinstance(raw.get(key), list):
                    raw = raw[key]
                    break
        if not isinstance(raw, list):
            return None
        if not raw:
            return []
        segments = []
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            rid = item.get('id')
            if rid is None or isinstance(rid, bool):
                continue
            rid_str = str(rid).strip()
            if not rid_str or rid_str in seen:
                continue
            seen.add(rid_str)
            name = item.get('name')
            name_str = str(name).strip() if name is not None and str(name).strip() else f'Room {rid_str}'
            segments.append(Segment(id=rid_str, name=name_str))
        return segments or None

    async def _async_fetch_room_source(self):
        source = self._room_source
        if not source:
            return None
        if source == 'vacuum_map':
            return self._map_data
        if source == 'property' and self._room_property:
            prop_name = self._room_property
            prop = self._find_spec_property(prop_name)
            if not prop:
                return None
            results = await self.async_get_properties(
                {prop.full_name: {'siid': prop.siid, 'piid': prop.iid}},
                update_entity=False,
            )
            value = results.get(prop.full_name)
            if value is None:
                props = getattr(self.device, 'props', None) or {}
                value = props.get(prop.full_name)
                if value is None:
                    value = props.get(prop_name)
            return self._parse_maybe_json(value)
        if source == 'action' and self._room_action:
            act_name = self._room_action
            act = self._find_spec_action(act_name)
            if not act:
                return None
            params = []
            if self._room_action_params:
                props = getattr(self.device, 'props', None) or {}
                attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
                cloud = getattr(self.device, 'cloud', None)
                rendered = self._render_room_param_items(self._room_action_params, {
                    'attrs': attrs,
                    'did': str(getattr(self.device, 'did', '') or ''),
                    'uid': str(getattr(cloud, 'user_id', '') or ''),
                }, action=act)
                if rendered is None:
                    return None
                params = rendered
            try:
                result = await self.async_call_action(act, params)
            except Exception as exc:
                _LOGGER.debug('Vacuum room action %s failed: %s', act_name, exc)
                return None
            if not result or not getattr(result, 'is_success', False):
                return None
            return self._extract_room_action_output(result)
        return None

    async def _async_fetch_vacuum_map_object(self, key):
        source = getattr(self, '_map_source', None)
        if not source or key is None:
            return _MAP_FETCH_SKIPPED
        task = source.task
        if task is not None and not task.done():
            if source.key != key:
                return _MAP_FETCH_SKIPPED
        else:
            if source.key != key:
                if source.key is None or source.key[2:] != key[2:]:
                    source.rate_limit_until = 0
                source.key = key
                source.retry_at = 0
                source.failures = 0
            if monotonic() < max(source.retry_at, source.rate_limit_until):
                return _MAP_FETCH_SKIPPED
            interval = getattr(self, '_map_interval', None)
            retry_interval = interval.total_seconds() if interval else 10
            task = source.task = self.hass.async_create_background_task(source.fetch(
                key[0], key[1], retry_interval,
            ), 'xiaomi_miot vacuum map download')
            task.add_done_callback(source.release)
        generation = source.generation
        try:
            obj = await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled() or asyncio.current_task().cancelling():
                raise
            return _MAP_FETCH_SKIPPED
        if source.generation != generation:
            return _MAP_FETCH_SKIPPED
        return obj

    async def async_get_segments(self):
        """Return rooms exposed by the vacuum for native HA area cleaning."""
        if not self._room_source or Segment is None:
            return []
        if self._room_source == 'vacuum_map':
            key = self._vacuum_map_request() if hasattr(self, '_vacuum_map_request') else None
            if self._room_segments_key != key:
                self._room_segments_cache = None
                self._room_segments_key = key
            if key is None:
                return []
            segments = None
            current_map_data = self._map_data if self._map_data_key == key else None
            if current_map_data is not None:
                data = self._render_room_template(self._rooms_template, {
                    'room_data': current_map_data,
                    'map_data': current_map_data,
                }) if self._rooms_template else current_map_data
                segments = self._normalize_room_segments(data)
            if segments is None:
                raw_map = await self._async_fetch_vacuum_map_object(key)
                if key != self._vacuum_map_request():
                    if self._room_segments_key == key:
                        self._room_segments_cache = None
                        self._room_segments_key = None
                    return []
                if raw_map is not None and raw_map is not _MAP_FETCH_SKIPPED:
                    current_map_data = self._map_data if self._map_data_key == key else None
                    data = self._render_room_template(self._rooms_template, {
                        'room_data': raw_map,
                        'map_data': current_map_data,
                    }) if self._rooms_template else raw_map
                    segments = self._normalize_room_segments(data)
            if segments is not None:
                if key != self._vacuum_map_request():
                    return []
                self._room_segments_cache = list(segments)
                self._room_segments_key = key
                return segments
            return list(self._room_segments_cache or []) if self._room_segments_key == key else []
        raw = await self._async_fetch_room_source()
        segments = None
        if raw is not None:
            data = self._render_room_template(self._rooms_template, {
                'room_data': raw,
                'map_data': self._map_data,
            }) if self._rooms_template else raw
            segments = self._normalize_room_segments(data)
        if segments is not None:
            self._room_segments_cache = list(segments)
            return segments
        return list(self._room_segments_cache or [])

    async def async_clean_segments(self, segment_ids, **kwargs):
        """Clean the specified vacuum segment IDs."""
        ids = [str(sid).strip() for sid in (segment_ids or []) if sid is not None and str(sid).strip()]
        if not ids:
            return
        if not self._room_clean_action:
            raise HomeAssistantError('Room cleaning action is not configured')
        act = self._find_spec_action(self._room_clean_action)
        if not act:
            raise HomeAssistantError(f'Room cleaning action not found: {self._room_clean_action}')
        ctx = {'area_ids': ids, 'segment_ids': ids}
        if self._room_clean_param_items is not None:
            params = self._render_room_param_items(self._room_clean_param_items, ctx, action=act)
            if not isinstance(params, list):
                raise HomeAssistantError('Invalid vacuum_room_clean_action params template result')
        else:
            params = [','.join(ids)]
        result = await self.async_call_action(act, params)
        if not result or not getattr(result, 'is_success', False):
            reason = (getattr(result, 'error', None) or getattr(result, 'spec_error', None)) if result else 'no response'
            raise HomeAssistantError(f'Failed to start room sweep: {reason}')

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if not self._setup_vacuum_map():
            return
        self.async_on_remove(self._remove_vacuum_map)
        if self._map_output is None or not self._map_interval:
            return
        self.async_on_remove(async_track_state_change_event(
            self.hass, [self.entity_id], self._vacuum_map_state_changed,
        ))
        if state := self.hass.states.get(self.entity_id):
            self._sync_vacuum_map_state(state.state)

    def _setup_vacuum_map(self):
        if self.custom_config('vacuum_map_type') != 'interim_file':
            return False
        name = self.custom_config('vacuum_map_name')
        output = self.custom_config('vacuum_map_template')
        has_name = isinstance(name, str) and bool(name.strip())
        has_output = isinstance(output, str) and bool(output.strip())
        if not has_name or (not has_output and self._room_source != 'vacuum_map'):
            _LOGGER.warning('Vacuum map requires both name and output templates')
            return False
        self._map_name = Template(name, self.hass)
        self._map_output = Template(output, self.hass) if has_output else None
        if has_output:
            try:
                value = self.custom_config('vacuum_map_interval', 10)
                if isinstance(value, bool):
                    raise ValueError
                interval = float(value)
                if not isfinite(interval) or interval < 0:
                    raise ValueError
                self._map_interval = timedelta(seconds=interval)
                if interval and self._map_interval < timedelta(seconds=1):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                _LOGGER.warning('Invalid vacuum_map_interval; map refresh disabled')
                if self._room_source != 'vacuum_map':
                    return False
                self._map_interval = timedelta(0)
            if not self._map_interval and self._room_source != 'vacuum_map':
                return False
        else:
            self._map_interval = timedelta(0)
        if not (source := getattr(self.device, '_vacuum_map_source', None)):
            source = self.device._vacuum_map_source = _VacuumMapSource(self.hass)
        self._map_source = source
        source.users += 1
        self._map_stop = None
        self._map_working = False
        return True

    @callback
    def _vacuum_map_state_changed(self, event):
        state = event.data['new_state']
        self._sync_vacuum_map_state(state.state if state is not None else 'unavailable')

    @callback
    def _sync_vacuum_map_state(self, state):
        if self._map_source is None:
            return
        working = state in _WORKING and bool(self._map_interval)
        if working != self._map_working:
            self._map_working = working
            self._map_auto_epoch += 1
            if working:
                self._publish_vacuum_map(None)
                self._map_stop = async_track_time_interval(
                    self.hass, self._vacuum_map_tick, self._map_interval, cancel_on_shutdown=True,
                )
                self._vacuum_map_tick()
            elif self._map_stop:
                self._map_stop()
                self._map_stop = None
        if state == 'unavailable':
            self._map_epoch += 1
            if self._map_source.users == 1:
                self._map_source.clear()
            self._publish_vacuum_map(None)
        elif not working and self._map_data is not None and self._map_data_key != self._vacuum_map_request():
            self._publish_vacuum_map(None)

    @callback
    def _vacuum_map_tick(self, _now=None):
        token = (self._map_epoch, self._map_auto_epoch)
        if self._map_auto_waiter == token:
            return
        self._map_auto_waiter = token
        self._map_tick_task = self.hass.async_create_background_task(
            self._async_vacuum_map_tick(token), 'xiaomi_miot vacuum map tick',
        )

    async def _async_vacuum_map_tick(self, token):
        try:
            if token == (self._map_epoch, self._map_auto_epoch):
                await self._async_refresh_vacuum_map()
        finally:
            if self._map_auto_waiter == token:
                self._map_auto_waiter = None

    @callback
    def _remove_vacuum_map(self):
        if self._map_stop:
            self._map_stop()
            self._map_stop = None
        if self._map_tick_task and not self._map_tick_task.done():
            self._map_tick_task.cancel()
        self._map_tick_task = None
        source = self._map_source
        self._map_source = None
        self._map_epoch += 1
        self._map_data = None
        self._map_data_key = None
        source.users -= 1
        if not source.users:
            source.clear()
            self.device._vacuum_map_source = None

    def _vacuum_map_request(self):
        cloud = self.device.cloud
        if cloud is None or self.device.local_only:
            return None
        props = self.device.props
        attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
        try:
            name = self._map_name.async_render({
                'attrs': attrs, 'uid': str(cloud.user_id or ''), 'did': str(self.device.did or ''),
            }, parse_result=False).strip()
        except TemplateError:
            _LOGGER.debug('Vacuum map name template failed')
            return None
        return (cloud, name, *vacuum_map_cloud_scope(cloud)) if name else None

    async def _async_refresh_vacuum_map(self):
        source = self._map_source
        if not source or not self.available or not self._map_working:
            return
        epoch, auto_epoch = self._map_epoch, self._map_auto_epoch

        def can_publish():
            state = self.hass.states.get(self.entity_id)
            working = self._map_working if state is None else state.state in _WORKING
            return (self._map_source is source and self.available and working
                    and self._map_epoch == epoch and self._map_auto_epoch == auto_epoch)

        key = self._vacuum_map_request()
        if self._map_data_key != key:
            self._publish_vacuum_map(None)
        if key is None:
            return
        obj = await self._async_fetch_vacuum_map_object(key)
        if obj is _MAP_FETCH_SKIPPED or not can_publish():
            return
        result = None
        if obj is not None and key == self._vacuum_map_request():
            try:
                data = self._map_output.async_render({'map_obj': obj})
                if isinstance(data, dict) and data:
                    result = data
            except TemplateError:
                _LOGGER.debug('Vacuum map output template failed')
        self._publish_vacuum_map(result, key)

    @callback
    def _publish_vacuum_map(self, data, key=None):
        self._map_data_key = key if data is not None else None
        if self._map_data != data:
            self._map_data = data
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self):
        attrs = super().extra_state_attributes
        if self._map_data is not None:
            return self.filter_state_attributes({**attrs, 'map_data': self._map_data})
        return attrs

    async def async_update(self):
        await super().async_update()
        if not self._available:
            return
        if self._prop_status:
            self._prop_status.description_to_dict(self._state_attrs)
            val = self._prop_status.from_device(self.device)
            if val is None:
                pass
            elif val in self._prop_status.list_search(
                'Cleaning', 'Sweeping', 'Mopping', 'Sweeping And Mopping', 'Sweeping and Mopping',
                'Washing', 'Go Washing',
                'Part Sweeping', 'Zone Sweeping', 'Select Sweeping', 'Spot Sweeping', 'Goto Target',
                'Starting', 'Working', 'Busy', 'DustCollecting'
            ):
                self._attr_activity = VacuumActivity.CLEANING
            elif val in self._prop_status.list_search('Idle', 'Sleep'):
                self._attr_activity = VacuumActivity.IDLE
            elif val in self._prop_status.list_search(
                'Charging', 'Charging Completed', 'Fullcharge', 'Charge Done', 'Charged', 'Drying',
                'MultiTaskStationWorking', 'StationWorking', 'MultiTaskRecharge', 'WashBreak',
            ):
                self._attr_activity = VacuumActivity.DOCKED
            elif val in self._prop_status.list_search('Go Charging', 'GoWash', 'Go Wash'):
                self._attr_activity = VacuumActivity.RETURNING
            elif val in self._prop_status.list_search('Paused'):
                self._attr_activity = VacuumActivity.PAUSED
            elif val in self._prop_status.list_search('Error', 'Charging Problem'):
                self._attr_activity = VacuumActivity.ERROR
            else:
                self._attr_activity = VacuumActivity.IDLE

    async def async_turn_on(self, **kwargs):
        if self._prop_power:
            await self.async_set_property(self._prop_power, True)
        return await self.async_start()

    async def async_turn_off(self, **kwargs):
        return await self.async_stop()

    async def async_start(self):
        if self._act_start:
            return await self.async_call_action(self._act_start)
        return False

    async def async_stop(self, **kwargs):
        if self._act_stop:
            return await self.async_call_action(self._act_stop)
        return False

    async def async_pause(self):
        if self._act_pause:
            return await self.async_call_action(self._act_pause)
        return await self.async_stop()

    async def async_return_to_base(self, **kwargs):
        if self._act_charge:
            return await self.async_call_action(self._act_charge)
        return self.stop()

    async def async_locate(self, **kwargs):
        if self._act_locate:
            return await self.async_call_action(self._act_locate)
        return False

    def clean_spot(self, **kwargs):
        raise NotImplementedError()

    @property
    def fan_speed(self):
        if self._prop_fan:
            val = self._prop_fan.from_device(self.device)
            try:
                val = int(val)
            except (TypeError, ValueError):
                val = None
            if val is not None:
                return self._prop_fan.list_description(val)
        return None

    @property
    def fan_speed_list(self):
        if self._prop_fan:
            return self._prop_fan.list_description(None) or []
        return None

    async def async_set_fan_speed(self, fan_speed, **kwargs):
        if self._prop_fan:
            val = self._prop_fan.list_value(fan_speed)
            return await self.async_set_property(self._prop_fan, val)
        return False

    async def async_send_command(self, command, params=None, **kwargs):
        """Send a command to a vacuum cleaner.
        This method must be run in the event loop.
        """
        return await self.async_miio_command(command, params)


class MiotRoborockVacuumEntity(MiotVacuumEntity):
    def __init__(self, config: dict, miot_service: MiotService):
        super().__init__(config, miot_service)
        self._supported_features |= VacuumEntityFeature.PAUSE
        self._supported_features |= VacuumEntityFeature.LOCATE
        self._supported_features |= VacuumEntityFeature.SEND_COMMAND
        if _CLEAN_AREA_FEATURE is not None:
            self._supported_features |= _CLEAN_AREA_FEATURE

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        rooms = await self.get_room_mapping() or []

        if add_buttons := self.device.entry.adders.get('button'):
            from .button import ButtonSubEntity
            for r in rooms:
                if len(r) < 3:
                    continue
                rid = r[0]
                sub = f'segment_{rid}'
                self._subs[sub] = ButtonSubEntity(self, sub, option={
                    'name': f'{self.device_name} {r[2]}',
                    'async_press_action': self.async_start_clean_segment,
                    'press_kwargs': {'segment': rid},
                    'state_attrs': {'room_id': r[1]},
                })
                add_buttons([self._subs[sub]], update_before_add=False)
        self.logger.info('Room buttons: %s', [rooms, add_buttons])

    async def async_update(self):
        await super().async_update()
        if not self._available:
            return
        if self._miio2miot:
            self._state_attrs['props'] = self._miio2miot.miio_props_values
        props = self.miio_props
        adt = {}
        if 'clean_area' in props:
            adt['clean_area'] = round(props['clean_area'] / 1000000, 1)
        if 'clean_time' in props:
            adt['clean_time'] = round(props['clean_time'] / 60, 1)
        if adt:
            await self.async_update_attrs(adt)
            self.device.dispatch(self.device.decode_attrs({'props': props}))

    async def get_room_mapping(self):
        if not self.miot_device:
            return None
        try:
            rooms = await self.miot_device.async_send('get_room_mapping')
            if rooms and rooms != 'unknown_method':
                homes = await self.xiaomi_cloud.async_get_homerooms() if self.xiaomi_cloud else []
                cloud_rooms = {}
                for home in homes:
                    for room in home.get('roomlist', []):
                        cloud_rooms[room['id']] = room
                for r in rooms:
                    room = cloud_rooms.get(r[1])
                    name = room['name'] if room else r[0]
                    if len(r) < 3:
                        r.append(name)
                    else:
                        r[2] = name
                self._state_attrs['room_mapping'] = rooms
                self.logger.info('Vacuum rooms: %s', rooms)
                return rooms
            self.logger.info('Vacuum rooms: %s', rooms)
        except (DeviceException, Exception):
            pass
        return None

    @property
    def miio_props(self):
        return self._state_attrs.get('props') or {}

    async def async_pause(self):
        """Pause the cleaning task."""
        if not self._act_pause:
            return await self.async_miio_command('app_pause')
        return await super().async_pause()

    async def async_return_to_base(self, **kwargs):
        if self.model in ['rockrobo.vacuum.v1']:
            await self.async_stop()
        return await super().async_return_to_base()

    async def async_clean_spot(self, **kwargs):
        """Perform a spot clean-up."""
        if self._miio2miot:
            return await self.async_miio_command('app_spot')
        return await super().async_clean_spot()

    async def async_locate(self, **kwargs):
        """Locate the vacuum cleaner."""
        if not self._act_locate:
            return await self.async_miio_command('find_me', [''])
        return await super().async_locate()

    async def async_send_command(self, command, params=None, **kwargs):
        """Send a command to a vacuum cleaner."""
        dvc = self.miot_device
        if not dvc:
            raise NotImplementedError()
        return await self.async_miio_command(command, params)

    async def async_get_segments(self):
        """Return rooms exposed by Roborock room mapping."""
        if Segment is None:
            return []
        rooms = self._state_attrs.get('room_mapping')
        if not rooms:
            rooms = await self.get_room_mapping() or []
        segments = []
        seen = set()
        for r in rooms:
            if not isinstance(r, (list, tuple)) or len(r) < 1:
                continue
            rid = str(r[0]).strip()
            if not rid or rid in seen:
                continue
            seen.add(rid)
            name = str(r[2]).strip() if len(r) >= 3 and str(r[2]).strip() else f'Room {rid}'
            segments.append(Segment(id=rid, name=name))
        return segments

    async def async_clean_segments(self, segment_ids, **kwargs):
        """Clean the specified Roborock segments."""
        segments = []
        for sid in segment_ids or []:
            try:
                seg = int(sid)
            except (TypeError, ValueError):
                continue
            if seg not in segments:
                segments.append(seg)
        if not segments:
            return
        if self.state == VacuumActivity.CLEANING:
            await self.async_pause()
            await asyncio.sleep(1)
        if self.model in ['roborock.vacuum.m1s']:
            result = await self.async_miio_command('app_segment_clean', segments)
        else:
            result = await self.async_miio_command('app_segment_clean', [{'segments': segments, 'repeat': 1}])
        if not result or (isinstance(result, dict) and result.get('error')) or result == 'unknown_method':
            reason = result.get('error') if isinstance(result, dict) else (result or 'no response')
            raise HomeAssistantError(f'Failed to start room sweep: {reason}')

    async def async_start_clean_segment(self, segment, repeat=1, **kwargs):
        segments = []
        for r in self._state_attrs.get('room_mapping', []):
            if segment in r:
                segments.append(r[0])
                break
        if not segments:
            await self.async_return_to_base()
            return False
        if self.state == VacuumActivity.CLEANING:
            await self.async_pause()
            await asyncio.sleep(1)
        if self.model in ['roborock.vacuum.m1s']:
            return await self.async_miio_command('app_segment_clean', segments)
        return await self.async_miio_command('app_segment_clean', [{'segments': segments, 'repeat': repeat}])


class MiotViomiVacuumEntity(MiotVacuumEntity):
    def __init__(self, config: dict, miot_service: MiotService):
        super().__init__(config, miot_service)
        self._supported_features |= VacuumEntityFeature.LOCATE
        self._supported_features |= VacuumEntityFeature.SEND_COMMAND
        self._miio_props = [
            'run_state', 'mode', 'err_state', 'battary_life', 'box_type', 'mop_type', 's_time', 's_area',
            'suction_grade', 'water_grade', 'remember_map', 'has_map', 'is_mop', 'has_newmap',
        ]

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._miio2miot:
            self._miio2miot.extend_miio_props(self._miio_props)

    async def async_update(self):
        await super().async_update()
        if not self._available:
            return
        props = self.device.props or {}
        adt = {}
        if 'miio.s_area' in props:
            adt['clean_area'] = props['miio.s_area']
        if 'miio.s_time' in props:
            adt['clean_time'] = props['miio.s_time']
        if adt:
            await self.async_update_attrs(adt)
            self.device.dispatch(self.device.decode_attrs(adt))

    async def async_locate(self, **kwargs):
        """Locate the vacuum cleaner."""
        if not self._act_locate:
            return await self.async_miio_command('set_resetpos', [1])
        return await super().async_locate()

    async def async_send_command(self, command, params=None, **kwargs):
        """Send a command to a vacuum cleaner."""
        dvc = self.miot_device
        if not dvc:
            raise NotImplementedError()
        _LOGGER.debug('%s: Send command: %s %s', self.name_model, command, params)
        if command == 'app_zoned_clean':
            # params: [[x1, y2, x2, y1, repeats]]
            rpt = 1
            lst = []
            for z in params or []:
                rpt = z.pop(-1)
                lst.append(z)
            return await self.async_clean_zones(lst, rpt)
        elif command == 'app_goto_target':
            return await self.async_clean_point(params)
        return await self.async_miio_command(command, params)

    async def async_clean_zones(self, zones, repeats=1):
        result = []
        i = 0
        for z in zones:
            x1, y2, x2, y1 = z
            res = '_'.join(str(x) for x in [i, 0, x1, y1, x1, y2, x2, y2, x2, y1])
            for _ in range(repeats):
                result.append(res)
                i += 1
        result = [i, *result]
        await self.async_miio_command('set_uploadmap', [1])
        await self.async_miio_command('set_zone', result)
        return await self.async_miio_command('set_mode', [3, 1])

    async def async_clean_point(self, point):
        await self.async_miio_command('set_uploadmap', [0])
        return await self.async_miio_command('set_pointclean', [1, *point])


class _StagingSwitch(BaseSubEntity, SwitchEntity):
    """A pure in-memory toggle sub-entity - not backed by any MIoT property,
    doesn't survive a Home Assistant restart. Follows the same "no-op
    update()" idiom ButtonSubEntity (button.py) already uses for the same
    reason: there's nothing on the device to poll for this attribute, so
    BaseSubEntity's default update() (which reads from `device.props` and
    would otherwise leave `available` stuck False forever) is skipped."""

    def __init__(self, parent, attr, option=None):
        BaseSubEntity.__init__(self, parent, attr, option, domain='switch')
        self._available = True
        self._attr_is_on = bool(self._option.get('is_on', False))
        self._async_turn_on_action = self._option.get('async_turn_on_action')
        self._async_turn_off_action = self._option.get('async_turn_off_action')

    def update(self, data=None):
        return

    @property
    def is_on(self):
        return self._attr_is_on

    async def async_turn_on(self, **kwargs):
        self._attr_is_on = True
        if self._async_turn_on_action:
            await self._async_turn_on_action(self)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs):
        self._attr_is_on = False
        if self._async_turn_off_action:
            await self._async_turn_off_action(self)
        self.async_write_ha_state()


class _StagingSelect(BaseSubEntity, SelectEntity):
    """A pure in-memory select sub-entity - see _StagingSwitch above for why
    update() is a no-op here too. Options can be static (`option['options']`)
    or computed live (`option['options_getter']`, a zero-arg callable) so a
    "which zone to remove" list can follow whatever's actually on the map
    right now instead of going stale."""

    def __init__(self, parent, attr, option=None):
        BaseSubEntity.__init__(self, parent, attr, option, domain='select')
        self._available = True
        self._attr_current_option = self._option.get('current_option')
        self._options_getter = self._option.get('options_getter')
        self._static_options = self._option.get('options') or []
        self._async_select_option_action = self._option.get('async_select_option_action')

    def update(self, data=None):
        return

    @property
    def options(self):
        if self._options_getter:
            return self._options_getter()
        return self._static_options

    @property
    def current_option(self):
        if self._attr_current_option in self.options:
            return self._attr_current_option
        return None

    async def async_select_option(self, option: str):
        self._attr_current_option = option
        if self._async_select_option_action:
            # Immediate-write selects (e.g. schedule mode) - as opposed to
            # the staging-only selects above (zone_type/zone_to_remove/
            # map_to_delete), which just get read later by a separate
            # button press and pass no action here.
            await self._async_select_option_action(self, option)
        self.async_write_ha_state()


class _StagingTime(BaseSubEntity, TimeEntity):
    """A pure in-memory time sub-entity - see _StagingSwitch above for the
    same "no-op update()" rationale. Always backed by `option
    ['async_set_value_action']` (unlike _StagingSwitch/_StagingSelect,
    every use of this class here needs an immediate device write - there's
    no staging-only use case for a bare time value)."""

    def __init__(self, parent, attr, option=None):
        BaseSubEntity.__init__(self, parent, attr, option, domain='time')
        self._available = True
        self._attr_native_value = self._option.get('native_value')
        self._async_set_value_action = self._option.get('async_set_value_action')

    def update(self, data=None):
        return

    @property
    def native_value(self):
        return self._attr_native_value

    async def async_set_value(self, value):
        await self._async_set_value_action(self, value)


class _PolledSensor(BaseSubEntity, SensorEntity):
    """A read-only sensor sub-entity refreshed by the parent's own timer
    (see _async_setup_extra_sensors) instead of through a MiotPropConv -
    these particular properties don't reliably produce entities via the
    generic `sensor_properties` pipeline for this device model (root cause
    not fully pinned down; DND/schedule above hit the same wall via
    append_converters and are wired the same direct way as a result)."""

    def __init__(self, parent, attr, option=None):
        BaseSubEntity.__init__(self, parent, attr, option, domain='sensor')
        self._available = True
        self._attr_native_value = self._option.get('native_value')
        self._attr_device_class = self._option.get('device_class')

    def update(self, data=None):
        return

    @property
    def native_value(self):
        return self._attr_native_value


class MiotOv42glVacuumEntity(MiotVacuumEntity):
    """xiaomi.vacuum.ov42gl (H50 Pro), and any other model exposing the same
    room-sweep property/action pair (see async_setup_platform) - adds what
    xiaomi_miot's generic property/action-to-entity mapping can't represent
    on its own:

      - Per-room and multi-room cleaning: `start_vacuum_room_sweep` takes a
        comma-separated room-id string, not a fixed enum value, so it can't
        become a plain button/select the way a simple action can.
      - Room renaming: writes a `{"room_attrs": [...]}` JSON payload through
        `set_room_clean_configs` (which is also used for per-room fan/mop
        settings) rather than a plain property.
      - Virtual wall / restricted zone editing: `restricted_sweep_areas`/
        `restricted_walls` are always rewritten as a whole replacement list
        (see core/vacuum_zones.py), not a single scalar value.

    All of the above were reverse-engineered from the Xiaomi Home app's own
    write flows, for interoperability - see the README's section for this
    model for the full writeup.
    """

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        await self._async_setup_room_entities()
        await self._async_setup_zone_entities()
        await self._async_setup_map_entities()
        await self._async_setup_dnd_entities()
        await self._async_setup_schedule_entities()
        await self._async_setup_extra_sensors()
        await self._async_setup_area_sweep_entities()
        await self._async_setup_map_display_toggles()

    # -- Per-room / multi-room cleaning --------------------------------

    def _room_cache_store(self):
        # Keyed by did (stable per physical robot) rather than entity_id, so
        # the cache survives an entity_id rename.
        fnm = f'{DOMAIN}/room_information-{self.device.did}.json'
        return Store(self.hass, 1, fnm)

    async def _async_fetch_rooms(self):
        prop = self._miot_service.get_property('room_information')
        # did is not required here - see the comment in _async_read_zones for why.
        if not prop or not self.device.local:
            return []
        store = self._room_cache_store()
        try:
            results = await self.device.local.async_get_properties_for_mapping(
                did=self.device.did,
                mapping={'room_information': {'siid': prop.siid, 'piid': prop.iid}},
            )
        except Exception as exc:
            # Seen after a network blip right at HA startup (e.g. the
            # robot's IP was briefly firewalled/unreachable): this used to
            # return [] here, which made _async_setup_room_entities() below
            # skip creating any room entities for the whole session, leaving
            # the old ones orphaned ("no longer being provided by the
            # xiaomi_miot integration") until the next restart. Falling back
            # to the last cached list means the entities always get created;
            # they just keep showing yesterday's rooms until a poll actually
            # succeeds.
            self.logger.info('%s: Failed to read room_information, using cached room list: %s', self.name_model, exc)
            cached = await store.async_load()
            return [(r[0], r[1]) for r in cached] if cached else []
        for item in results or []:
            if item.get('code') == 0 and item.get('value'):
                try:
                    data = json.loads(item['value'])
                except (TypeError, ValueError):
                    cached = await store.async_load()
                    return [(r[0], r[1]) for r in cached] if cached else []
                rooms = [(r['id'], r.get('name') or f'Room {r["id"]}') for r in data.get('rooms', [])]
                if rooms:
                    await store.async_save(rooms)
                return rooms
        cached = await store.async_load()
        return [(r[0], r[1]) for r in cached] if cached else []

    async def _async_setup_room_entities(self):
        # Per-room / multi-room cleaning is handled natively via CLEAN_AREA
        # (async_get_segments / async_clean_segments) on MiotVacuumEntity.
        # Keep room rename text entities when supported by the device.
        rename_action = self._miot_service.get_action('set_room_clean_configs')
        add_texts = self.device.entry.adders.get('text')
        if not (rename_action and add_texts):
            return
        rooms = await self._async_fetch_rooms()
        if not rooms:
            return

        from .text import TextSubEntity

        new_texts = []
        for room_id, room_name in rooms:
            sub = f'rename_room_{room_id}'
            self._subs[sub] = TextSubEntity(self, sub, option={
                'name': f'{self.device_name} Rename Room: {room_name}',
                'entity_id': f'{self.entity_id_prefix}_rename_room_{room_name}',
                'native_value': room_name,
                'async_set_value_action': self._make_rename_room_action(room_id, rename_action),
            })
            new_texts.append(self._subs[sub])

        if new_texts:
            add_texts(new_texts, update_before_add=False)

    def _make_rename_room_action(self, room_id, rename_action):
        async def _do_rename(entity, value):
            name = value.strip()
            if not name:
                raise HomeAssistantError('Room name must not be empty')
            payload = json.dumps({'room_attrs': [{'id': room_id, 'room_name': name}]})
            result = await self.async_call_action(rename_action, [payload])
            if not result or not result.is_success:
                raise HomeAssistantError(f'Failed to rename room: {result.error if result else "no response"}')
            # Optimistic update: the device doesn't reflect this write back
            # into room_information synchronously, so re-reading it right
            # after the write can still return the pre-rename value.
            entity._attr_native_value = name
            entity._name = f'{self.device_name} Rename Room: {name}'
            entity.async_write_ha_state()
        return _do_rename

    # -- Shared local-property read helper --------------------------------

    async def _async_read_properties(self, mapping: dict) -> dict:
        """Reads multiple MIoT properties in one local request. Returns a
        {(siid, piid): value} dict of only the successfully-read ones
        (code == 0) - shared by every siid/piid read below (zones, maps,
        DND/schedule raw values, extra sensors) instead of each repeating
        its own try/except + code==0 filtering loop. did is not required
        here: async_get_properties_for_mapping only uses it as a
        per-property request/response matching label (falls back to
        'prop.{siid}.{piid}' when absent - see its own body in device.py),
        not for local addressing/auth. Requiring it blocked reads whenever
        the device's cloud did hadn't resolved yet, even though local
        (IP+token) works fine without it."""
        if not self.device.local:
            return {}
        try:
            results = await self.device.local.async_get_properties_for_mapping(
                did=self.device.did, mapping=mapping,
            )
        except Exception as exc:
            self.logger.debug('%s: failed to read properties %s: %s', self.name_model, list(mapping), exc)
            return {}
        return {
            (item.get('siid'), item.get('piid')): item.get('value')
            for item in results or []
            if item.get('code') == 0
        }

    # -- Virtual wall / restricted zone editor ---------------------------

    async def _async_read_zones(self):
        """Reads the two zone/wall properties directly off the device (both
        are plain read/write MIoT properties, SIID2 PIID13/14) and returns
        them in the internal (regions, walls) list shape - see
        core/vacuum_zones.py. No cloud map involved."""
        prop_regions = self._miot_service.get_property('restricted_sweep_areas')
        prop_walls = self._miot_service.get_property('restricted_walls')
        if not (prop_regions and prop_walls):
            return [], []
        values = await self._async_read_properties({
            'restricted_sweep_areas': {'siid': prop_regions.siid, 'piid': prop_regions.iid},
            'restricted_walls': {'siid': prop_walls.siid, 'piid': prop_walls.iid},
        })
        regions_raw = values.get((prop_regions.siid, prop_regions.iid))
        walls_raw = values.get((prop_walls.siid, prop_walls.iid))
        return parse_zone_property_values(regions_raw, walls_raw)

    async def _async_setup_zone_entities(self):
        if not (self._miot_service.get_property('restricted_sweep_areas') and self._miot_service.get_property('restricted_walls')):
            return
        add_numbers = self.device.entry.adders.get('number')
        add_selects = self.device.entry.adders.get('select')
        add_buttons = self.device.entry.adders.get('button')
        if not (add_numbers and add_selects and add_buttons):
            return

        from .number import NumberSubEntity
        from .button import ButtonSubEntity

        # Resolved once here (from the spec, not hardcoded) and reused by
        # both _async_read_zones and _async_write_zones, so reads and
        # writes always target the same siid/piid even if a future device
        # sharing this same capability exposes them elsewhere.
        self._zone_regions_prop = self._miot_service.get_property('restricted_sweep_areas')
        self._zone_walls_prop = self._miot_service.get_property('restricted_walls')

        # Read once at setup, then kept in sync locally after every add/remove
        # made from HA (same "fetch once, HA-side edits update the cache
        # immediately, app-side edits need a restart" behavior as rooms
        # above - the device doesn't reflect a write back into these
        # properties synchronously enough to just re-read them right after).
        self._zone_regions, self._zone_walls = await self._async_read_zones()

        coord_option = {'min': -20000, 'max': 20000, 'step': 10, 'native_value': 0}
        new_numbers = []
        for key, label in (
            ('zone_x1', 'Zone X1'), ('zone_y1', 'Zone Y1'),
            ('zone_x2', 'Zone X2'), ('zone_y2', 'Zone Y2'),
        ):
            self._subs[key] = NumberSubEntity(self, key, option={
                **coord_option,
                'name': f'{self.device_name} {label}',
            })
            new_numbers.append(self._subs[key])
        add_numbers(new_numbers, update_before_add=False)

        self._subs['zone_type'] = _StagingSelect(self, 'zone_type', option={
            'name': f'{self.device_name} Zone Type',
            'options': list(ZONE_TYPE_LABELS.values()),
            'current_option': ZONE_TYPE_LABELS[ZONE_TYPE_NO_SWEEP_AND_MOP],
        })
        self._subs['zone_to_remove'] = _StagingSelect(self, 'zone_to_remove', option={
            'name': f'{self.device_name} Zone to Remove',
            'options_getter': self._describe_current_zones,
        })
        add_selects([self._subs['zone_type'], self._subs['zone_to_remove']], update_before_add=False)

        self._subs['add_zone'] = ButtonSubEntity(self, 'add_zone', option={
            'name': f'{self.device_name} Add Zone',
            'async_press_action': self._async_add_zone,
        })
        self._subs['remove_zone'] = ButtonSubEntity(self, 'remove_zone', option={
            'name': f'{self.device_name} Remove Zone',
            'async_press_action': self._async_remove_zone,
        })
        add_buttons([self._subs['add_zone'], self._subs['remove_zone']], update_before_add=False)

    def _zone_numbers(self):
        return (
            self._subs['zone_x1'].native_value,
            self._subs['zone_y1'].native_value,
            self._subs['zone_x2'].native_value,
            self._subs['zone_y2'].native_value,
        )

    def _current_zone_type(self):
        select = self._subs.get('zone_type')
        label = select.current_option if select else None
        return LABEL_TO_ZONE_TYPE.get(label, ZONE_TYPE_NO_SWEEP_AND_MOP)

    def _describe_current_zones(self):
        return [label for label, _kind, _index in describe_zones(self._zone_regions, self._zone_walls)]

    async def _async_add_zone(self, **kwargs):
        x1, y1, x2, y2 = self._zone_numbers()
        if x1 == x2 and y1 == y2:
            raise HomeAssistantError('Set two different points (Zone X1/Y1/X2/Y2) before adding')
        zone_type = self._current_zone_type()
        try:
            regions, walls = build_zone_lists(self._zone_regions, self._zone_walls, zone_type, x1, y1, x2, y2)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
        await self._async_write_zones(regions, walls)

        # Reset the staging inputs so the editor is ready for the next zone.
        for key in ('zone_x1', 'zone_y1', 'zone_x2', 'zone_y2'):
            entity = self._subs[key]
            entity._attr_native_value = 0
            entity.async_write_ha_state()
        return True

    async def _async_remove_zone(self, **kwargs):
        select = self._subs.get('zone_to_remove')
        selected = select.current_option if select else None
        if not selected:
            raise HomeAssistantError('No zone selected in "Zone to Remove"')
        match = next(
            ((kind, index) for label, kind, index in describe_zones(self._zone_regions, self._zone_walls) if label == selected),
            None,
        )
        if match is None:
            raise HomeAssistantError('Zone not found - the list may have changed, try refreshing the selection')
        kind, index = match
        try:
            regions, walls = remove_zone_lists(self._zone_regions, self._zone_walls, kind, index)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
        await self._async_write_zones(regions, walls)
        return True

    async def _async_write_zones(self, regions, walls):
        regions_payload, walls_payload = zone_write_payloads(regions, walls)
        result = await self.async_set_miot_property(
            self._zone_regions_prop.siid, self._zone_regions_prop.iid, regions_payload,
        )
        if not result or not result.is_success:
            raise HomeAssistantError(f'Failed to write zones: {result.error if result else "no response"}')
        result = await self.async_set_miot_property(
            self._zone_walls_prop.siid, self._zone_walls_prop.iid, walls_payload,
        )
        if not result or not result.is_success:
            raise HomeAssistantError(f'Failed to write walls: {result.error if result else "no response"}')

        # Optimistic update: the write above already confirmed success, so
        # the local cache is updated straight away instead of re-reading the
        # properties back (same rationale as room renaming above - no
        # guarantee the device reflects the write back synchronously).
        self._zone_regions = [{'fb_point': r['fb_point'], 'fb_attr': r['fb_attr']} for r in regions]
        self._zone_walls = [{'wall_points': w['wall_points']} for w in walls]

    # -- Saved map list / backup restore ----------------------------------

    async def _async_read_maps(self):
        """Reads map-management/backup-map-list directly off the device
        (a separate MIoT service from the main vacuum one, excluded from
        the generic pipeline; see core/vacuum_maps.py for why), resolving
        their siid/piid from the spec (self._map_service, set by
        _async_setup_map_entities before this is ever called) rather than
        hardcoding them - same as _async_read_zones. No cloud map download
        involved - both are already plain JSON, unlike the rendered map
        file in core/vacuum_map_codec.py. Returns ([], []) if local isn't ready
        yet or the read fails - callers must not treat that as
        "unsupported" (see _async_setup_map_entities, which gates entity
        creation on the service existing in the spec, not on this read
        succeeding - same contract as _async_read_zones)."""
        prop_management = self._map_service.get_property('map_management')
        prop_backups = self._map_service.get_property('backup_map_list')
        if not (prop_management and prop_backups):
            return [], []
        values = await self._async_read_properties({
            'map_management': {'siid': prop_management.siid, 'piid': prop_management.iid},
            'backup_map_list': {'siid': prop_backups.siid, 'piid': prop_backups.iid},
        })
        maps = parse_map_management(values.get((prop_management.siid, prop_management.iid)))
        backups = parse_backup_map_list(values.get((prop_backups.siid, prop_backups.iid)))
        return maps, backups

    async def _async_setup_map_entities(self):
        # Gate on the service existing in the spec, not on the read below
        # succeeding - did/cloud-link can still be resolving at this point
        # in the device's lifecycle, same as restricted_sweep_areas/
        # restricted_walls above; entities must still appear (empty until
        # the data shows up) rather than silently not exist.
        self._map_service = self._miot_service.spec.get_service('vacuum_map')
        if not self._map_service:
            return
        add_buttons = self.device.entry.adders.get('button')
        add_texts = self.device.entry.adders.get('text')
        add_selects = self.device.entry.adders.get('select')
        if not add_buttons:
            return

        from .button import ButtonSubEntity

        # Read once at setup, same "fetch once, HA-side edits update the
        # cache immediately, app-side edits need a restart" behavior as
        # rooms/zones above (see _async_setup_zone_entities).
        self._maps, self._map_backups = await self._async_read_maps()

        new_buttons, new_texts = [], []
        for entry in saved_maps(self._maps):
            new_buttons.append(self._add_use_map_button(entry))
            if add_texts:
                new_texts.append(self._add_rename_map_text(entry))

        sub = 'save_map'
        self._subs[sub] = ButtonSubEntity(self, sub, option={
            'name': f'{self.device_name} Save Current Map',
            'entity_id': f'{self.entity_id_prefix}_save_current_map',
            'async_press_action': self._async_save_map,
        })
        new_buttons.append(self._subs[sub])

        current = find_current_map(self._maps)
        backup = find_backup_for_map(current.get('map_id'), self._map_backups) if current else None
        if backup is not None:
            sub = 'restore_map_backup'
            self._subs[sub] = ButtonSubEntity(self, sub, option={
                'name': f'{self.device_name} Restore Map Backup',
                'entity_id': f'{self.entity_id_prefix}_restore_map_backup',
                'async_press_action': self._async_restore_map_backup,
            })
            new_buttons.append(self._subs[sub])

        if add_selects and len(saved_maps(self._maps)) > 1:
            self._subs['map_to_delete'] = _StagingSelect(self, 'map_to_delete', option={
                'name': f'{self.device_name} Map to Delete',
                'options_getter': self._describe_deletable_maps,
            })
            add_selects([self._subs['map_to_delete']], update_before_add=False)

            sub = 'delete_map'
            self._subs[sub] = ButtonSubEntity(self, sub, option={
                'name': f'{self.device_name} Delete Selected Map',
                'entity_id': f'{self.entity_id_prefix}_delete_selected_map',
                'async_press_action': self._async_delete_map,
            })
            new_buttons.append(self._subs[sub])

        add_buttons(new_buttons, update_before_add=False)
        if new_texts and add_texts:
            add_texts(new_texts, update_before_add=False)

    def _add_use_map_button(self, entry):
        from .button import ButtonSubEntity
        map_id = entry.get('map_id')
        sub = f'use_map_{map_id}'
        self._subs[sub] = ButtonSubEntity(self, sub, option={
            'name': f'{self.device_name} Use Map: {map_label(entry)}',
            'entity_id': f'{self.entity_id_prefix}_use_map_{map_id}',
            'async_press_action': self._async_use_map,
            'press_kwargs': {'map_id': map_id},
        })
        return self._subs[sub]

    def _add_rename_map_text(self, entry):
        from .text import TextSubEntity
        map_id = entry.get('map_id')
        sub = f'rename_map_{map_id}'
        self._subs[sub] = TextSubEntity(self, sub, option={
            'name': f'{self.device_name} Rename Map: {map_label(entry)}',
            'entity_id': f'{self.entity_id_prefix}_rename_map_{map_id}',
            'native_value': map_label(entry),
            'async_set_value_action': self._make_rename_map_action(map_id),
        })
        return self._subs[sub]

    def _map_action(self, name):
        return self._map_service.get_action(name) if self._map_service else None

    async def _async_call_map_action(self, name, params=None):
        act = self._map_action(name)
        if not act:
            raise HomeAssistantError(f'Action not supported by this device: {name}')
        result = await self.async_call_action(act, params if params is not None else [])
        if not result or not result.is_success:
            label = name.replace('_', ' ')
            raise HomeAssistantError(f'Failed to {label}: {result.error if result else "no response"}')
        return result

    async def _async_use_map(self, map_id, **kwargs):
        await self._async_call_map_action('set_map', [map_id])
        # Optimistic update - same rationale as room/zone writes above: the
        # device doesn't reflect this back into map-management synchronously.
        for m in self._maps:
            m['is_current'] = (m.get('map_id') == map_id)
        return True

    def _make_rename_map_action(self, map_id):
        async def _do_rename(entity, value):
            name = value.strip()
            if not name:
                raise HomeAssistantError('Map name must not be empty')
            await self._async_call_map_action('set_map_name', [set_map_name_payload(map_id, name)])
            for m in self._maps:
                if m.get('map_id') == map_id:
                    m['map_name'] = name
            entity._attr_native_value = name
            entity._name = f'{self.device_name} Rename Map: {name}'
            entity.async_write_ha_state()
        return _do_rename

    async def _async_save_map(self, **kwargs):
        if len(saved_maps(self._maps)) >= MAX_SAVED_MAPS:
            raise HomeAssistantError(f'Limit of {MAX_SAVED_MAPS} saved maps reached (same limit the app enforces)')
        await self._async_call_map_action('save_map')
        await self._async_refresh_maps_after_save()
        return True

    async def _async_refresh_maps_after_save(self):
        """save-map assigns a new map_id server-side that can't be predicted
        client-side (unlike rename/delete/switch, where the affected id is
        already known) - so this specifically re-reads map-management, then
        creates entities for whatever map_id(s) weren't there before."""
        maps, backups = await self._async_read_maps()
        known_ids = {m.get('map_id') for m in self._maps}
        self._map_backups = backups

        add_buttons = self.device.entry.adders.get('button')
        add_texts = self.device.entry.adders.get('text')
        new_buttons, new_texts = [], []
        for entry in saved_maps(maps):
            if entry.get('map_id') in known_ids:
                continue
            new_buttons.append(self._add_use_map_button(entry))
            if add_texts:
                new_texts.append(self._add_rename_map_text(entry))

        self._maps = maps
        if new_buttons and add_buttons:
            add_buttons(new_buttons, update_before_add=False)
        if new_texts and add_texts:
            add_texts(new_texts, update_before_add=False)

    async def _async_restore_map_backup(self, **kwargs):
        current = find_current_map(self._maps)
        backup = find_backup_for_map(current.get('map_id'), self._map_backups) if current else None
        if backup is None:
            raise HomeAssistantError('No backup available for the current map')
        await self._async_call_map_action('restore_map', [backup.get('map_id')])
        return True

    def _describe_deletable_maps(self):
        current = find_current_map(self._maps)
        current_id = current.get('map_id') if current else None
        return [map_label(m) for m in saved_maps(self._maps) if m.get('map_id') != current_id]

    async def _async_delete_map(self, **kwargs):
        select = self._subs.get('map_to_delete')
        selected = select.current_option if select else None
        if not selected:
            raise HomeAssistantError('No map selected in "Map to Delete"')
        match = next((m for m in saved_maps(self._maps) if map_label(m) == selected), None)
        if match is None:
            raise HomeAssistantError('Map not found - the list may have changed, try refreshing the selection')
        if match.get('is_current'):
            # Not confirmed the device blocks this server-side too - guarded
            # client-side to be safe (same caution as MAX_SAVED_MAPS above).
            raise HomeAssistantError('Cannot delete the currently active map - switch to a different map first')
        await self._async_call_map_action('delete_map', [match.get('map_id')])
        self._maps = [m for m in self._maps if m.get('map_id') != match.get('map_id')]
        return True

    # -- Do Not Disturb (packed start+end time) ---------------------------

    async def _async_read_raw_property(self, siid, piid):
        """Single-property local read helper for DND/schedule below."""
        values = await self._async_read_properties({'value': {'siid': siid, 'piid': piid}})
        return values.get((siid, piid))

    async def _async_setup_dnd_entities(self):
        no_disturb = self._miot_service.spec.get_service('no_disturb')
        prop = no_disturb and no_disturb.get_property('enable_time_period')
        if not prop:
            return
        add_times = self.device.entry.adders.get('time')
        if not add_times:
            return

        raw = await self._async_read_raw_property(prop.siid, prop.iid)
        self._dnd = unpack_dnd_schedule(raw)  # (start_h, start_m, end_h, end_m)
        self._dnd_prop = prop

        new_times = []
        for half in ('start', 'end'):
            sub = f'dnd_{half}'
            self._subs[sub] = _StagingTime(self, sub, option={
                'name': f'{self.device_name} DND {half.capitalize()}',
                'entity_id': f'{self.entity_id_prefix}_{sub}',
                'native_value': self._dnd_time_value(half),
                'async_set_value_action': self._make_dnd_write_action(half),
            })
            new_times.append(self._subs[sub])
        add_times(new_times, update_before_add=False)

    def _dnd_time_value(self, half):
        from datetime import time as dt_time
        sh, sm, eh, em = self._dnd
        return dt_time(sh % 24, sm % 60) if half == 'start' else dt_time(eh % 24, em % 60)

    def _make_dnd_write_action(self, half):
        async def _do_write(entity, value):
            sh, sm, eh, em = self._dnd
            if half == 'start':
                sh, sm = value.hour, value.minute
            else:
                eh, em = value.hour, value.minute
            packed = pack_dnd_schedule(sh, sm, eh, em)
            result = await self.async_set_miot_property(self._dnd_prop.siid, self._dnd_prop.iid, packed)
            if not result or not result.is_success:
                raise HomeAssistantError(f'Failed to set DND {half}: {result.error if result else "no response"}')
            # Optimistic update - same rationale as maps/zones/rooms above.
            self._dnd = (sh, sm, eh, em)
            entity._attr_native_value = value
            entity.async_write_ha_state()
        return _do_write

    # -- Cleaning schedule (order_clean, single slot) ----------------------

    async def _async_setup_schedule_entities(self):
        prop = self._miot_service.get_property('order_clean')
        if not prop:
            return
        add_switches = self.device.entry.adders.get('switch')
        if not add_switches:
            return
        add_times = self.device.entry.adders.get('time')
        add_selects = self.device.entry.adders.get('select')

        raw = await self._async_read_raw_property(prop.siid, prop.iid)
        self._schedule = decode_schedule(raw)
        self._schedule_prop = prop

        new_switches = []
        self._subs['schedule_enabled'] = _StagingSwitch(self, 'schedule_enabled', option={
            'name': f'{self.device_name} Schedule Enabled',
            'entity_id': f'{self.entity_id_prefix}_schedule_enabled',
            'is_on': schedule_enabled(self._schedule),
            'async_turn_on_action': self._make_schedule_enabled_action(True),
            'async_turn_off_action': self._make_schedule_enabled_action(False),
        })
        new_switches.append(self._subs['schedule_enabled'])

        for day in SCHEDULE_DAY_BITS:
            sub = f'schedule_day_{day}'
            self._subs[sub] = _StagingSwitch(self, sub, option={
                'name': f'{self.device_name} Schedule Day: {day.capitalize()}',
                'entity_id': f'{self.entity_id_prefix}_{sub}',
                'is_on': schedule_day_enabled(self._schedule, day),
                'async_turn_on_action': self._make_schedule_day_action(day, True),
                'async_turn_off_action': self._make_schedule_day_action(day, False),
            })
            new_switches.append(self._subs[sub])
        add_switches(new_switches, update_before_add=False)

        if add_times:
            from datetime import time as dt_time
            hour, minute = schedule_time(self._schedule)
            self._subs['schedule_time'] = _StagingTime(self, 'schedule_time', option={
                'name': f'{self.device_name} Schedule Time',
                'entity_id': f'{self.entity_id_prefix}_schedule_time',
                'native_value': dt_time(hour % 24, minute % 60),
                'async_set_value_action': self._async_write_schedule_time,
            })
            add_times([self._subs['schedule_time']], update_before_add=False)

        if add_selects:
            self._subs['schedule_mode'] = _StagingSelect(self, 'schedule_mode', option={
                'name': f'{self.device_name} Schedule Mode',
                'entity_id': f'{self.entity_id_prefix}_schedule_mode',
                'options': list(SCHEDULE_MODE_LABELS.values()),
                'current_option': schedule_mode_label(self._schedule),
                'async_select_option_action': self._async_write_schedule_mode,
            })
            add_selects([self._subs['schedule_mode']], update_before_add=False)

    async def _async_write_schedule(self, data):
        result = await self.async_set_miot_property(self._schedule_prop.siid, self._schedule_prop.iid, json.dumps(data))
        if not result or not result.is_success:
            raise HomeAssistantError(f'Failed to write schedule: {result.error if result else "no response"}')
        # Optimistic update - same rationale as maps/zones/rooms above.
        self._schedule = data

    def _make_schedule_enabled_action(self, enabled):
        async def _do_write(entity):
            await self._async_write_schedule(set_schedule_enabled(dict(self._schedule), enabled))
        return _do_write

    def _make_schedule_day_action(self, day, enabled):
        async def _do_write(entity):
            await self._async_write_schedule(set_schedule_day(dict(self._schedule), day, enabled))
        return _do_write

    async def _async_write_schedule_time(self, entity, value):
        await self._async_write_schedule(set_schedule_time(dict(self._schedule), value.hour, value.minute))
        entity._attr_native_value = value
        entity.async_write_ha_state()

    async def _async_write_schedule_mode(self, entity, label):
        await self._async_write_schedule(set_schedule_mode(dict(self._schedule), label))

    # -- Extra sensors (not reliably produced by the generic pipeline) ----

    # (label, unit, device_class) - these five are already listed in this
    # model's built-in `sensor_properties` customization but don't reliably
    # end up as entities for this device (same unresolved gap as the
    # append_converters-based ones above), so they're polled directly here
    # instead, same pattern as everything else in this class.
    EXTRA_SENSOR_PROPS = {
        'cleaning_progress': ('Cleaning Progress', '%', None),
        'last_clean_time': ('Last Clean Time', None, 'timestamp'),
        'statistical_clean_area': ('Total Cleaning Area', 'm²', None),
        'water_tank_status': ('Water Tank Status', None, None),
        'sewage_tank_status': ('Sewage Tank Status', None, None),
        # 'fault' also exists as a generic, untranslated sensor via the
        # normal pipeline (spec gives it no value-list of its own, so that
        # one just shows the raw numeric code, e.g. sensor.xiaomi_ov42gl_
        # e1af_device_fault) - this one uses FAULT_LABELS (empirically
        # reverse-engineered, see converters.py) to show real text instead,
        # same as the intended-but-never-activated MiotFaultLabelConv.
        # Ends up as sensor.fault - distinct entity_id, doesn't collide
        # with the existing raw one, doesn't replace it either.
        'fault': ('Fault Status', None, None),
        # Same story as 'fault' above: base_station_working_status is JSON
        # ({"mode":N,"progress":N}) the generic pipeline would just show
        # raw/undecoded (as sensor.xiaomi_ov42gl_e1af_base_station_working_
        # status) - this one decodes it via BASE_STATION_MODE_LABELS, same
        # logic as the never-activated MiotBaseStationModeConv.
        'base_station_working_status': ('Base Station Activity', None, None),
    }

    # `status` only ever shows the generic "Station Working" for these two
    # codes (STATUS_LABELS 12/14 in xiaomi_miot_tools' old sensor.py) - the
    # spec gives it no more detail than that. status_detail below shows
    # base_station_working_status's specific activity instead, while
    # status is one of these; the plain translated status label otherwise.
    STATION_WORKING_STATUS_CODES = {12, 14}

    async def _async_setup_extra_sensors(self):
        add_sensors = self.device.entry.adders.get('sensor')
        if not add_sensors:
            return
        props = {}
        for name in self.EXTRA_SENSOR_PROPS:
            prop = self._miot_service.get_property(name)
            if prop:
                props[name] = prop
        if not props:
            return
        self._extra_sensor_props = props

        new_sensors = []
        for name, prop in props.items():
            label, unit, device_class = self.EXTRA_SENSOR_PROPS[name]
            sub = f'extra_{name}'
            self._subs[sub] = _PolledSensor(self, sub, option={
                'name': f'{self.device_name} {label}',
                # `sub` (not bare `name`) as the suffix: a couple of these
                # properties (e.g. base_station_working_status) already have
                # a same-named raw sensor from the generic pipeline at
                # `{entity_id_prefix}_{name}` - the `extra_` prefix baked
                # into `sub` keeps this decoded one from colliding with it.
                'entity_id': f'{self.entity_id_prefix}_{sub}',
                'unit': unit,
                'device_class': device_class,
            })
            new_sensors.append(self._subs[sub])

        # status_detail: combines `status` with `base_station_working_status`
        # - same idea as xiaomi_miot_tools' old status_detail sensor, just
        # computed here instead of imported (status isn't itself in
        # EXTRA_SENSOR_PROPS - it already has a working translated sensor
        # via the generic pipeline, sensor.xiaomi_ov42gl_e1af_status; this
        # is an additional, separate sensor, not a replacement for it).
        status_prop = self._miot_service.get_property('status')
        # status code 4 ("Sweeping") is used generically for "actively
        # cleaning" regardless of the actual sweep_mop_type mode (confirmed
        # empirically: status==4 while sweep_mop_type==2 "Mop", robot
        # physically mopping only, no vacuuming) - unlike codes 16/17
        # ("Sweeping and Mopping"/"Mopping"), which are already specific.
        # sweep_mop_type disambiguates it in _compute_status_detail below.
        self._sweep_mop_type_prop = self._miot_service.get_property('sweep_mop_type')
        if status_prop and 'base_station_working_status' in props:
            self._status_detail_prop = status_prop
            self._subs['extra_status_detail'] = _PolledSensor(self, 'extra_status_detail', option={
                'name': f'{self.device_name} Status Detail',
                'entity_id': f'{self.entity_id_prefix}_extra_status_detail',
            })
            new_sensors.append(self._subs['extra_status_detail'])

            # progress_detail: the numeric counterpart to status_detail -
            # base_station_working_status's own "progress" while status is
            # a "station working" code, plain cleaning_progress otherwise.
            # Only makes sense if cleaning_progress is also available.
            if 'cleaning_progress' in props:
                self._subs['extra_progress_detail'] = _PolledSensor(self, 'extra_progress_detail', option={
                    'name': f'{self.device_name} Progress Detail',
                    'entity_id': f'{self.entity_id_prefix}_extra_progress_detail',
                    'unit': '%',
                })
                new_sensors.append(self._subs['extra_progress_detail'])
        else:
            self._status_detail_prop = None

        add_sensors(new_sensors, update_before_add=False)

        await self._async_refresh_extra_sensors()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_refresh_extra_sensors_tick, timedelta(seconds=30))
        )

    async def _async_refresh_extra_sensors_tick(self, now=None):
        await self._async_refresh_extra_sensors()

    async def _async_refresh_extra_sensors(self):
        props = getattr(self, '_extra_sensor_props', None)
        if not props or not self.device.local:
            return
        status_prop = getattr(self, '_status_detail_prop', None)
        sweep_mop_type_prop = getattr(self, '_sweep_mop_type_prop', None)
        mapping = {name: {'siid': p.siid, 'piid': p.iid} for name, p in props.items()}
        if status_prop:
            mapping['status'] = {'siid': status_prop.siid, 'piid': status_prop.iid}
        if status_prop and sweep_mop_type_prop:
            mapping['sweep_mop_type'] = {'siid': sweep_mop_type_prop.siid, 'piid': sweep_mop_type_prop.iid}
        values = await self._async_read_properties(mapping)
        by_siid_piid = {(p.siid, p.iid): name for name, p in props.items()}
        if status_prop:
            by_siid_piid[(status_prop.siid, status_prop.iid)] = 'status'
        if status_prop and sweep_mop_type_prop:
            by_siid_piid[(sweep_mop_type_prop.siid, sweep_mop_type_prop.iid)] = 'sweep_mop_type'
        raw_status = raw_base_station = raw_cleaning_progress = raw_sweep_mop_type = None
        for (siid, piid), value in values.items():
            name = by_siid_piid.get((siid, piid))
            if name == 'status':
                raw_status = value
                continue
            if name == 'sweep_mop_type':
                raw_sweep_mop_type = value
                continue
            if name == 'base_station_working_status':
                raw_base_station = value
            elif name == 'cleaning_progress':
                raw_cleaning_progress = value
            entity = self._subs.get(f'extra_{name}') if name else None
            if not entity:
                continue
            if name == 'last_clean_time':
                # `and value` used to gate this (instead of `is not None`) -
                # 0 is falsy in Python, so a freshly-paired device (no clean
                # history yet under the new pairing, reports 0) skipped this
                # branch entirely and handed the raw int 0 straight to a
                # device_class='timestamp' sensor, which HA's own sensor
                # base class rejects with a ValueError (needs a real
                # datetime or None) - and since that happens inside
                # async_added_to_hass, the exception aborted the whole
                # entity's setup, leaving every sub-entity on the device
                # stuck at 'unknown'. 0 means "never cleaned" here, not
                # epoch 1970, so it maps to None (unknown/no value) instead
                # of a fake datetime.
                from datetime import datetime, timezone
                try:
                    ts = int(value)
                except (TypeError, ValueError):
                    ts = None
                if ts:
                    try:
                        value = datetime.fromtimestamp(ts, tz=timezone.utc)
                    except (OSError, OverflowError, ValueError):
                        value = None
                else:
                    value = None
            elif name == 'fault':
                try:
                    code = int(value)
                except (TypeError, ValueError):
                    code = None
                if code is not None:
                    value = FAULT_LABELS.get(code, f'Unknown fault (code {code})')
            elif name == 'base_station_working_status':
                try:
                    parsed = json.loads(value) if isinstance(value, str) else (value or {})
                except (TypeError, ValueError):
                    parsed = {}
                mode = parsed.get('mode')
                if mode is not None:
                    value = BASE_STATION_MODE_LABELS.get(mode, f'Unknown mode ({mode})')
            elif props[name].value_list:
                # water_tank_status/sewage_tank_status are enums (e.g. 0
                # "Not Full"/1 "Full") - the spec's own value_list, not
                # guessed, same source as FAULT_LABELS elsewhere.
                for entry in props[name].value_list:
                    if entry.get('value') == value:
                        value = entry.get('description', value)
                        break
            entity._attr_native_value = value
            entity.async_write_ha_state()

        if status_prop and raw_status is not None:
            detail_entity = self._subs.get('extra_status_detail')
            if detail_entity:
                detail_entity._attr_native_value = self._compute_status_detail(
                    status_prop, raw_status, raw_base_station, sweep_mop_type_prop, raw_sweep_mop_type,
                )
                detail_entity.async_write_ha_state()

            progress_entity = self._subs.get('extra_progress_detail')
            if progress_entity:
                progress_entity._attr_native_value = self._compute_progress_detail(
                    raw_status, raw_base_station, raw_cleaning_progress,
                )
                progress_entity.async_write_ha_state()

    def _compute_progress_detail(self, raw_status, raw_base_station, raw_cleaning_progress):
        try:
            status_code = int(raw_status)
        except (TypeError, ValueError):
            status_code = None
        if status_code in self.STATION_WORKING_STATUS_CODES:
            try:
                parsed = json.loads(raw_base_station) if isinstance(raw_base_station, str) else (raw_base_station or {})
            except (TypeError, ValueError):
                parsed = {}
            progress = parsed.get('progress')
            if progress is not None:
                return progress
        return raw_cleaning_progress

    # Confirmed empirically (2026-08-14): status==4 while sweep_mop_type==2
    # "Mop", robot physically mopping only, no vacuuming - the spec labels
    # code 4 "Sweeping" but the device uses it generically for "actively
    # cleaning", regardless of mode. Codes 16/17 ("Sweeping and Mopping"/
    # "Mopping") are already specific and don't need this.
    GENERIC_SWEEPING_STATUS_CODE = 4

    def _compute_status_detail(self, status_prop, raw_status, raw_base_station, sweep_mop_type_prop, raw_sweep_mop_type):
        try:
            status_code = int(raw_status)
        except (TypeError, ValueError):
            status_code = None
        if status_code in self.STATION_WORKING_STATUS_CODES:
            try:
                parsed = json.loads(raw_base_station) if isinstance(raw_base_station, str) else (raw_base_station or {})
            except (TypeError, ValueError):
                parsed = {}
            mode = parsed.get('mode')
            if mode is not None:
                return BASE_STATION_MODE_LABELS.get(mode, f'Unknown mode ({mode})')
        elif status_code == self.GENERIC_SWEEPING_STATUS_CODE and sweep_mop_type_prop and raw_sweep_mop_type is not None:
            for entry in sweep_mop_type_prop.value_list:
                if entry.get('value') == raw_sweep_mop_type:
                    return entry.get('description', raw_status)
        # Not a "station working" code, not the generic sweeping code (or
        # no detail available for either) - fall back to the same
        # translated label sensor.xiaomi_ov42gl_e1af_status already shows,
        # from the spec's own value_list.
        for entry in status_prop.value_list:
            if entry.get('value') == status_code:
                return entry.get('description', raw_status)
        return raw_status

    # -- Ad-hoc area cleaning ("clean this area now", not a saved room or
    # a permanent restricted zone) ----------------------------------------

    async def _async_setup_area_sweep_entities(self):
        action = self._miot_service.get_action('start_zone_sweep')
        if not action:
            return
        add_numbers = self.device.entry.adders.get('number')
        add_selects = self.device.entry.adders.get('select')
        add_buttons = self.device.entry.adders.get('button')
        if not (add_numbers and add_buttons):
            return

        from .number import NumberSubEntity
        from .button import ButtonSubEntity

        self._area_sweep_action = action
        self._pending_areas = []

        coord_option = {'min': -20000, 'max': 20000, 'step': 10, 'native_value': 0}
        new_numbers = []
        for key, label in (
            ('area_x1', 'Area X1'), ('area_y1', 'Area Y1'),
            ('area_x2', 'Area X2'), ('area_y2', 'Area Y2'),
        ):
            self._subs[key] = NumberSubEntity(self, key, option={
                **coord_option,
                'name': f'{self.device_name} {label}',
            })
            new_numbers.append(self._subs[key])
        add_numbers(new_numbers, update_before_add=False)

        if add_selects:
            self._subs['areas_queued'] = _StagingSelect(self, 'areas_queued', option={
                'name': f'{self.device_name} Areas Queued',
                'options_getter': lambda: describe_areas(self._pending_areas) or ['(none)'],
            })
            add_selects([self._subs['areas_queued']], update_before_add=False)

        new_buttons = []
        self._subs['add_area'] = ButtonSubEntity(self, 'add_area', option={
            'name': f'{self.device_name} Add Area',
            'async_press_action': self._async_add_area,
        })
        new_buttons.append(self._subs['add_area'])
        self._subs['clear_areas'] = ButtonSubEntity(self, 'clear_areas', option={
            'name': f'{self.device_name} Clear Areas',
            'async_press_action': self._async_clear_areas,
        })
        new_buttons.append(self._subs['clear_areas'])
        self._subs['clean_areas'] = ButtonSubEntity(self, 'clean_areas', option={
            'name': f'{self.device_name} Clean Areas Now',
            'async_press_action': self._async_clean_areas,
        })
        new_buttons.append(self._subs['clean_areas'])
        add_buttons(new_buttons, update_before_add=False)

    def _area_numbers(self):
        return (
            self._subs['area_x1'].native_value,
            self._subs['area_y1'].native_value,
            self._subs['area_x2'].native_value,
            self._subs['area_y2'].native_value,
        )

    async def _async_add_area(self, **kwargs):
        x1, y1, x2, y2 = self._area_numbers()
        if x1 == x2 and y1 == y2:
            raise HomeAssistantError('Set two different points (Area X1/Y1/X2/Y2) before adding')
        try:
            self._pending_areas = build_area_list(self._pending_areas, x1, y1, x2, y2)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc

        # Reset the staging inputs so the editor is ready for the next area.
        for key in ('area_x1', 'area_y1', 'area_x2', 'area_y2'):
            entity = self._subs[key]
            entity._attr_native_value = 0
            entity.async_write_ha_state()
        return True

    async def _async_clear_areas(self, **kwargs):
        self._pending_areas = []
        return True

    async def _async_clean_areas(self, **kwargs):
        if not self._pending_areas:
            raise HomeAssistantError(f'No areas queued - add up to {MAX_AREAS} with "Add Area" first')
        payload = area_sweep_payload(self._pending_areas)
        result = await self.async_call_action(self._area_sweep_action, [json.dumps(payload)])
        if not result or not result.is_success:
            raise HomeAssistantError(f'Failed to start area sweep: {result.error if result else "no response"}')
        # This is "clean now and forget", not a persistent config like
        # zones - nothing to keep around after a successful send.
        self._pending_areas = []
        return True

    # -- Map camera layer toggles -------------------------------------------
    # Pure in-memory switches (no MIoT property backing them - there's
    # nothing to read from the device, the map image is rendered locally
    # from data camera.py already reads off the device's map coordinator).
    # camera.py reads these by entity_id via hass.states.get(...) rather
    # than through self._subs directly, since the camera is a separate
    # entity in a separate platform file - same fail-open default
    # (missing/unknown == show the layer) as the input_boolean-based
    # version this replaces. entity_id is device-prefixed (see
    # entity_id_prefix below) so camera.py's lookup - built with the same
    # prefix - always finds this vacuum's own toggles, not another H50
    # Pro's.

    MAP_DISPLAY_TOGGLES = (
        ('map_show_base', 'Map Show Charging Station'),
        ('map_show_robot', 'Map Show Robot Position'),
        ('map_show_zones', 'Map Show Zones And Walls'),
    )

    async def _async_setup_map_display_toggles(self):
        if not self._miot_service.spec.get_service('vacuum_map'):
            return
        add_switches = self.device.entry.adders.get('switch')
        if not add_switches:
            return
        new_switches = []
        for sub, label in self.MAP_DISPLAY_TOGGLES:
            self._subs[sub] = _StagingSwitch(self, sub, option={
                'name': f'{self.device_name} {label}',
                'entity_id': f'{self.entity_id_prefix}_{sub}',
                'is_on': True,
            })
            new_switches.append(self._subs[sub])
        add_switches(new_switches, update_before_add=False)
