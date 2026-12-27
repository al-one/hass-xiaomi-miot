"""Support for Xiaomi vacuums."""
import asyncio
import json
import logging
from datetime import timedelta
from math import isfinite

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
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.template import Template
from jinja2 import TemplateSyntaxError, nodes as jinja_nodes

from . import (
    DOMAIN,
    CONF_MODEL,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    MiotEntity,
    MIOT_LOCAL_MODELS,
    async_setup_config_entry,
    bind_services_to_entries,
)
from .core.utils import DeviceException
from .core.miot_spec import (
    MiotSpec,
    MiotService,
)
from .core.vacuum_map import MAP_FETCH_SKIPPED, VacuumMapSource, vacuum_map_cloud_scope

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'
SCAN_INTERVAL = timedelta(seconds=60)

SERVICE_TO_METHOD = {}

_WORKING = {VacuumActivity.CLEANING, VacuumActivity.RETURNING}
_CLEAN_AREA_FEATURE = getattr(VacuumEntityFeature, 'CLEAN_AREA', None)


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
    _map_name_action = None
    _map_name_action_params = None
    _map_request_generation = 0
    _map_requested_key = None
    _room_source = None
    _room_property = None
    _room_action = None
    _room_action_params = None
    _rooms_template = None
    _room_clean_action = None
    _room_clean_param_items = None
    _room_segments_cache = None
    _room_segments_key = None
    _room_segments_prefix = None

    def __init__(self, config: dict, miot_service: MiotService):
        super().__init__(miot_service, config=config, logger=_LOGGER)

        self._prop_power = miot_service.get_property('on', 'power')
        self._prop_status = miot_service.get_property('status')
        self._act_start = miot_service.get_action('start_sweep', 'start_mop')
        self._act_pause = miot_service.get_action('pause_sweeping', 'pause')
        self._act_stop = miot_service.get_action('stop_sweeping')
        if stop_name := self.custom_config('vacuum_stop_action'):
            if stop_action := self._find_spec_action(stop_name):
                self._act_stop = stop_action
            else:
                _LOGGER.warning('vacuum_stop_action not found in MIoT spec: %s', stop_name)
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
            if self._find_spec_property(prop_name) is not None:
                source = 'property'
            else:
                _LOGGER.warning('vacuum_room_property not found in MIoT spec: %s', prop_name)
            if room_action_name and self._find_spec_action(room_action_name) is None:
                _LOGGER.warning('vacuum_room_action not found in MIoT spec: %s', room_action_name)
                source = None
        elif room_action_name:
            if self._find_spec_action(room_action_name) is not None:
                source = 'action'
            else:
                _LOGGER.warning('vacuum_room_action not found in MIoT spec: %s', room_action_name)
        elif (clean_action_name or rooms_template) and self.custom_config('vacuum_map_type') == 'interim_file':
            map_name = self.custom_config('vacuum_map_name')
            if isinstance(map_name, str) and map_name.strip():
                raw_map_action = self.custom_config('vacuum_map_name_action')
                map_action_name, _ = self._parse_action_spec(raw_map_action)
                if not raw_map_action or (map_action_name and self._find_spec_action(map_action_name) is not None):
                    source = 'vacuum_map'

        self._room_source = source
        self._room_property = prop_name
        self._room_action = room_action_name
        self._room_action_params = room_action_params
        self._rooms_template = rooms_template if isinstance(rooms_template, str) and rooms_template.strip() else None
        self._room_clean_action = clean_action_name
        self._room_clean_param_items = clean_action_params

        clean_action_exists = False
        if clean_action_name:
            clean_action_exists = self._find_spec_action(clean_action_name) is not None
            if not clean_action_exists:
                _LOGGER.warning('vacuum_room_clean_action not found in MIoT spec: %s', clean_action_name)

        can_use_room_source = bool(self._room_source)
        if self._room_source == 'vacuum_map':
            can_use_room_source = self.device.cloud is not None
        if _CLEAN_AREA_FEATURE is not None:
            if can_use_room_source and clean_action_exists:
                self._supported_features |= _CLEAN_AREA_FEATURE
            else:
                self._supported_features &= ~_CLEAN_AREA_FEATURE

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
            value = out[0]
            if isinstance(value, dict) and 'piid' in value:
                value = value.get('value')
            return MiotVacuumEntity._parse_maybe_json(value)
        return out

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

    def _room_map_property(self, action=None):
        if self._room_source == 'property' and self.custom_config('vacuum_map_id') is not None:
            return None
        if self._room_source == 'property':
            return self._find_spec_property('cur_map_id')
        if (self._room_source != 'action' or self._room_action_params is not None
                or self._room_action.replace('-', '_') != 'get_map_room_list'):
            return None
        if action is None:
            action = self._find_spec_action(self._room_action)
        service = getattr(action, 'service', None)
        prop = service.get_property('cur_map_id') if service else None
        return prop if prop and prop.iid in action.ins else None

    @staticmethod
    def _room_map_prefix(map_id):
        if type(map_id) in (str, int) and map_id != '':
            return f'map:{json.dumps(map_id)}:'
        return None

    async def _async_read_room_map_id(self, prop):
        results = await self.async_get_properties(
            {prop.full_name: {'siid': prop.siid, 'piid': prop.iid}},
            update_entity=False,
        )
        return results.get(prop.full_name)

    def _extract_map_id_attr_names(self, tpl_str: str) -> list[str] | None:
        try:
            tree = Template(tpl_str, self.hass)._env.parse(tpl_str)
        except TemplateSyntaxError:
            return None
        names: list[str] = []

        def visit(node) -> bool:
            if (isinstance(node, jinja_nodes.Getitem)
                    and isinstance(node.node, jinja_nodes.Name)
                    and node.node.name == 'attrs'):
                if isinstance(node.arg, jinja_nodes.Const) and isinstance(node.arg.value, str) and node.arg.value:
                    names.append(node.arg.value)
                    return True
                return False
            if (isinstance(node, jinja_nodes.Call)
                    and isinstance(node.node, jinja_nodes.Getattr)
                    and isinstance(node.node.node, jinja_nodes.Name)
                    and node.node.node.name == 'attrs'
                    and node.node.attr == 'get'):
                if (not node.dyn_args and not node.dyn_kwargs and node.args
                        and isinstance(node.args[0], jinja_nodes.Const)
                        and isinstance(node.args[0].value, str) and node.args[0].value):
                    names.append(node.args[0].value)
                    return (all(visit(arg) for arg in node.args[1:])
                            and all(visit(kw) for kw in node.kwargs))
                return False
            if isinstance(node, jinja_nodes.Name) and node.name == 'attrs':
                return False
            return all(visit(child) for child in node.iter_child_nodes())

        return list(dict.fromkeys(names)) if visit(tree) else None

    def _room_map_id_mapping(self):
        config = self.custom_config('vacuum_map_id')
        if not isinstance(config, str) or ('{{' not in config and '{%' not in config):
            return {}
        names = self._extract_map_id_attr_names(config)
        if names is None:
            return None
        if not names:
            return {}
        mapping = {}
        spec = getattr(self._miot_service, 'spec', None)
        services = list(spec.services.values()) if spec else []
        if self._miot_service and self._miot_service not in services:
            services.insert(0, self._miot_service)
        for name in names:
            short = name.rsplit('.', 1)[-1]
            candidates = (short, short.replace('-', '_'), short.replace('_', '-'))
            prop = next(
                (p for srv in services if (p := srv.get_property(*candidates)) and p.full_name == name),
                None,
            )
            if prop is None:
                return None
            mapping[prop.full_name] = {'siid': prop.siid, 'piid': prop.iid}
        return mapping

    async def _async_configured_room_map_prefix(self, map_data=None, fresh_attrs=None):
        config = self.custom_config('vacuum_map_id')
        if config is None:
            return None
        mapping = self._room_map_id_mapping()
        if mapping is None:
            return None
        attrs = {}
        if mapping:
            fresh = fresh_attrs
            if fresh is None:
                fresh = await self.async_get_properties(mapping, update_entity=False)
            if any(fresh.get(name) is None for name in mapping):
                return None
            for name in mapping:
                attrs[name] = fresh[name]
        if isinstance(config, str) and ('{{' in config or '{%' in config):
            value = self._render_room_template(config, {
                'map_data': map_data,
                'attrs': attrs,
            })
        else:
            value = config
        if isinstance(value, str):
            value = value.strip()
        return self._room_map_prefix(value)

    async def _async_fetch_room_source(self):
        """Return the map key (None if unsupported) and raw room payload."""
        source = self._room_source
        if not source:
            return None, None
        if source == 'property' and self._room_property:
            prop_name = self._room_property
            prop = self._find_spec_property(prop_name)
            if not prop:
                return None, None
            map_prop = self._room_map_property()
            if self._room_action:
                act = self._find_spec_action(self._room_action)
                params = self._room_action_inputs(act) if act else None
                result = None
                if act and params is not None:
                    try:
                        result = await self.async_call_action(act, params)
                    except Exception as exc:
                        _LOGGER.debug('Vacuum room refresh action %s failed: %s', act.name, exc)
                if not result or getattr(result, 'code', None) != 0:
                    if self.custom_config('vacuum_map_id') is not None:
                        key = (await self._async_configured_room_map_prefix(),)
                    else:
                        key = (await self._async_read_room_map_id(map_prop),) if map_prop is not None else None
                    return key, None
            mapping = {prop.full_name: {'siid': prop.siid, 'piid': prop.iid}}
            if map_prop is not None:
                mapping[map_prop.full_name] = {'siid': map_prop.siid, 'piid': map_prop.iid}
            if self.custom_config('vacuum_map_id') is not None:
                id_mapping = self._room_map_id_mapping()
                if id_mapping is None:
                    return (None,), None
                mapping.update(id_mapping)
            results = await self.async_get_properties(mapping, update_entity=False)
            value = results.get(prop.full_name)
            if map_prop is not None:
                return (results.get(map_prop.full_name),), self._parse_maybe_json(value)
            if self.custom_config('vacuum_map_id') is not None:
                prefix = await self._async_configured_room_map_prefix(fresh_attrs=results)
                return (prefix,), self._parse_maybe_json(value)
            if value is None:
                props = getattr(self.device, 'props', None) or {}
                value = props.get(prop.full_name)
                if value is None:
                    value = props.get(prop_name)
            return None, self._parse_maybe_json(value)
        if source == 'action' and self._room_action:
            act_name = self._room_action
            act = self._find_spec_action(act_name)
            if not act:
                return None, None
            key, params = None, []
            if self._room_action_params is not None:
                params = self._room_action_inputs(act)
                if params is None:
                    return key, None
            elif map_prop := self._room_map_property(act):
                value = await self._async_read_room_map_id(map_prop)
                key = (value,)
                if self._room_map_prefix(value) is None:
                    return key, None
                params = [value]
            result = None
            try:
                result = await self.async_call_action(act, params)
            except Exception as exc:
                _LOGGER.debug('Vacuum room action %s failed: %s', act_name, exc)
            if not result or not getattr(result, 'is_success', False):
                if self.custom_config('vacuum_map_id') is not None:
                    key = (await self._async_configured_room_map_prefix(),)
                return key, None
            raw = self._extract_room_action_output(result)
            if self.custom_config('vacuum_map_id') is not None:
                key = (await self._async_configured_room_map_prefix(),)
            return key, raw
        return None, None

    def _room_action_inputs(self, act):
        if self._room_action_params is None:
            return []
        props = getattr(self.device, 'props', None) or {}
        attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
        cloud = getattr(self.device, 'cloud', None)
        return self._render_room_param_items(self._room_action_params, {
            'attrs': attrs,
            'did': str(getattr(self.device, 'did', '') or ''),
            'uid': str(getattr(cloud, 'user_id', '') or ''),
        }, action=act)

    def _room_template_attrs(self, room_data=None):
        props = getattr(self.device, 'props', None) or {}
        attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
        if self._room_source == 'property' and room_data is not None:
            prop = self._find_spec_property(self._room_property)
            if prop is not None:
                attrs[prop.full_name] = room_data
        return attrs

    @staticmethod
    def _extract_action_results(result) -> list:
        out = result.get('out') if result else None
        if not isinstance(out, list):
            return []
        items = []
        for value in out:
            if isinstance(value, dict) and 'piid' in value:
                value = value.get('value')
            items.append(MiotVacuumEntity._parse_maybe_json(value))
        return items

    async def _async_vacuum_map_request(self):
        cloud = self.device.cloud
        if cloud is None or not cloud.user_id or not self.device.did or self._map_name is None:
            return None
        if self._map_name_action is None:
            return None if self.custom_config('vacuum_map_name_action') else self._vacuum_map_request()
        self._map_request_generation += 1
        generation = self._map_request_generation
        scope = vacuum_map_cloud_scope(cloud)
        params = None
        if self._map_name_action_params is not None:
            props = getattr(self.device, 'props', None) or {}
            attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
            params = self._render_room_param_items(self._map_name_action_params, {
                'attrs': attrs,
                'did': str(getattr(self.device, 'did', '') or ''),
                'uid': str(getattr(cloud, 'user_id', '') or ''),
            }, action=self._map_name_action)
            if params is None:
                if generation == self._map_request_generation:
                    self._map_requested_key = None
                return None
        try:
            if params is not None:
                result = await self.async_call_action(self._map_name_action, params)
            else:
                result = await self.async_call_action(self._map_name_action)
        except Exception as exc:
            _LOGGER.debug('Vacuum map name action failed: %s', exc)
            if generation == self._map_request_generation:
                self._map_requested_key = None
            return None
        if generation != self._map_request_generation:
            return None
        if (not result or getattr(result, 'code', None) != 0
                or self.device.cloud is not cloud
                or vacuum_map_cloud_scope(self.device.cloud) != scope):
            self._map_requested_key = None
            return None
        key = self._vacuum_map_request(self._extract_action_results(result))
        self._map_requested_key = key
        return key

    async def _async_current_cloud_room_map_prefix(self):
        key = await self._async_vacuum_map_request()
        if key is None:
            return None
        raw_map = await self._async_fetch_vacuum_map_object(key)
        cloud = self.device.cloud
        if cloud is not key[0] or vacuum_map_cloud_scope(cloud) != key[2:]:
            return None
        if self._map_name_action is None:
            if key != self._vacuum_map_request():
                return None
        elif self._map_requested_key != key:
            return None
        if raw_map is MAP_FETCH_SKIPPED or raw_map is None:
            return None
        return await self._async_configured_room_map_prefix(raw_map)

    async def _async_fetch_vacuum_map_object(self, key):
        source = self._map_source
        if source is None or key is None:
            return MAP_FETCH_SKIPPED
        interval = self._map_interval
        return await source.async_request(key, interval.total_seconds() if interval else 10)

    async def async_get_segments(self):
        """Return rooms exposed by the vacuum for native HA area cleaning."""
        if not self._room_source or Segment is None:
            return []
        if self._room_source == 'vacuum_map':
            generation = self._map_request_generation
            key = await self._async_vacuum_map_request()
            if self._map_name_action is not None and self._map_request_generation != generation + 1:
                return []
            if self._room_segments_key != key:
                self._room_segments_cache = None
                self._room_segments_key = key
                self._room_segments_prefix = None
            if key is None:
                return []
            raw_map = await self._async_fetch_vacuum_map_object(key)
            if self._map_name_action is None:
                current = key == self._vacuum_map_request()
            else:
                cloud = self.device.cloud
                current = (self._room_segments_key == key and self._map_requested_key == key
                           and cloud is key[0] and vacuum_map_cloud_scope(cloud) == key[2:])
            if not current:
                if self._room_segments_key == key:
                    self._room_segments_cache = None
                    self._room_segments_key = None
                    self._room_segments_prefix = None
                return []
            prefix = None
            if self.custom_config('vacuum_map_id') is not None:
                if raw_map is MAP_FETCH_SKIPPED or raw_map is None:
                    return []
                prefix = await self._async_configured_room_map_prefix(raw_map)
                if prefix is None:
                    return []
                if prefix != self._room_segments_prefix:
                    self._room_segments_cache = None
                    self._room_segments_prefix = prefix

            segments = None
            current_map_data = self._map_data if self._map_data_key == key else None
            if raw_map is not None and raw_map is not MAP_FETCH_SKIPPED:
                data = self._render_room_template(self._rooms_template, {
                    'room_data': raw_map,
                    'map_data': None,
                    'attrs': self._room_template_attrs(),
                }) if self._rooms_template else raw_map
                segments = self._normalize_room_segments(data)
                if segments is None and self._map_output is not None:
                    try:
                        fresh_map_data = self._map_output.async_render({'map_obj': raw_map})
                    except TemplateError:
                        fresh_map_data = None
                    if isinstance(fresh_map_data, dict):
                        data = self._render_room_template(self._rooms_template, {
                            'room_data': fresh_map_data,
                            'map_data': fresh_map_data,
                            'attrs': self._room_template_attrs(),
                        }) if self._rooms_template else fresh_map_data
                        segments = self._normalize_room_segments(data)
            if segments is None:
                if self._room_segments_cache is not None:
                    return list(self._room_segments_cache)
                if current_map_data is not None and (
                    prefix is None or await self._async_configured_room_map_prefix(current_map_data) == prefix
                ):
                    data = self._render_room_template(self._rooms_template, {
                        'room_data': current_map_data,
                        'map_data': current_map_data,
                        'attrs': self._room_template_attrs(),
                    }) if self._rooms_template else current_map_data
                    segments = self._normalize_room_segments(data)
            if segments is None:
                return []
            if prefix is not None:
                segments = [Segment(id=prefix + segment.id, name=segment.name) for segment in segments]
            self._room_segments_cache = list(segments)
            return segments
        key, raw = await self._async_fetch_room_source()
        prefix = key[0] if key is not None and self.custom_config('vacuum_map_id') is not None else (
            self._room_map_prefix(key[0]) if key is not None else None
        )
        if key is not None and prefix is None:
            return []
        if self._room_segments_key != key:
            self._room_segments_key = key
            self._room_segments_cache = None
        segments = None
        if raw is not None:
            data = self._render_room_template(self._rooms_template, {
                'room_data': raw,
                'map_data': self._map_data,
                'attrs': self._room_template_attrs(raw),
            }) if self._rooms_template else raw
            segments = self._normalize_room_segments(data)
        if segments is not None:
            if prefix is not None:
                segments = [Segment(id=prefix + segment.id, name=segment.name) for segment in segments]
            self._room_segments_cache = list(segments)
            return segments
        return list(self._room_segments_cache or [])

    async def _async_prepare_room_clean(self):
        prepare = self.custom_config('vacuum_room_clean_prepare')
        if prepare is None:
            return False
        steps = prepare if isinstance(prepare, list) else [prepare]
        operations = []
        for step in steps:
            if not isinstance(step, dict):
                raise HomeAssistantError('Invalid vacuum_room_clean_prepare: expected mapping')
            delay = step.get('delay', 0)
            if type(delay) not in (int, float) or not isfinite(delay) or delay < 0:
                raise HomeAssistantError('Invalid vacuum_room_clean_prepare: invalid delay')
            has_prop = 'property' in step
            has_act = 'action' in step
            if has_prop == has_act:
                raise HomeAssistantError('Invalid vacuum_room_clean_prepare: expected property or action')
            ignore_error = step.get('ignore_error', False)
            if type(ignore_error) is not bool or (ignore_error and not has_act):
                raise HomeAssistantError('Invalid vacuum_room_clean_prepare: ignore_error is only for actions')
            if has_prop:
                name = step.get('property')
                if not isinstance(name, str) or not name.strip() or 'value' not in step:
                    raise HomeAssistantError('Invalid vacuum_room_clean_prepare: expected property and value')
                prop = self._find_spec_property(name.strip())
                if prop is None:
                    raise HomeAssistantError(f'Room cleaning preparation property not found: {name}')
                operations.append((self.async_set_miot_property, (prop.siid, prop.iid, step['value']), delay, False))
            else:
                name = step.get('action')
                if not isinstance(name, str) or not name.strip():
                    raise HomeAssistantError('Invalid vacuum_room_clean_prepare: expected action name')
                act = self._find_spec_action(name.strip())
                if act is None:
                    raise HomeAssistantError(f'Room cleaning preparation action not found: {name}')
                params = step.get('params')
                if params is not None and not isinstance(params, list):
                    raise HomeAssistantError('Invalid vacuum_room_clean_prepare: action params must be a list')
                expected = len(act.ins)
                actual = len(params) if params is not None else 0
                if actual != expected:
                    raise HomeAssistantError(
                        f'Room cleaning preparation action {name} expects {expected} parameters, got {actual}'
                    )
                operations.append((self.async_call_action, (act, params), delay, ignore_error))

        for call, args, delay, ignore_error in operations:
            try:
                prepared = await call(*args)
            except Exception:
                if not ignore_error:
                    raise
                prepared = None
            if not prepared or not prepared.is_success:
                if not ignore_error:
                    reason = (prepared.error or prepared.spec_error) if prepared else 'no response'
                    raise HomeAssistantError(f'Failed to prepare room sweep: {reason}')
                _LOGGER.debug('Ignoring failed vacuum room preparation action: %s', args[0].name)
            elif delay:
                await asyncio.sleep(delay)
        return bool(operations)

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
        map_prop = self._room_map_property()
        map_config = self.custom_config('vacuum_map_id')
        if map_prop is not None or map_config is not None:
            if self._room_source == 'vacuum_map' and map_config is not None:
                prefix = await self._async_current_cloud_room_map_prefix()
            elif map_config is not None:
                prefix = await self._async_configured_room_map_prefix()
            else:
                prefix = self._room_map_prefix(await self._async_read_room_map_id(map_prop))
            if prefix is None or any(not sid.startswith(prefix) or len(sid) == len(prefix) for sid in ids):
                raise HomeAssistantError('Cannot verify requested rooms on the current map; check the map and area mappings')
            ids = [sid[len(prefix):] for sid in ids]
        ctx = {'area_ids': ids, 'segment_ids': ids}
        if self._room_clean_param_items is not None:
            params = self._render_room_param_items(self._room_clean_param_items, ctx, action=act)
            if not isinstance(params, list):
                raise HomeAssistantError('Invalid vacuum_room_clean_action params template result')
        else:
            params = [','.join(ids)]
        prepared = await self._async_prepare_room_clean()
        if prepared and (map_prop is not None or map_config is not None):
            if self._room_source == 'vacuum_map' and map_config is not None:
                current = await self._async_current_cloud_room_map_prefix()
            elif map_config is not None:
                current = await self._async_configured_room_map_prefix()
            else:
                current = self._room_map_prefix(await self._async_read_room_map_id(map_prop))
            if current != prefix:
                raise HomeAssistantError('Cannot verify requested rooms on the current map; check the map and area mappings')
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
        raw_action = self.custom_config('vacuum_map_name_action')
        action_name, action_params = self._parse_action_spec(raw_action)
        self._map_name_action = self._find_spec_action(action_name) if action_name else None
        self._map_name_action_params = action_params
        if raw_action and self._map_name_action is None:
            _LOGGER.warning('vacuum_map_name_action not found in MIoT spec: %s', action_name or raw_action)
            return False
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
        source = self._map_source = VacuumMapSource.for_device(self.device, self.hass)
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
            if self._map_source.users == 1 and not getattr(self.device, 'vacuum_map_coordinator', None):
                self._map_source.clear()
            self._publish_vacuum_map(None)
        elif not working and self._map_data is not None:
            if self._map_name_action is None:
                stale = self._map_data_key != self._vacuum_map_request()
            else:
                cloud = self.device.cloud
                stale = (self._map_data_key is None or cloud is not self._map_data_key[0]
                         or vacuum_map_cloud_scope(cloud) != self._map_data_key[2:])
            if stale:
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
        self._map_request_generation += 1
        self._map_requested_key = None
        self._map_epoch += 1
        self._map_data = None
        self._map_data_key = None
        source.users -= 1
        if not source.users and not getattr(self.device, 'vacuum_map_coordinator', None):
            source.clear()
            self.device._vacuum_map_source = None

    def _vacuum_map_request(self, action_results=()):
        cloud = self.device.cloud
        if cloud is None or not cloud.user_id or not self.device.did or self._map_name is None:
            return None
        props = self.device.props
        attrs = {k: v for k, v in props.items() if not k.endswith('.error') and f'{k}.error' not in props}
        try:
            name = self._map_name.async_render({
                'attrs': attrs,
                'uid': str(cloud.user_id or ''),
                'did': str(self.device.did or ''),
                'action_results': list(action_results),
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

        generation = self._map_request_generation
        key = await self._async_vacuum_map_request()
        if not can_publish():
            return
        if self._map_name_action is not None and (
                self._map_request_generation != generation + 1 or self._map_requested_key != key):
            return
        if self._map_data_key != key:
            self._publish_vacuum_map(None)
        if key is None:
            return
        obj = await self._async_fetch_vacuum_map_object(key)
        if obj is MAP_FETCH_SKIPPED or not can_publish():
            return
        if self._map_name_action is not None and self._map_requested_key != key:
            return
        result = None
        if self._map_name_action is None:
            current = key == self._vacuum_map_request()
        else:
            cloud = self.device.cloud
            current = cloud is key[0] and vacuum_map_cloud_scope(cloud) == key[2:]
        if obj is not None and current:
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
            if self.device.local is None:
                self._supported_features &= ~_CLEAN_AREA_FEATURE
            else:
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

    async def get_room_mapping(self, *, resolve_names=True):
        if not self.miot_device:
            return None
        try:
            rooms = await self.miot_device.async_send('get_room_mapping')
            if not isinstance(rooms, list):
                return None
            if not resolve_names:
                return rooms
            if rooms:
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

    @staticmethod
    def _current_miio_rooms(rooms):
        for row in rooms or ():
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            number, room_id = row[:2]
            if type(number) is not int or type(room_id) not in (int, str) or not room_id:
                continue
            yield f'{number}:{room_id}', number, row

    async def async_get_segments(self):
        """Return current room identities, not reusable segment numbers alone."""
        if Segment is None:
            return []
        segments = {}
        for sid, number, row in self._current_miio_rooms(await self.get_room_mapping()):
            name = str(row[2]).strip() if len(row) >= 3 else ''
            segments.setdefault(sid, Segment(id=sid, name=name or f'Room {number}'))
        return list(segments.values())

    async def _async_current_segment_numbers(self, requested):
        current = {sid: number for sid, number, _ in self._current_miio_rooms(
            await self.get_room_mapping(resolve_names=False),
        )}
        if any(sid not in current for sid in requested):
            raise HomeAssistantError('Cannot verify requested rooms on the current map; check the map and area mappings')
        return list(dict.fromkeys(current[sid] for sid in requested))

    async def async_clean_segments(self, segment_ids, **kwargs):
        """Clean the specified Roborock segments."""
        if not segment_ids:
            return
        requested = list(dict.fromkeys(segment_ids))
        segments = await self._async_current_segment_numbers(requested)
        if self.state == VacuumActivity.CLEANING:
            await self.async_pause()
            await asyncio.sleep(1)
            segments = await self._async_current_segment_numbers(requested)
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

