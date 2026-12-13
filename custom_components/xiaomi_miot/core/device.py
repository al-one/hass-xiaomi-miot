import logging
import copy
import re
import json
import time
from typing import TYPE_CHECKING, Optional, Callable
from datetime import datetime, timedelta, timezone
from functools import cached_property
import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import TemplateError
from homeassistant.const import CONF_HOST, CONF_TOKEN, CONF_MODEL, CONF_USERNAME, EntityCategory
from homeassistant.util import dt
from homeassistant.components import persistent_notification
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.device_registry as dr

from .const import (
    DOMAIN,
    DEVICE_CUSTOMIZES,
    GLOBAL_CONVERTERS,
    MIOT_LOCAL_MODELS,
    DEFAULT_NAME,
    CONF_CONN_MODE,
    DEFAULT_CONN_MODE,
)
from .hass_entry import HassEntry
from .hass_entity import XEntity, BasicEntity, convert_unique_id
from .converters import (
    BaseConv, InfoConv, MiotPropConv,
    MiotPropValueConv, MiotActionConv,
    AttrConv, MiotTargetPositionConv, MiotTimePropConv,
)
from .coordinator import DataCoordinator
from .miot_spec import MiotSpec, MiotProperty, MiotResults, MiotResult
from .miio2miot import Miio2MiotHelper
from .mini_miio import AsyncMiIO
from .xiaomi_cloud import MiotCloud, MiCloudException
from .utils import (
    CustomConfigHelper,
    get_customize_via_model,
    get_value,
    DeviceException,
    is_offline_exception,
    normalize_power_cost_value,
    power_cost_decreased,
    parse_power_cost_records,
    power_cost_record_dates,
    power_cost_period,
    update_attrs_with_suffix,
)
from .templates import template

if TYPE_CHECKING:
    from . import BasicEntity

# Public Mi Home iOS client key required by the pet-feeder eco and consumables APIs.
MIHOME_IOS_ACCESS_KEY = 'IOS00026747c5acafc2'
PET_FEEDER_CLOUD_INTERVAL_SECONDS = 300
PET_FEEDER_CONSUMABLES_INTERVAL_HOURS = 6

InfoConverter = InfoConv().with_option(
    icon='mdi:information',
    device_class='update',
    entity_category=EntityCategory.DIAGNOSTIC,
)

LOCAL_FAILS_THRESHOLD = 3
LOCAL_BACKOFF_SECONDS = 300
LOCAL_BACKOFF_MAX_SECONDS = 1800
LOCAL_POLL_TRIES = 1
LOCAL_POLL_TIMEOUT = 3


class DeviceInfo:
    def __init__(self, data: dict):
        self.data = data

    def get(self, key, default=None):
        return self.data.get(key, default)

    @property
    def did(self):
        return self.data.get('did', '')

    @cached_property
    def unique_id(self):
        if mac := self.mac:
            return dr.format_mac(mac).lower()
        return self.did

    @property
    def name(self):
        return self.data.get('name') or DEFAULT_NAME

    @cached_property
    def model(self):
        return self.miio_info.model or ''

    @cached_property
    def mac(self):
        return self.data.get('mac') or self.miio_info.mac_address or ''

    @property
    def host(self):
        return self.data.get('localip') or self.data.get(CONF_HOST) or ''

    @property
    def token(self):
        if token := self.data.get(CONF_TOKEN):
            try:
                # For Yi cameras and similar devices, the top-level token may not be valid hex
                # Check if token is valid hexadecimal, otherwise try extra.token
                bytes.fromhex(token)
                return token
            except ValueError:
                pass
        extra = self.data.get('extra') or {}
        if token := extra.get('token', ''):
            try:
                bytes.fromhex(token)
                return token
            except ValueError:
                pass
        return self.miio_info.token

    @cached_property
    def pid(self):
        pid = self.data.get('pid')
        if pid is not None:
            try:
                pid = int(pid)
            except Exception:
                pid = None
        return pid

    @property
    def urn(self):
        return self.data.get('urn') or self.data.get('spec_type') or ''

    @property
    def parent_id(self):
        return self.data.get('parent_id', '')

    @property
    def extra(self):
        return self.data.get('extra') or {}

    @cached_property
    def firmware_version(self):
        return self.miio_info.firmware_version

    @cached_property
    def hardware_version(self):
        return self.miio_info.hardware_version

    @cached_property
    def home_name(self):
        return self.data.get('home_name', '')

    @cached_property
    def room_name(self):
        return self.data.get('room_name', '')

    @cached_property
    def home_room(self):
        return f'{self.home_name} {self.room_name}'.strip()

    @cached_property
    def miio_info(self):
        info = self.data
        data = info.get('miio_info') or {
            'ap':     {'ssid': info.get('ssid'), 'bssid': info.get('bssid'), 'rssi': info.get('rssi')},
            'netif':  {'localIp': self.host, 'gw': '', 'mask': ''},
            'fw_ver': self.extra.get('fw_version', ''),
            'hw_ver': info.get('hw_ver', ''),
            'mac':    info.get('mac', ''),
            'model':  info.get(CONF_MODEL, ''),
            'token':  info.get(CONF_TOKEN, ''),
        }
        return MiioInfo(data)


class Device(CustomConfigHelper):
    spec: Optional['MiotSpec'] = None
    cloud: Optional['MiotCloud'] = None
    local: Optional['MiotDevice'] = None
    miio2miot: Optional['Miio2MiotHelper'] = None
    available = True
    miot_entity = None
    miot_results = None
    _local_fails = 0
    _local_state = None
    _local_backoff_until = 0
    _cloud_fails = 0
    _cloud_state = None
    _cloud_chunk_fails: dict[str, int] | None = None
    _lan_check_fails = 0
    _proxy_device = None
    _miot_mapping = None
    _exclude_miot_services = None
    _exclude_miot_properties = None
    _unreadable_properties = None
    _unsub_purge = None

    def __init__(self, info: DeviceInfo, entry: HassEntry):
        self.data = {}
        self.info = info
        self.hass = entry.hass
        self.entry = entry
        self.cloud = entry.cloud
        self.props: dict = {}
        self.entities: dict[str, 'BasicEntity'] = {}
        self.listeners: list[Callable] = []
        self.converters: list[BaseConv] = []
        self.coordinators: list[DataCoordinator] = []
        self.main_coordinators: list[DataCoordinator] = []
        self.vacuum_map_coordinator: Optional[DataCoordinator] = None
        self._local_fails = 0
        self._local_state = None
        self._local_backoff_until = 0
        self.log = logging.getLogger(f'{__name__}.{self.model}')
        self._cloud_chunk_fails = {}

    async def async_init(self):
        if not self.cloud_only:
            self.local = MiotDevice.from_device(self)
        # must be set before get_spec(), which builds the converters
        self._exclude_miot_services = self.custom_config_list('exclude_miot_services', [])
        self._exclude_miot_properties = self.custom_config_list('exclude_miot_properties', [])
        self._unreadable_properties = self.custom_config_bool('unreadable_properties')
        spec = await self.get_spec()
        if spec and self.local and not self.cloud_only:
            self.miio2miot = Miio2MiotHelper.from_model(self.hass, self.model, spec)
            mps = self.custom_config_list('miio_properties')
            if mps and self.miio2miot:
                self.miio2miot.extend_miio_props(mps)

        if self.info.pid not in [18]:
            """ not proxy device """
        elif parent := await self.get_parent_device():
            if parent.use_local:
                self.local = parent.local
                self._proxy_device = parent if self.local else None
                self.log.info('Proxy local device: %s', self.local)

        if not self.coordinators:
            await self.init_coordinators()

        if not self._unsub_purge:
            self._unsub_purge = async_track_time_interval(self.hass, self.async_purge_entities, timedelta(hours=12))

    async def async_refresh_local_device(self):
        """Refresh a local device whose cloud-reported address may have changed."""
        if not self.cloud or not self.info.did or not self.local or self._proxy_device:
            return False

        old_host = self.info.host
        old_token = self.info.token
        info = await self.entry.get_cloud_device(did=self.info.did, renew=True)
        if not info:
            return False

        new_info = DeviceInfo({**self.info.data, **info})
        if not new_info.host:
            return False
        if new_info.host == old_host and new_info.token == old_token:
            return False

        old_info = self.info
        self.info = new_info
        local = MiotDevice.from_device(self)
        if not local:
            self.info = old_info
            return False
        self.local = local
        self._local_fails = 0
        self._local_state = None
        self._local_backoff_until = 0
        self.log.warning(
            '%s: Refreshed local connection after address or token changed: %s -> %s',
            self.name,
            old_host,
            self.info.host,
        )
        return True

    async def async_unload(self, *, unload_spec=True):
        for coo in self.coordinators:
            await coo.async_shutdown()

        self.coordinators.clear()
        self.main_coordinators.clear()

        # A registry disable retains entities and their converters/spec references.
        # Only final unload should invalidate their shared specification cache.
        if unload_spec:
            self.spec = None
            self.hass.data[DOMAIN].setdefault('miot_specs', {}).pop(self.model, None)

        if self._unsub_purge:
            self._unsub_purge()
            self._unsub_purge = None

    @cached_property
    def did(self):
        return self.info.did

    @property
    def name(self):
        return self.info.name

    @cached_property
    def model(self):
        return self.info.model

    @cached_property
    def name_model(self):
        return f'{self.name}({self.model})'

    @cached_property
    def unique_id(self):
        if self.entry.get_config(CONF_TOKEN):
            return self.info.unique_id
        return f'{self.info.unique_id}-{self.entry.id}'

    @cached_property
    def app_link(self):
        uid = self.cloud.user_id if self.cloud else ''
        if not self.did:
            return ''
        return f'mihome://device?uid={uid}&did={self.did}'

    @property
    def conn_mode(self):
        if not self.entry.get_config(CONF_USERNAME):
            return 'local'
        return self.entry.get_config(CONF_CONN_MODE) or DEFAULT_CONN_MODE

    @property
    def local_only(self):
        return self.conn_mode == 'local'

    @property
    def cloud_only(self):
        return self.conn_mode == 'cloud'

    @property
    def sw_version(self):
        swv = self.info.firmware_version
        if self.info.hardware_version:
            swv = f'{swv}@{self.info.hardware_version}'
        updater = self.data.get('updater')
        emoji = {
            'local': '🛜',
            'cloud': '☁️',
        }.get(updater)
        if emoji:
            swv = f'{swv} {emoji}'
        elif updater:
            swv = f'{swv} ({updater})'
        return swv

    @property
    def identifiers(self):
        return {(DOMAIN, self.unique_id)}

    @property
    def connections(self):
        connections = set()

        if mac := self.info.mac:
            connections.add(
                (dr.CONNECTION_NETWORK_MAC, mac)
            )

        return connections

    @property
    def hass_device_info(self):
        device_info = {
            'identifiers': self.identifiers,
            'connections': self.connections,
            'name': self.name,
            'model': self.model,
            'manufacturer': (self.model or 'Xiaomi').split('.', 1)[0],
            'sw_version': self.sw_version,
            'suggested_area': self.info.room_name,
            'configuration_url': f'https://home.miot-spec.com/s/{self.model}',
        }
        if self._proxy_device:
            dev_reg = dr.async_get(self.hass)
            if hasattr(dev_reg, 'async_get_device_by_identifier'):
                if parent := self._proxy_device.hass_device:
                    device_info['via_device_id'] = parent.id
            else:
                device_info['via_device'] = next(iter(self._proxy_device.identifiers))
        return device_info

    @property
    def customizes(self):
        return get_customize_via_model(self.model)

    def custom_config(self, key=None, default=None):
        cfg = self.customizes
        return cfg if key is None else cfg.get(key, default)

    @cached_property
    def extend_miot_specs(self):
        if self.cloud_only:
            # only for local mode
            return None
        ext = self.custom_config('extend_miot_specs')
        if ext and isinstance(ext, str):
            ext = DEVICE_CUSTOMIZES.get(ext, {}).get('extend_miot_specs')
        else:
            ext = self.custom_config_list('extend_miot_specs')
        if ext and isinstance(ext, list):
            return ext
        return None

    async def get_spec(self) -> Optional[MiotSpec]:
        if self.spec:
            return self.spec

        dat = self.hass.data[DOMAIN].setdefault('miot_specs', {})
        obj = dat.get(self.model)
        if not obj:
            trans_options = self.custom_config_bool('trans_options', self.entry.get_config('trans_options'))
            urn = await self.get_urn()
            obj = await MiotSpec.async_from_type(self.hass, urn, trans_options=trans_options)
            dat[self.model] = obj
        if obj:
            self.spec = copy.copy(obj)
            if not self.cloud_only:
                if ext := self.extend_miot_specs:
                    self.spec.extend_specs(services=ext)
            self.init_converters()
        return self.spec

    async def get_urn(self):
        urn = self.custom_config('miot_type')
        if not urn:
            urn = self.info.urn
        if not urn:
            urn = await MiotSpec.async_get_model_type(self.hass, self.model)
            self.info.data['urn'] = urn
        return urn

    @property
    def hass_device(self):
        dev_reg = dr.async_get(self.hass)
        if hasattr(dev_reg, 'async_get_device_by_identifier'):
            return dev_reg.async_get_device_by_identifier(
                next(iter(self.identifiers)), self.entry.id
            )
        return dev_reg.async_get_device(self.identifiers)

    @property
    def hass_device_disabled(self):
        if dev := self.hass_device:
            return dev.disabled_by
        return None

    def add_converter(self, conv: BaseConv, force=False):
        if conv in self.converters:
            return
        if not force and self.find_converter(conv.full_name):
            self.log.info('Converter for %s already exists. Ignored.', conv.full_name)
            return
        self.converters.append(conv)

    def add_converter_by_property(self, prop: MiotProperty, domain=None, option=None, cls=None, **kwargs):
        if not cls:
            cls = MiotPropConv
        conv = cls(prop.full_name, domain=domain, prop=prop, **kwargs)
        if option:
            conv.with_option(**option)
        self.add_converter(conv)
        return conv

    def find_converter(self, full_name):
        for c in self.converters:
            if c.full_name == full_name:
                return c
        return None

    def init_converters(self):
        self.add_converter(InfoConverter)
        self.dispatch_info()

        if not self.spec:
            return

        custom_converters = self.custom_config('converters')
        base_converters = (
            GLOBAL_CONVERTERS
            if custom_converters is None
            else custom_converters
        )
        appends = self.custom_config_list('append_converters') or []
        for cfg in [*base_converters, *appends]:
            cls = cfg.get('class')
            kwargs = cfg.get('kwargs', {})
            if services := cfg.get('services'):
                for service in self.spec.get_services(*services, excludes=self._exclude_miot_services):
                    conv = None
                    if cls and hasattr(cls, 'service'):
                        conv = cls(service=service, **kwargs)
                        if not getattr(conv, 'prop', None) and getattr(conv, 'main_props', None):
                            self.log.info('Converter has no main props: %s', conv)
                            conv = None
                        elif exists := self.find_converter(conv.full_name):
                            conv = exists  # for append_converters
                        else:
                            self.add_converter(conv, True)
                            self.log.debug('Add converter: %s', conv)

                    for pc in cfg.get('converters') or []:
                        if not (names := pc.get('props')):
                            continue
                        only_format = pc.get('only_format')
                        exclude_format = pc.get('exclude_format')
                        for p in names:
                            if '.' in p or pc.get('all_services'):
                                props = self.spec.get_properties(p, only_format=only_format, exclude_format=exclude_format)
                            else:
                                props = service.get_properties(p, only_format=only_format, exclude_format=exclude_format)
                            if not props:
                                continue
                            for prop in props:
                                attr = pc.get('attr', prop.full_name)
                                c = pc.get('class', MiotPropConv)
                                d = pc.get('domain', None)
                                ac = c(attr, domain=d, prop=prop, desc=pc.get('desc'))
                                self.add_converter(ac)
                                self.log.debug('Add converter: %s', [ac, pc])
                                if conv and ac.full_name not in conv.attrs:
                                    conv.attrs.append(ac.full_name)

        for d in [
            'button', 'sensor', 'binary_sensor', 'switch', 'number', 'select', 'text',
            'time', 'number_select', 'scanner', 'target_position',
        ]:
            pls = self.custom_config_list(f'{d}_properties') or []
            if not pls:
                continue
            for prop in self.spec.get_properties(*pls):
                if d == 'number_select':
                    if prop.value_range:
                        d = 'number'
                    elif prop.value_list:
                        d = 'select'
                    else:
                        self.log.warning(f'Unsupported customize entity: %s for %s', d, prop.full_name)
                        continue
                platform = {
                    'scanner': 'device_tracker',
                    'tracker': 'device_tracker',
                    'target_position': 'cover',
                }.get(d) or d
                if platform == 'button':
                    if prop.value_list:
                        for pv in prop.value_list:
                            val = pv.get('value')
                            des = pv.get('description') or val
                            attr = f'{prop.full_name}-{val}'
                            conv = MiotPropValueConv(attr, platform, prop=prop, value=val, description=des)
                            self.add_converter(conv)
                    elif prop.is_bool:
                        conv = MiotPropValueConv(prop.full_name, platform, prop=prop, value=True)
                        self.add_converter(conv)
                elif platform == 'number' and not prop.value_range:
                    self.log.warning(f'Unsupported customize entity: %s for %s', platform, prop.full_name)
                    continue
                elif d == 'target_position' and not prop.value_range:
                    self.log.warning(f'Unsupported customize entity: %s for %s', d, prop.full_name)
                    continue
                else:
                    conv_cls = {
                        'target_position': MiotTargetPositionConv,
                        'time': MiotTimePropConv,
                    }.get(d) or MiotPropConv
                    conv = conv_cls(prop.full_name, platform, prop=prop)
                    conv.with_option(
                        entity_type=None if platform == d else d,
                    )
                    self.add_converter(conv)

        for d in ['button', 'text', 'select']:
            als = self.custom_config_list(f'{d}_actions') or []
            if not als:
                continue
            for srv in self.spec.services.values():
                for action in srv.get_actions(*als):
                    self.add_converter(MiotActionConv(action.full_name, d, action=action))

        for d in ['sensor', 'binary_sensor']:
            for attr in self.custom_config_list(f'{d}_attributes') or []:
                self.add_converter(AttrConv(attr, d))

    async def init_coordinators(self):
        if dby := self.hass_device_disabled:
            self.log.debug('Device disabled by: %s', dby)
            return

        interval = 60
        interval = self.entry.get_config('scan_interval') or interval
        interval = self.custom_config_integer('interval_seconds') or interval
        lst = await self.init_miot_coordinators(interval)
        if self.cloud_statistics_commands:
            lst.append(
                DataCoordinator(self, self.update_cloud_statistics, update_interval=timedelta(seconds=interval*10)),
            )
        if self.miio_cloud_records:
            seconds = self.custom_config_integer('miio_cloud_records_interval') or interval*10
            lst.append(
                DataCoordinator(self, self.update_miio_cloud_records, update_interval=timedelta(seconds=seconds)),
            )
        if self.miio_cloud_props:
            lst.append(
                DataCoordinator(self, self.update_miio_cloud_props, update_interval=timedelta(seconds=interval*2)),
            )
        if self.pet_feeder_cloud_apis and self.cloud:
            seconds = (
                self.custom_config_integer('pet_feeder_cloud_interval')
                or max(interval * 5, PET_FEEDER_CLOUD_INTERVAL_SECONDS)
            )
            lst.append(
                DataCoordinator(self, self.update_pet_feeder_cloud, update_interval=timedelta(seconds=seconds)),
            )
        if self.custom_miio_properties:
            lst.append(
                DataCoordinator(self, self.update_miio_props, update_interval=timedelta(seconds=interval)),
            )
        if self.custom_miio_commands:
            lst.append(
                DataCoordinator(self, self.update_miio_commands, update_interval=timedelta(seconds=interval)),
            )
        if self.vacuum_map_property and not self.custom_config_bool('disable_map_camera'):
            # Own, much slower coordinator: this downloads+decrypts a cloud
            # file (not a local miIO property poll), so it's independent of
            # the interval/chunk_coordinators tuning above. 30s matches how
            # fluidly a live cleaning session's robot position/trail update
            # without pushing so hard it risks Xiaomi cloud rate-limiting.
            # This is the single source of truth for the decoded map
            # (Device.data['vacuum_map']) - camera.py's RobotMapCamera reads
            # it via self.vacuum_map_coordinator instead of downloading its
            # own copy, so gating on the same `disable_map_camera` flag the
            # camera used to check on its own actually stops all cloud
            # polling for opted-out users, not just the camera's rendering.
            self.vacuum_map_coordinator = DataCoordinator(self, self.update_vacuum_map, update_interval=timedelta(seconds=30))
            lst.append(self.vacuum_map_coordinator)
        self.coordinators.extend(lst)

        idx = 0
        for coo in lst:
            idx += 1
            await coo.async_setup(index=idx)

    async def init_miot_coordinators(self, interval=60):
        lst = []
        if not self.spec:
            return lst

        all_mapping = {**self.miot_mapping()}
        chunks = self.custom_config_list('chunk_coordinators') or []
        if self.miio2miot:
            chunks = []

        def update_factory(mapping, notify=False, chunk_services=None):
            async def _update():
                result = await self.update_miot_status(mapping, chunk_services=chunk_services)
                if notify:
                    for entity in self.entities.values():
                        if isinstance(entity, XEntity):
                            continue
                        if not isinstance(entity, BasicEntity):
                            continue
                        if not hasattr(entity, 'async_update_from_device'):
                            continue
                        await entity.async_update_from_device()
                return result
            return _update

        def cloud_update_factory(mapping, chunk_name):
            async def _update():
                return await self.update_miot_cloud_chunk(mapping, chunk_name=chunk_name)
            return _update

        index = 0
        for chunk in chunks:
            index += 1
            inter = chunk.get('interval', interval)
            props = chunk.get('props')
            if not props:
                continue
            if isinstance(props, str):
                props = props.split(',')
            mapping = self.spec.services_mapping(
                excludes=self._exclude_miot_services,
                include_properties=props,
                exclude_properties=self._exclude_miot_properties,
                unreadable_properties=self._unreadable_properties,
            ) or {}
            for k in mapping.keys():
                all_mapping.pop(k, None)
            if chunk.get('cloud') and self.cloud and not self.local_only:
                # values the device misreports locally: always polled through the cloud,
                # as an auxiliary chunk that never becomes the main coordinator
                name = f'chunk_{index}_cloud'
                if chunk.get('notify'):
                    self.log.warning('Cloud chunk %s ignores notify=True', name)
                coo = DataCoordinator(
                    self, cloud_update_factory(mapping, name),
                    name=name,
                    update_interval=timedelta(seconds=inter),
                )
                lst.append(coo)
                continue
            notify = chunk.get('notify')
            chunk_services = chunk.get('chunk_services', 0)
            coo = DataCoordinator(
                self, update_factory(mapping, notify, chunk_services=chunk_services),
                name=f'chunk_{index}',
                update_interval=timedelta(seconds=inter),
            )
            lst.append(coo)
            if notify or not self.main_coordinators:
                self.main_coordinators.append(coo)

        if all_mapping:
            chunk_services = self.custom_config_integer('chunk_services')
            coo = DataCoordinator(
                self, update_factory(all_mapping, True, chunk_services=chunk_services),
                name='miot_status',
                update_interval=timedelta(seconds=interval),
            )
            lst.append(coo)
            if not self.main_coordinators:
                self.main_coordinators.append(coo)
        if lst and not self.main_coordinators:
            self.log.warning('All properties are covered by cloud chunks; no main coordinator is active')
        self.log.debug('Miot coordinators: %s', [*chunks, all_mapping])
        return lst

    async def update_status(self):
        for coo in self.coordinators:
            await coo.async_request_refresh()

    async def update_main_status(self):
        for coo in self.main_coordinators:
            await coo.async_request_refresh()

    async def update_all_status(self, _=None):
        all = []
        for coo in self.coordinators:
            await coo.async_request_refresh()
            all.append(coo.name)
        self.log.info('Update all coordinators: %s', all)

    def add_entities(self, domain):
        for conv in self.converters:
            if conv.domain != domain:
                continue
            unique = f'{domain}.{convert_unique_id(conv)}'
            entity = self.entities.get(unique)
            if entity:
                continue
            cls = XEntity.CLS.get(domain)
            if entity_type := conv.option.get('entity_type'):
                cls = XEntity.CLS.get(entity_type) or cls
            adder = self.entry.adders.get(domain)
            if not (cls and adder):
                self.log.warning('Entity class/adder not found: %s', [domain, conv.attr, cls, adder])
                continue
            entity = cls(self, conv)
            self.add_entity(entity, unique)
            adder([entity], update_before_add=False)
            self.log.info('New entity: %s', entity)

        if domain == 'button':
            self.dispatch_info()
            async_call_later(self.hass, 5, self.update_all_status)

    def add_entity(self, entity: 'BasicEntity', unique=None):
        if unique is None:
            unique = entity.unique_id
        if unique in self.entities:
            return None
        self.entities[unique] = entity
        return entity

    def add_listener(self, handler: Callable):
        if handler not in self.listeners:
            self.listeners.append(handler)

    def remove_listener(self, handler: Callable):
        if handler in self.listeners:
            self.listeners.remove(handler)

    def dispatch(self, data: dict, only_info=False, log=True):
        if log:
            self.log.info('Device updated: %s', {**data, 'only_info': only_info})
        for handler in self.listeners:
            handler(data, only_info=only_info)

    def dispatch_info(self):
        info = {}
        InfoConverter.decode(self, info, None)
        self.dispatch(info, only_info=True, log=False)

    def normalize_miot_results(self, results: list) -> list:
        """Recode malformed replies declared by a device customization."""
        keys = self.custom_config_list('miot_result_recode')
        if not keys or not isinstance(results, list):
            return results
        normalized = []
        for result in results:
            if (
                isinstance(result, dict)
                and f"{result.get('siid')}.{result.get('piid')}" in keys
                and 'value' not in result
                and not isinstance(result.get('code'), bool)
                and isinstance(result.get('code'), (int, float))
            ):
                result = {**result, 'value': result['code'], 'code': 0}
            normalized.append(result)
        return normalized

    def decode(self, data: dict | list) -> dict:
        """Decode data from device."""
        payload = {}
        if not isinstance(data, list):
            data = [data]
        for value in data:
            self.decode_one(payload, value)
        return payload

    def decode_one(self, payload: dict, value: dict):
        if not isinstance(value, dict):
            self.log.warning('Value is not dict: %s', value)
            return
        if value.get('code', 0):
            return
        siid = value.get('siid')
        piid = value.get('piid')
        if siid and piid:
            mi = MiotSpec.unique_prop(siid, piid=piid)
            for conv in self.converters:
                if conv.mi == mi:
                    conv.decode(self, payload, value.get('value'))

    def decode_attrs(self, value: dict):
        if not isinstance(value, dict):
            self.log.warning('Value is not dict: %s', value)
            return
        payload = {}
        for conv in self.converters:
            val = get_value(value, conv.attr, None, ':')
            if val is not None:
                conv.decode(self, payload, val)
        return payload

    def encode(self, value: dict) -> dict:
        """Encode data from hass to device."""
        payload = {}
        for k, v in value.items():
            for conv in self.converters:
                if conv.full_name == k:
                    conv.encode(self, payload, v)
        return payload

    async def async_write(self, payload: dict):
        """Send command to device."""
        data = self.encode(payload)
        self.log.info('Device write data: %s', [payload, data])
        result = None
        method = data.get('method')
        success = None

        try:
            if method == 'update_status':
                result = await self.update_main_status()

            if method == 'set_properties':
                params = data.get('params', [])
                result = await self.async_set_properties(params)
                success = True if result else False
                if err := self.set_property_error(params, result):
                    success = False
                    self.log.warning('Device write error: %s', [payload, data, err])

            if method == 'action':
                param = data.get('param', {})
                siid = param['siid']
                aiid = param['aiid']
                ins = param.get('in') or []
                result = await self.async_call_action(siid, aiid, ins)
                success = result.is_success

        except (DeviceException, MiCloudException) as exc:
            success = False
            self.log.exception('Device write failed: %s', [exc, payload, data])

        self.log.info('Device write result: %s', [payload, result])
        if success:
            self.dispatch(payload)
        return result

    def set_property_error(self, params: list, results: list):
        for item in MiotResults(results).results:
            if item.is_success:
                continue
            if any(self.is_miot_set_property_ack(req, item.result) for req in params):
                continue
            return item
        return None

    @staticmethod
    def is_miot_set_property_ack(req: dict, res: dict) -> bool:
        if 'code' in res:
            return False
        if res.get('error') is not None:
            return False
        if 'siid' not in res or req.get('siid') != res.get('siid'):
            return False
        if 'piid' not in res or req.get('piid') != res.get('piid'):
            return False
        if 'did' in res and req.get('did') != res.get('did'):
            return False
        # Some devices omit `value` from write acknowledgements; siid/piid already identify the write.
        if 'value' in res and req.get('value') != res.get('value'):
            return False
        return True

    @property
    def use_local(self):
        if self.cloud_only:
            return False
        if not self.local:
            return False
        if self.local_only:
            return True
        if self.miio2miot:
            return True
        if self.custom_config_bool('miot_local'):
            return True
        if self.model in MIOT_LOCAL_MODELS:
            return True
        if self._proxy_device:
            return True
        return False

    @property
    def use_cloud(self):
        if self.local_only:
            return False
        if not self.cloud:
            return False
        if self.cloud_only:
            return True
        if self.use_local:
            return False
        if self.custom_config_bool('miot_cloud'):
            return True
        return True

    @property
    def auto_cloud(self):
        if self.local_only or not self.cloud:
            return False
        return self.custom_config_bool('auto_cloud')

    def local_backoff_enabled(self, auto_cloud=None):
        if auto_cloud is None:
            auto_cloud = self.auto_cloud
        return not self.local_only and bool(auto_cloud) and bool(self.cloud)

    @property
    def local_backoff_active(self):
        return not self.local_only and self._local_backoff_until > time.monotonic()

    def apply_local_failure_backoff(self, auto_cloud=None):
        if self._local_fails < LOCAL_FAILS_THRESHOLD or not self.local_backoff_enabled(auto_cloud):
            self._local_backoff_until = 0
            return 0
        exponent = min(self._local_fails - LOCAL_FAILS_THRESHOLD, 10)
        delay = min(
            LOCAL_BACKOFF_SECONDS * (2 ** exponent),
            LOCAL_BACKOFF_MAX_SECONDS,
        )
        self._local_backoff_until = time.monotonic() + delay
        return delay

    async def get_parent_device(self):
        if not (pid := self.info.parent_id):
            return None
        info = await self.entry.get_cloud_device(pid)
        if not info:
            return None
        return await self.entry.new_device(info)

    def miot_mapping(self):
        if self._miot_mapping:
            return self._miot_mapping

        if not self.spec:
            return None

        if dic := self.custom_config_json('miot_mapping'):
            self.spec.set_custom_mapping(dic)
            self._miot_mapping = dic
            return dic

        mapping = self.spec.services_mapping(
            excludes=self._exclude_miot_services,
            exclude_properties=self._exclude_miot_properties,
            unreadable_properties=self._unreadable_properties,
        ) or {}
        self._miot_mapping = mapping
        return mapping

    async def update_miot_status(
        self,
        mapping=None,
        use_local=None,
        use_cloud=None,
        auto_cloud=None,
        check_lan=None,
        max_properties=None,
        chunk_services=None,
    ) -> MiotResults:
        results = []
        self.miot_results = MiotResults()

        if use_local is None:
            use_local = False if use_cloud else self.use_local
        if use_cloud is None:
            use_cloud = False if use_local else self.use_cloud
        if auto_cloud is None:
            auto_cloud = self.auto_cloud
        if self.local_only:
            use_local = self.use_local
            use_cloud = False
            auto_cloud = False
        elif self.cloud_only:
            use_local = False
            use_cloud = self.cloud
        if check_lan is None:
            check_lan = self.custom_config_bool('check_lan')

        if mapping is None:
            mapping = self.miot_mapping()
        if not mapping:
            use_local = False
            use_cloud = False

        self.log.debug('Update miot status: %s', {
            'use_local': [use_local, self.use_local, self.local],
            'use_cloud': [use_cloud, self.use_cloud, self.auto_cloud],
            'mapping': mapping,
        })

        if use_local and self.local_backoff_enabled(auto_cloud) and self.local_backoff_active:
            remaining = max(0, self._local_backoff_until - time.monotonic())
            self.log.debug(
                '%s: Skipping local probe during backoff (%.0fs remaining)',
                self.name, remaining,
            )
            self._local_state = False
            use_cloud = self.cloud
            use_local = False

        if use_local:
            try:
                if self.miio2miot:
                    results = await self.miio2miot.async_get_miot_props(
                        self.local,
                        mapping,
                        tries=LOCAL_POLL_TRIES,
                        timeout=LOCAL_POLL_TIMEOUT,
                    )
                    if attrs := self.miio2miot.entity_attrs():
                        self.props.update(attrs)
                        self.dispatch(self.decode_attrs(attrs))
                else:
                    if not max_properties:
                        max_properties = self.custom_config_integer('chunk_properties')
                    if not max_properties:
                        max_properties = self.local.get_max_properties(mapping)
                    maps = []
                    if chunk_services:
                        for service in self.spec.get_services(excludes=self._exclude_miot_services):
                            mapp = service.mapping(
                                excludes=self._exclude_miot_properties,
                                unreadable_properties=self._unreadable_properties,
                            ) or {}
                            if mapp:
                                maps.append(mapp)
                    else:
                        maps.append(mapping)
                    for mapp in maps:
                        res = await self.local.async_get_properties_for_mapping(
                            max_properties=max_properties,
                            did=self.did,
                            mapping=mapp,
                            tries=LOCAL_POLL_TRIES,
                            timeout=LOCAL_POLL_TIMEOUT,
                        )
                        results.extend(res)
                self.available = True
                self._local_fails = 0
                self._lan_check_fails = 0
                self._local_state = True
                self._local_backoff_until = 0
                self.miot_results.updater = 'local'
                results = self.normalize_miot_results(results)
                self.miot_results.set_results(results, mapping)
            except (DeviceException, OSError) as exc:
                if isinstance(exc, TimeoutError):
                    exc = DeviceException(
                        f'Unable to discover the device {self.info.host}: '
                        f'local poll timed out after {LOCAL_POLL_TIMEOUT}s'
                    )
                self._local_fails += 1
                if self._local_fails >= LOCAL_FAILS_THRESHOLD and not self.local_only:
                    refreshed = False
                    try:
                        refreshed = await self.async_refresh_local_device()
                    except Exception as refresh_exc:  # noqa: BLE001
                        self.log.warning(
                            '%s: Failed to refresh local connection: %s',
                            self.name,
                            refresh_exc,
                        )
                    if refreshed:
                        self._local_backoff_until = 0
                        return await self.update_miot_status(
                            mapping=mapping,
                            use_local=True,
                            use_cloud=False,
                            auto_cloud=auto_cloud,
                            check_lan=check_lan,
                            max_properties=max_properties,
                            chunk_services=chunk_services,
                        )
                delay = self.apply_local_failure_backoff(auto_cloud)
                if delay:
                    self.log.info(
                        '%s: Local probe backed off for %ss after %s failures',
                        self.name, delay, self._local_fails,
                    )
                local_state = self._local_fails < LOCAL_FAILS_THRESHOLD
                log = self.log.error
                if is_offline_exception(exc):
                    log = self.log.warning
                if auto_cloud:
                    use_cloud = self.cloud
                    log = self.log.warning
                else:
                    self.miot_results.errors = exc
                    self.available = local_state
                if self._local_state is False:
                    log = self.log.info
                self._local_state = local_state
                props_count = len(mapping)
                log(
                    '%s: %s, mapping: %s, max_properties: %s/%s',
                    self.name, exc, mapping, max_properties or props_count, props_count
                )

        if use_cloud:
            try:
                self.miot_results.updater = 'cloud'
                results = await self.cloud.async_get_properties_for_mapping(self.did, mapping)
                if results is None:
                    raise MiCloudException('Cloud API returned None response, possible timeout or empty data')
                if check_lan and self.local:
                    if self.local_backoff_enabled(auto_cloud) and self.local_backoff_active:
                        self._lan_check_fails = max(self._lan_check_fails, LOCAL_FAILS_THRESHOLD)
                    else:
                        try:
                            await self.local.async_info(
                                tries=2,
                                timeout=LOCAL_POLL_TIMEOUT,
                            )
                            self._lan_check_fails = 0
                        except (DeviceException, OSError) as exc:
                            if isinstance(exc, TimeoutError):
                                exc = DeviceException(
                                    f'Unable to discover the device {self.info.host}: '
                                    f'LAN check timed out after {LOCAL_POLL_TIMEOUT}s'
                                )
                            self._lan_check_fails += 1
                            fails = self._lan_check_fails
                            log = (
                                self.log.info if fails < LOCAL_FAILS_THRESHOLD
                                else self.log.warning if fails == LOCAL_FAILS_THRESHOLD
                                else self.log.debug
                            )
                            log('%s: LAN check failed %s times: %s', self.name, fails, exc)
                else:
                    self._lan_check_fails = 0
                self.available = self._lan_check_fails < LOCAL_FAILS_THRESHOLD
                if self._cloud_state is False and self.available:
                    self.log.info('Cloud request succeeded again after %s failures, marking available', self._cloud_fails)
                self._cloud_fails = 0
                self._cloud_state = True
                results = self.normalize_miot_results(results)
                self.miot_results.set_results(results, mapping)
            except MiCloudException as exc:
                was_unavailable = self._cloud_state is False
                self._cloud_fails += 1
                self._cloud_state = self._cloud_fails <= 3
                self.miot_results.errors = exc

                if not self._cloud_state:
                    self.available = False
                    # Log the transition to unavailable once, not on every poll while the cloud stays down
                    log = self.log.debug if was_unavailable else self.log.error
                    log('Cloud request failed %s times, marking unavailable. %s', self._cloud_fails, exc)
                else:
                    self.log.info('Cloud request failed (%sth time), will retry. %s', self._cloud_fails, exc)

        if results and self.miot_results.is_empty:
            self.log.warning(
                'Got invalid miot result while fetching the state: %s, mapping: %s',
                results, mapping,
            )

        if self.miot_results.updater != self.data.get('updater'):
            dev_reg = dr.async_get(self.hass)
            if dev := self.hass_device:
                self.data['updater'] = self.miot_results.updater
                dev_reg.async_update_device(dev.id, sw_version=self.sw_version)
                self.log.info('State updater: %s', self.sw_version)
        if results:
            self.miot_results.to_attributes(self.props)
            self.data['updated'] = dt.now()
            self.dispatch(self.decode(results))
        elif self.available != getattr(self, '_last_avail_dispatched', True):
            self.dispatch({}, log=False)
        self._last_avail_dispatched = self.available
        self.dispatch_info()
        await self.offline_notify()
        return self.miot_results

    async def update_miot_cloud_chunk(self, mapping, chunk_name=None) -> MiotResults:
        """Poll an auxiliary chunk through the cloud (``chunk_coordinators`` with ``cloud: True``).

        Its failures stay with the chunk: they neither mark the device unavailable nor touch
        the local/cloud state of the main polling, and the state updater is left as is.
        """
        result = MiotResults()
        if self._cloud_chunk_fails is None:
            self._cloud_chunk_fails = {}
        key = chunk_name or ','.join(mapping)
        try:
            results = await self.cloud.async_get_properties_for_mapping(self.did, mapping)
            if results is None:
                raise MiCloudException('Cloud API returned None response, possible timeout or empty data')
        except MiCloudException as exc:
            fails = self._cloud_chunk_fails.get(key, 0) + 1
            self._cloud_chunk_fails[key] = fails
            log = self.log.warning if fails == 3 else self.log.debug
            log('Cloud chunk %s (%s) failed %s times: %s', key, list(mapping), fails, exc)
            result.errors = exc
            return result
        if self._cloud_chunk_fails.get(key, 0) >= 3:
            self.log.info('Cloud chunk %s (%s) succeeded again', key, list(mapping))
        self._cloud_chunk_fails.pop(key, None)
        results = self.normalize_miot_results(results)
        result.set_results(results, mapping)
        result.updater = 'cloud'
        if results:
            result.to_attributes(self.props)
            self.dispatch(self.decode(results))
        return result

    async def offline_notify(self):
        result = self.miot_results
        is_offline = not result.is_valid and result.errors and is_offline_exception(result.errors)
        offline_devices = self.hass.data[DOMAIN].setdefault('offline_devices', {})
        notification_id = f'{DOMAIN}-devices-offline'
        if not is_offline:
            self.data.pop('offline_times', None)
            if offline_devices.pop(self.info.unique_id, None) and not offline_devices:
                persistent_notification.async_dismiss(self.hass, notification_id)
            return
        offline_times = self.data.setdefault('offline_times', 0)
        if not self.custom_config_bool('ignore_offline'):
            offline_times += 1
        odd = offline_devices.get(self.info.unique_id) or {}
        if odd:
            odd.update({
                'occurrences': offline_times,
            })
        elif offline_times >= 5:
            odd = {
                'device': self,
                'occurrences': offline_times,
            }
            offline_devices[self.info.unique_id] = odd
            tip = f'Some devices cannot be connected in the LAN, please check their IP ' \
                  f'and make sure they are in the same subnet as the HA.\n\n' \
                  f'一些设备无法通过局域网连接，请检查它们的IP，并确保它们和HA在同一子网。\n'
            for d in offline_devices.values():
                device = d.get('device')
                if not device:
                    continue
                tip += f'\n - {device.name_model}: {device.info.host}'
            tip += '\n\n'
            url = 'https://github.com/al-one/hass-xiaomi-miot/search' \
                  '?type=issues&q=%22Unable+to+discover+the+device%22'
            tip += f'[Known issues]({url})'
            url = 'https://github.com/al-one/hass-xiaomi-miot/issues/500#offline'
            tip += f' | [了解更多]({url})'
            persistent_notification.async_create(
                self.hass,
                tip,
                'Devices offline',
                notification_id,
            )
        self.data['offline_times'] = offline_times

    async def async_purge_entities(self, _now):
        if not self.spec:
            return
        glob = self.spec.generate_entity_id_by_mac(self.info.unique_id, 'info', 'button')
        await self.hass.services.async_call('recorder', 'purge_entities', {
            'keep_days': 1,
            'entity_globs': [glob],
        })
        self.log.info('Purge entities: %s', glob)

    async def async_get_properties(self, mapping, update_entity=True, throw=False, **kwargs):
        if not self.spec:
            return {'error': 'No spec'}
        if isinstance(mapping, list):
            new_mapping = {}
            for p in mapping:
                siid = p['siid']
                piid = p['piid']
                pkey = self.spec.unique_prop(siid, piid=piid)
                prop = self.spec.specs.get(pkey)
                if not isinstance(prop, MiotProperty):
                    continue
                new_mapping[prop.full_name] = p
            mapping = new_mapping
        if not mapping or not isinstance(mapping, dict):
            return {'error': 'Mapping error'}
        try:
            results = []
            if self.use_local and (self.local_only or self._local_state is not False):
                try:
                    results = await self.local.async_get_properties_for_mapping(did=self.did, mapping=mapping)
                    self._local_fails = 0
                    self._local_state = True
                    self._local_backoff_until = 0
                except (DeviceException, OSError) as exc:
                    self._local_fails += 1
                    self._local_state = self._local_fails < LOCAL_FAILS_THRESHOLD
                    if self.local_only or not self.auto_cloud:
                        raise
                    self.log.warning(
                        '%s: Local read failed, falling back to cloud: %s',
                        self.name, exc,
                    )
                    results = await self.cloud.async_get_properties_for_mapping(self.did, mapping)
            elif self.cloud and not self.local_only:
                results = await self.cloud.async_get_properties_for_mapping(self.did, mapping)
        except (DeviceException, MiCloudException, OSError) as exc:
            self.log.error(
                'Got exception while get properties: %s, mapping: %s, miio: %s',
                exc, mapping, self.info.miio_info,
            )
            if throw:
                raise exc
            return {'error': str(exc)}
        results = self.normalize_miot_results(results)
        self.log.info('Get miot properties: %s', results)
        if results and update_entity:
            self.dispatch(self.decode(results))
        result = MiotResults(results, mapping)
        return result.to_attributes()

    async def async_set_properties(self, params):
        results = []
        cloud_params = []
        cloud_write = not self.local_only and self.cloud and self.custom_config_bool('miot_cloud_write')
        if not self.local_only and (self._local_state is False or self.use_cloud or cloud_write):
            cloud_params = params
        elif self.miio2miot:
            for param in params:
                siid = param['siid']
                piid = param['piid']
                if not self.miio2miot.has_setter(siid, piid=piid):
                    cloud_params.append(param)
                    continue
                results.append(await self.miio2miot.async_set_property(self.local, siid, piid, param['value']))
        elif self.local:
            results = await self.local.async_send('set_properties', params)
        if self.cloud and cloud_params and not self.local_only:
            if self.custom_config_bool('cloud_set_single'):
                results.extend([
                    res[0]
                    for param in cloud_params
                    if (res := await self.cloud.async_set_props([param]))
                ])
            else:
                results.extend(await self.cloud.async_set_props(cloud_params) or [])
        self.log.debug('Set properties: %s', [params, cloud_params, results])
        return results

    async def async_set_property(self, field, value):
        if isinstance(field, MiotProperty):
            siid = field.siid
            piid = field.iid
            field = field.full_name
        else:
            ext = (self.miot_mapping() or {}).get(field) or {}
            if not ext:
                return MiotResult({}, code=-1, error='Field not found')
            siid = ext['siid']
            piid = ext['piid']
        try:
            result = await self.async_set_miot_property(siid, piid, value)
        except (DeviceException, MiCloudException) as exc:
            self.log.error('Set miot property %s(%s) failed: %s', field, value, exc)
            return MiotResult({}, code=-1, error=str(exc))
        ret = result.is_success if result else False
        if ret:
            self.log.debug('Set miot property %s(%s), result: %s', field, value, result)
        else:
            self.log.info('Set miot property %s(%s) failed, result: %s', field, value, result)
        return ret

    async def async_set_miot_property(self, siid, piid, value, **kwargs):
        iid = MiotSpec.unique_prop(siid, piid)
        pms = {
            'did':  str(self.did or iid),
            'siid': siid,
            'piid': piid,
            'value': value,
        }
        try:
            results = await self.async_set_properties([pms])
            result = MiotResults(results).first
            if result and self.is_miot_set_property_ack(pms, result.result):
                result = MiotResult({**result.result, 'code': 0, 'value': value})
        except (DeviceException, MiCloudException) as exc:
            self.log.warning('Set miot property %s failed: %s', pms, exc)
            return MiotResult({}, code=-1, error=str(exc))
        if not result or not result.is_success:
            self.log.warning('Set miot property %s failed, result: %s', pms, results)
        else:
            self.log.info('Set miot property %s, result: %s', pms, result)
            result.value = value
            self.dispatch(self.decode(result.to_json()))
        return result

    async def async_call_action(self, siid, aiid, params=None, **kwargs):
        did = self.did or MiotSpec.unique_prop(siid, aiid=aiid)
        pms = {
            'did':  str(did),
            'siid': siid,
            'aiid': aiid,
            'in':   params or [],
        }
        cloud = None
        if not self.local_only and kwargs.get('cloud'):
            cloud = self.cloud
        elif not self.local_only and self.custom_config_bool('miot_cloud_action'):
            cloud = self.cloud
        elif self.auto_cloud and self._local_state is False:
            cloud = self.cloud
        elif self.use_cloud:
            cloud = self.cloud
        try:
            if cloud:
                result = await cloud.async_do_action(pms)
            elif self.miio2miot and self.miio2miot.has_setter(siid, aiid=aiid):
                result = await self.miio2miot.async_call_action(self.local, siid, aiid, params)
            else:
                if not kwargs.get('force_params'):
                    action = kwargs.get('action')
                    if not action and self.spec:
                        action = self.spec.services.get(siid, {}).actions.get(aiid)
                    pms['in'] = action.in_params(params or [])
                result = await self.local.async_send('action', pms)
            result = MiotResult(result or {})
        except (DeviceException, MiCloudException) as exc:
            self.log.warning('Call miot action %s failed: %s', pms, exc)
            return MiotResult({}, code=-1, error=str(exc))
        except (TypeError, ValueError) as exc:
            self.log.warning('Call miot action %s failed: %s, result: %s', pms, exc)
            return MiotResult({}, code=-1, error=str(exc))
        if result.is_success:
            self.log.debug('Call miot action %s, result: %s', pms, result)
        else:
            self.log.info('Call miot action %s failed: %s', pms, result)
        return result

    @cached_property
    def cloud_statistics_commands(self):
        commands = self.custom_config_list('micloud_statistics') or []
        if keys := self.custom_config_list('stat_power_cost_key'):
            tpl = self.custom_config(
                'stat_power_cost_template', 'micloud_statistics_power_cost',
            )
            for k in keys:
                commands.append({
                    'type': self.custom_config('stat_power_cost_type', 'stat_day_v3'),
                    'key': k,
                    'day': 32,
                    'limit': 31,
                    'attribute': None,
                    'template': tpl,
                })
        return commands

    async def update_cloud_statistics(self, commands=None):
        if not self.did or not self.cloud:
            return
        if commands is None:
            commands = self.cloud_statistics_commands

        now = int(dt.now().timestamp())
        attrs = {}
        for c in commands:
            if not c.get('key'):
                continue
            pms = {
                'did': self.did,
                'key': c.get('key'),
                'data_type': c.get('type', 'stat_day_v3'),
                'time_start': now - 86400 * (c.get('day') or 7),
                'time_end': now + 60,
                'limit': int(c.get('limit') or 1),
            }
            power_cost = c.get('template') == 'micloud_statistics_power_cost'
            missing = {'power_cost_today': None, 'power_cost_month': None}
            try:
                rdt = await self.cloud.async_request_api('v2/user/statistics', pms)
            except (MiCloudException, TimeoutError):
                self.log.debug('Cloud statistics request unavailable: %s', c['key'])
                rdt = None
            if power_cost and (
                not isinstance(rdt, dict)
                or rdt.get('code', 0) != 0
                or not isinstance(rdt.get('result'), list)
            ):
                log = self.log.debug if rdt is None or rdt == {} else self.log.warning
                log('Ignore invalid power statistics response: %s', c['key'])
                rls = missing
            elif tpl := c.get('template'):
                if power_cost:
                    rdt = {**rdt, 'result': parse_power_cost_records(rdt['result'])}
                try:
                    rls = template(tpl, self.hass).async_render(rdt or {})
                    if power_cost and isinstance(rls, dict):
                        rls = self._validate_power_cost_coverage(c, rdt['result'], rls, dt.now())
                except TemplateError:
                    self.log.warning('Ignore invalid statistics template data: %s', c['key'])
                    if not power_cost:
                        continue
                    rls = missing
            else:
                rls = [
                    v.get('value')
                    for v in (rdt or [])
                    if 'value' in v
                ]
            if anm := c.get('attribute'):
                attrs[anm] = rls
            elif isinstance(rls, dict):
                # Reserve suffixes even when an earlier energy command failed.
                update_attrs_with_suffix(attrs, rls)
        attrs = self._filter_power_cost_statistics(attrs, dt.now())
        if attrs:
            self.available = True
            self.props.update(attrs)
            self.data['updated'] = dt.now()
            self.dispatch(self.decode_attrs(attrs))
        return attrs

    def _validate_power_cost_coverage(self, command, records, attrs, now):
        """Reject missing or ambiguous observed days, not sparse zero-use days."""
        dates, conflicts = power_cost_record_dates(records, now)
        if now.date() not in dates:
            self.log.debug(
                'No valid power statistics for current day: key=%s, period=%s, current_month_days=%s',
                command['key'], now.strftime('%Y-%m-%d'), len(dates),
            )
        period = now.strftime('%Y-%m')
        key = (command.get('type', 'stat_day_v3'), command['key'],
               command.get('day') or 7, command.get('limit') or 1)
        coverage = self.data.setdefault('_power_cost_coverage', {})
        previous = coverage.get(key, {})
        seen = previous.get('dates', set()) if previous.get('period') == period else set()
        missing = seen - dates
        reason = 'conflicting_records' if conflicts else 'missing_records' if missing else None
        coverage[key] = {'period': period, 'dates': seen | dates, 'reason': reason}
        if reason:
            attrs = dict(attrs)
            attrs['power_cost_month'] = None
            if now.date() in conflicts:
                attrs['power_cost_today'] = None
            self.log.debug(
                'Ignore incomplete monthly power statistics: %s, missing=%s, conflicting=%s',
                reason, len(missing), len(conflicts),
            )
        return attrs

    def _filter_power_cost_statistics(self, attrs, now):
        """Filter invalid and decreasing power cost statistics."""
        result = dict(attrs)
        periods = self.data.setdefault('_power_cost_periods', {})
        rejections = self.data.setdefault('_power_cost_rejections', {})
        for key in list(result):
            period = power_cost_period(key, now)
            if not period:
                continue
            value = normalize_power_cost_value(result[key])
            if value is None:
                result.pop(key)
                continue
            previous = normalize_power_cost_value(self.props.get(key))
            # Old restore data only retained the native value rounded to 3
            # decimals. Compare in that precision until a real sample replaces it.
            restore_scales = self.data.get('_power_cost_restore_scales', {})
            scale = restore_scales.get(key)
            comparison = round(value * scale, 3) if scale else value
            baseline = round(previous * scale, 3) if scale and previous is not None else previous
            if (
                periods.get(key) == period
                and previous is not None
                and power_cost_decreased(comparison, baseline)
            ):
                log = self.log.debug if rejections.get(key) == period else self.log.warning
                log(
                    'Ignore decreasing power cost in the same period: '
                    '%s: %s -> %s, period=%s',
                    key,
                    previous,
                    value,
                    period,
                )
                rejections[key] = period
                result.pop(key)
                continue
            if periods.get(key) == period and previous is not None and not scale and value < previous:
                result[key] = self.props[key]
            restore_scales.pop(key, None)
            rejections.pop(key, None)
            periods[key] = period
        return result

    @cached_property
    def miio_cloud_records(self):
        return self.custom_config_list('miio_cloud_records') or []

    async def update_miio_cloud_records(self, keys=None):
        if not self.did or not self.cloud:
            return
        if keys is None:
            keys = self.miio_cloud_records
        if not keys:
            return

        attrs = {}
        for c in keys:
            mat = re.match(r'^\s*(?:(\w+)\.?)([\w.]+)(?::(\d+))?(?::(\w+))?\s*$', c)
            if not mat:
                continue
            typ, key, lmt, gby = mat.groups()
            kws = {
                'time_start': int(dt.now().timestamp()) - 86400 * 32,
                'limit': int(lmt or 1),
            }
            if gby:
                kws['group'] = gby
            rdt = await self.cloud.async_get_user_device_data(self.did, key, typ, **kws) or []
            tpl = self.custom_config(f'miio_{typ}_{key}_template')
            if tpl:
                tpl = template(tpl, self.hass)
                rls = tpl.async_render({'result': rdt})
            else:
                rls = [
                    v.get('value')
                    for v in rdt
                    if 'value' in v
                ]
            if isinstance(rls, dict) and rls.get('_entity_attrs'):
                attrs.update(rls)
            else:
                attrs[f'{typ}.{key}'] = rls
            attrs.pop('_entity_attrs', None)
        if attrs:
            self.available = True
            self.props.update(attrs)
            self.data['updated'] = dt.now()
            self.dispatch(self.decode_attrs(attrs))
        return attrs

    @cached_property
    def miio_cloud_props(self):
        return self.custom_config_list('miio_cloud_props') or []

    async def update_miio_cloud_props(self, keys=None):
        did = str(self.did)
        if not did or not self.cloud:
            return
        if keys is None:
            keys = self.miio_cloud_props
        if not keys:
            return

        pms = {
            'did': did,
            'props': [
                k if '.' in k else f'prop.{k}'
                for k in keys
            ],
        }
        rdt = await self.cloud.async_request_api('device/batchdevicedatas', [pms]) or {}
        self.log.debug('Got miio cloud props: %s', rdt)
        props = (rdt.get('result') or {}).get(did, {})

        tpl = self.custom_config('miio_cloud_props_template')
        if tpl and props:
            tpl = template(tpl, self.hass)
            attrs = tpl.async_render({'props': props})
        else:
            attrs = props
        if attrs:
            self.available = True
            self.props.update(attrs)
            self.data['updated'] = dt.now()
            self.dispatch(self.decode_attrs(attrs))
        return attrs

    @cached_property
    def vacuum_map_property(self):
        """The vacuum's own map_obj_name property, if the spec has one
        (SIID10 PIID1 on xiaomi.vacuum.ov42gl/H50 Pro) - resolved from the
        spec rather than a hardcoded model check, so any device sharing the
        exact same `vacuum_map` service/property is picked up automatically.
        The AES decrypt algorithm in `core/vacuum_map_codec.py` is only confirmed
        correct for 3iRobotics-manufactured units though - `update_vacuum_map`
        double-checks the cloud response before trusting it (see its own
        comment), so exposing this property alone doesn't guarantee the map
        will actually decode for a different manufacturer's device.

        Underscore, not dash: `get_service`/`get_property` match literally
        (see `convert_globs_to_pattern` in core/utils.py, plain
        `fnmatch.translate` with no dash/underscore normalization) against
        `MiotService`/`MiotProperty.name`, which are stored underscored -
        same convention camera.py's own `spec.get_service('vacuum_map')`
        and vacuum.py's `get_property('restricted_sweep_areas')` etc. use.
        A dashed query here always returned None, silently disabling this
        coordinator (and the whole map camera feature) for every user of
        this model."""
        if not self.spec:
            return None
        srv = self.spec.get_service('vacuum_map')
        return srv.get_property('map_obj_name') if srv else None

    async def update_vacuum_map(self):
        """Downloads and decrypts this vacuum's cloud map file (see
        core/vacuum_map_codec.py for the full pipeline). The decoded JSON is
        stashed on `self.data['vacuum_map']` - not exposed as a regular
        property/sensor since it's a large nested structure, not a simple
        value. camera.py's RobotMapCamera is the reader: it subscribes to
        this method's coordinator (`self.vacuum_map_coordinator`) instead of
        polling the cloud itself, so this is the single source of truth for
        the decoded map - see `init_coordinators` for the `disable_map_camera`
        gating that also applies here."""
        from .vacuum_map_codec import decrypt_map_payload, MAP_FILE_URL_API

        prop = self.vacuum_map_property
        if not prop or not self.local or not self.cloud or not self.did:
            return self.data.get('vacuum_map')
        try:
            results = await self.local.async_get_properties_for_mapping(
                did=self.did,
                mapping={'map_obj_name': {'siid': prop.siid, 'piid': prop.iid}},
            )
            obj_name = None
            for item in results or []:
                if item.get('code') == 0 and item.get('value'):
                    obj_name = (json.loads(item['value']) or {}).get('obj_name')
                    break
            if not obj_name:
                return self.data.get('vacuum_map')

            result = await self.cloud.async_request_api(MAP_FILE_URL_API, {'obj_name': obj_name}) or {}
            url = (result.get('result') or {}).get('url')
            if not url:
                self.log.debug('%s: vacuum map url missing in response: %s', self.name_model, result)
                return self.data.get('vacuum_map')

            # The decrypt algorithm was reverse-engineered specifically from
            # 3iRobotics' own plugin (identifiable by this bucket name
            # prefix in the signed URL) - refuse to even try decoding a
            # response that doesn't match, rather than raising a confusing
            # decrypt error for some other manufacturer's vacuum that
            # happens to expose the same map-obj-name property.
            if '3irobotic-' not in url:
                self.log.warning(
                    '%s: vacuum map url does not look like a 3iRobotics bucket, skipping decode: %s',
                    self.name_model, url,
                )
                return self.data.get('vacuum_map')

            session = async_get_clientsession(self.hass)
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                raw_bytes = await resp.read()
            map_data = decrypt_map_payload(raw_bytes, self.model, str(self.did))
            if map_data != self.data.get('vacuum_map'):
                # Only replace with a new object when the content actually
                # changed - camera.py's render cache keys off id(map_data),
                # so keeping the same reference across identical polls lets
                # it skip a full Pillow re-render for no reason every 30s.
                self.data['vacuum_map'] = map_data
            return self.data['vacuum_map']
        except Exception as exc:
            # A transient cloud/network miss shouldn't blank out an
            # otherwise-good map - keep serving the last successful decode.
            self.log.debug('%s: update vacuum map failed, keeping last map: %s', self.name_model, exc)
            return self.data.get('vacuum_map')

    @cached_property
    def pet_feeder_cloud_apis(self):
        return self.custom_config_list('pet_feeder_cloud_apis') or []

    def _pet_feeder_tz_offset(self) -> int:
        """Resolve the pet feeder timezone offset in seconds (prop 5.17), falling back to HA's timezone."""
        tz_val = None
        if self.spec and (tz_prop := self.spec.specs.get('prop.5.17')):
            tz_val = self.props.get(tz_prop.full_name)
        if isinstance(tz_val, bool) or not isinstance(tz_val, (int, float)):
            for key in (
                'device_timezone-5-17',
                'pet_feeder_costom.device_timezone',
                'pet_feeder_costom.timezone',
                'prop.5.17',
            ):
                cand = self.props.get(key)
                if not isinstance(cand, bool) and isinstance(cand, (int, float)):
                    tz_val = cand
                    break
        if not isinstance(tz_val, bool) and isinstance(tz_val, (int, float)):
            return int(tz_val)
        return int((dt.now().utcoffset() or timedelta()).total_seconds())

    async def _fetch_pet_feeder_eaten_today(self, owner_id: str, tz_offset: int, now_utc: datetime) -> Optional[int]:
        """Fetch grams eaten since the feeder's local midnight from the eco API."""
        device_date = (now_utc + timedelta(seconds=tz_offset)).date()
        midnight_ts = int(
            datetime(device_date.year, device_date.month, device_date.day, tzinfo=timezone.utc).timestamp()
        ) - tz_offset
        try:
            res = await self.cloud.async_request_api(
                'eco/pet-feeder-new/petFeederEventApi/getHasEatRecord',
                {
                    'userId': owner_id,
                    'deviceId': str(self.did),
                    'timeZoneOffSetSeconds': tz_offset,
                    'accessKey': MIHOME_IOS_ACCESS_KEY,
                    'startTime': midnight_ts,
                },
            ) or {}
        except Exception as exc:
            self.log.warning('Got pet feeder eaten_today failed: %s', exc)
            return None
        if isinstance(res, dict) and res.get('code', 0) == 0 and res.get('result') is not None:
            try:
                return int(res['result'])
            except (TypeError, ValueError):
                pass
        return None

    def _parse_pet_feeder_desiccant(self, result: dict) -> dict:
        """Extract desiccant level (%) and remaining days from standard_consumable_items."""
        parsed = {}
        for item in result.get('items') or []:
            if not isinstance(item, dict):
                continue
            for dev in item.get('consumes_data') or []:
                if not isinstance(dev, dict) or str(dev.get('did')) != str(self.did):
                    continue
                for detail in dev.get('details') or []:
                    if not isinstance(detail, dict) or detail.get('prop') != 'prop.6.1':
                        continue
                    if (val := detail.get('value')) is not None:
                        try:
                            parsed['desiccant.desiccant_left_level'] = int(val)
                        except (TypeError, ValueError):
                            pass
                    if (hrs := detail.get('left_time')) is not None:
                        try:
                            parsed['desiccant.desiccant_left_time'] = round(float(hrs) / 24)
                        except (TypeError, ValueError):
                            pass
        return parsed

    async def _fetch_pet_feeder_desiccant(self, owner_id: str, now_utc: datetime) -> tuple[dict, bool]:
        """Return cached or freshly fetched desiccant attributes and whether a live call succeeded."""
        home_id = self.info.get('home_id')
        cached = self.data.get('_pet_feeder_consumables') or {}
        last_at = self.data.get('_pet_feeder_consumables_at')
        if not home_id or (
            last_at and (now_utc - last_at) < timedelta(hours=PET_FEEDER_CONSUMABLES_INTERVAL_HOURS)
        ):
            return cached, False
        try:
            home_id_int = int(home_id)
            owner_id_int = int(owner_id)
        except (TypeError, ValueError):
            return cached, False
        try:
            c_res = await self.cloud.async_request_api(
                'v2/home/standard_consumable_items',
                {
                    'home_id': home_id_int,
                    'owner_id': owner_id_int,
                    'dids': [],
                    'accessKey': MIHOME_IOS_ACCESS_KEY,
                    'filter_ignore': True,
                },
            ) or {}
        except Exception as exc:
            self.log.warning('Got pet feeder consumables failed: %s', exc)
            return cached, False
        result = c_res.get('result') if isinstance(c_res, dict) and c_res.get('code', 0) == 0 else None
        if isinstance(result, dict):
            parsed = self._parse_pet_feeder_desiccant(result)
            if parsed:
                self.data['_pet_feeder_consumables'] = parsed
                self.data['_pet_feeder_consumables_at'] = now_utc
                return parsed, True
        return cached, False

    async def update_pet_feeder_cloud(self, apis=None):
        """Fetch pet feeder eaten-today and desiccant data from Xiaomi cloud APIs."""
        if apis is None:
            apis = self.pet_feeder_cloud_apis
        if not self.did or not self.cloud or not apis:
            return
        owner_id = str(self.info.get('uid') or self.cloud.user_id or '')
        if not owner_id:
            return

        now_utc = dt.now(timezone.utc)
        attrs = {}
        live_success = False

        if 'eaten_today' in apis:
            tz_offset = self._pet_feeder_tz_offset()
            eaten = await self._fetch_pet_feeder_eaten_today(owner_id, tz_offset, now_utc)
            if eaten is not None:
                attrs['eaten_today'] = eaten
                live_success = True

        if 'desiccant' in apis:
            desiccant, fetched_live = await self._fetch_pet_feeder_desiccant(owner_id, now_utc)
            live_success = live_success or fetched_live
            if desiccant and (live_success or self.available):
                attrs.update(desiccant)

        if attrs:
            if live_success:
                self.available = True
                self.data['updated'] = dt.now()
            self.props.update(attrs)
            self.dispatch(self.decode_attrs(attrs))
        return attrs

    @cached_property
    def custom_miio_properties(self):
        return self.custom_config_list('miio_properties') or []

    async def update_miio_props(self, props=None):
        if not self.local:
            return
        if props is None:
            props = self.custom_miio_properties
        if self.miio2miot:
            attrs = self.miio2miot.only_miio_props(props)
        else:
            try:
                num = self.custom_config_integer('chunk_properties') or 15
                attrs = await self.local.async_get_properties(props, max_properties=num)
            except DeviceException as exc:
                self.log.warning('%s: Got miio properties %s failed: %s', self.name_model, props, exc)
                return
            if len(props) != len(attrs):
                self.props.update({
                    'miio.props': attrs,
                })
                return
        attrs = dict(zip(map(lambda x: f'miio.{x}', props), attrs))
        self.props.update(attrs)
        self.log.info('%s: Got miio properties: %s', self.name_model, attrs)

    @cached_property
    def custom_miio_commands(self):
        return self.custom_config_json('miio_commands') or {}

    async def update_miio_commands(self, commands=None):
        if not self.local:
            return
        if commands is None:
            commands = self.custom_miio_commands
        if isinstance(commands, dict):
            commands = [
                {'method': cmd, **(cfg if isinstance(cfg, dict) else {'values': cfg})}
                for cmd, cfg in commands.items()
            ]
        elif not isinstance(commands, list):
            commands = []
        for cfg in commands:
            cmd = cfg.get('method')
            pms = cfg.get('params') or []
            try:
                attrs = await self.local.async_send(cmd, pms)
            except DeviceException as exc:
                self.log.warning('%s: Send miio command %s(%s) failed: %s', self.name_model, cmd, cfg, exc)
                continue
            props = cfg.get('values', pms) or []
            if len(props) != len(attrs):
                attrs = {
                    f'miio.{cmd}': attrs,
                }
            else:
                attrs = dict(zip(props, attrs))
            self.props.update(attrs)
            self.log.info('%s: Got miio properties: %s', self.name_model, attrs)


class MiotDevice():
    hass: HomeAssistant = None
    miio: AsyncMiIO = None

    def __init__(self, hass: HomeAssistant, miio: AsyncMiIO, logger=None):
        self.hass = hass
        self.miio = miio
        self.log = logger or logging.getLogger(__name__)

    @property
    def host(self):
        return self.miio.addr[0]

    @staticmethod
    def from_device(device: Device):
        host = device.info.host
        token = device.info.token
        if not host or host in ['0.0.0.0']:
            return None
        elif not token:
            return None
        elif device.info.pid in [6, 15, 16, 17]:
            return None
        miio = AsyncMiIO(host, token)
        return MiotDevice(device.hass, miio, device.log)

    async def async_info(self, tries=2, timeout=None):
        send_kwargs = {}
        if timeout is not None:
            send_kwargs['timeout'] = timeout
        resp = await self.miio.send('miIO.info', tries=tries, **send_kwargs)
        self.handle_response(resp, False)
        info = resp.get('result', {}) if resp else resp
        if not info:
            self.log.warning('Got miio info failed: %s', resp)
        return MiioInfo(info)

    async def async_send(self, *args, **kwargs):
        resp = await self.miio.send(*args, **kwargs)
        self.handle_response(resp)
        try:
            return resp['result']
        except KeyError:
            return resp

    async def async_send_chunk(self, method: str, params: list, chunk: int = 0, tries=None, timeout=None):
        if not chunk:
            chunk = 15
        results = []
        send_kwargs = {}
        if tries is not None:
            send_kwargs['tries'] = tries
        if timeout is not None:
            send_kwargs['timeout'] = timeout
        for i in range(0, len(params), chunk):
            resp = await self.miio.send(method, params[i : i + chunk], **send_kwargs)
            if not results:
                self.handle_response(resp)
            if not isinstance(resp, dict) or 'result' not in resp:
                self.log.warning('Got miio chunked properties failed: %s', resp)
                return results
            chunk_results = resp['result']
            if not isinstance(chunk_results, list):
                self.log.warning('Got invalid miio chunked properties result: %s', resp)
                return results
            results += chunk_results
        return results

    def handle_response(self, resp, with_empty=True):
        if resp is None:
            raise DeviceException(f'Unable to discover the device {self.host}')
        if with_empty and not resp:
            raise DeviceException(f'No response from the device {self.host}')

    async def async_get_prop(self, properties, *, max_properties=None, property_getter='get_prop', tries=None, timeout=None):
        return await self.async_get_properties(
            properties,
            max_properties=max_properties,
            property_getter=property_getter,
            tries=tries,
            timeout=timeout,
        )

    async def async_get_properties(self, properties, *, max_properties=None, property_getter='get_properties', tries=None, timeout=None):
        return await self.async_send_chunk(property_getter, properties, max_properties, tries=tries, timeout=timeout)

    async def async_get_properties_for_mapping(self, *, max_properties=None, did=None, mapping=None, tries=None, timeout=None):
        if mapping is None:
            return None
        properties = [
            {'did': f'prop.{v["siid"]}.{v["piid"]}' if did is None else str(did), **v}
            for k, v in mapping.items()
        ]
        return await self.async_get_properties(
            properties,
            max_properties=max_properties,
            tries=tries,
            timeout=timeout,
        )

    def get_max_properties(self, mapping):
        idx = len(mapping)
        if idx < 10:
            return idx
        idx -= 10
        chunks = [
            # 10,11,12,13,14,15,16,17,18,19
            10, 6, 6, 7, 7, 8, 8, 9, 9, 10,
            # 20,21,22,23,24,25,26,27,28,29
            10, 7, 8, 8, 8, 9, 9, 9, 10, 10,
            # 30,31,32,33,34,35,36,37,38,39
            10, 8, 8, 7, 7, 7, 9, 9, 10, 10,
            # 40,41,42,43,44,45,46,47,48,49
            10, 9, 9, 9, 9, 9, 10, 10, 10, 10,
        ]
        return 10 if idx >= len(chunks) else chunks[idx]


class MiioInfo(dict):
    def __getattr__(self, item):
        return self.get(item)

    def __setattr__(self, key, value):
        self[key] = value

    @property
    def network_interface(self):
        return self.get('netif', {})

    @property
    def ip_address(self):
        return self.network_interface.get('localIp')

    @property
    def mac_address(self):
        return self.get('mac')

    @property
    def firmware_version(self):
        return self.get('fw_ver')

    @property
    def hardware_version(self):
        return self.get('hw_ver')

    @property
    def raw(self):
        return dict(self)
