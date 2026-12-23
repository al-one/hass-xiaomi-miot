import logging
from typing import TYPE_CHECKING, Optional, Callable
from functools import cached_property

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity, EntityCategory
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData

from .const import DOMAIN
from .utils import get_customize_via_entity, wildcard_models, CustomConfigHelper
from .miot_spec import MiotService, MiotProperty, MiotAction
from .converters import BaseConv, InfoConv, MiotServiceConv, MiotPropConv, MiotActionConv
from .xiaomi_cloud import CloudSid, MiotCloud

if TYPE_CHECKING:
    from .device import Device

_LOGGER = logging.getLogger(__name__)


class BasicEntity(Entity, CustomConfigHelper):
    hass: HomeAssistant = None
    device: 'Device' = None
    conv: 'BaseConv' = None

    def custom_config(self, key=None, default=None):
        return get_customize_via_entity(self, key, default)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Home Assistant 2026.11+: the entity_id was changed in place."""
        super().async_entity_id_changed(old_entity_id)
        entities = self.hass.data[DOMAIN].get('entities', {})
        if entities.get(old_entity_id) is self:
            del entities[old_entity_id]
            entities[self.entity_id] = self

    def global_config(self, key=None, default=None):
        if not self.hass:
            return default
        cfg = self.hass.data[DOMAIN]['config'] or {}
        return cfg if key is None else cfg.get(key, default)

    def filter_state_attributes(self, dat: dict):
        if exl := self.global_config('exclude_state_attributes'):
            if not isinstance(exl, (list, tuple)):
                exl = [exl]
            dat = {
                k: v
                for k, v in dat.items()
                if k not in exl
            }
        return dat

    @cached_property
    def extra_state_attributes(self):
        if hasattr(self, '_attr_extra_state_attributes'):
            return self.filter_state_attributes(self._attr_extra_state_attributes)
        return None

    async def async_get_properties(self, mapping, update_entity=False, **kwargs):
        return await self.device.async_get_properties(mapping, update_entity, **kwargs)

    async def async_set_property(self, field, value):
        return await self.device.async_set_property(field, value)

    async def async_set_miot_property(self, siid, piid, value, **kwargs):
        return await self.device.async_set_miot_property(siid, piid, value, **kwargs)

    async def async_call_action(self, siid, aiid=None, params=None, **kwargs):
        if isinstance(siid, MiotAction):
            if params is None:
                params = aiid
            action = siid
            siid = action.service.iid
            aiid = action.iid
        return await self.device.async_call_action(siid, aiid, params, **kwargs)

    async def async_miio_command(self, method, params=None, **kwargs):
        if not self.device.local:
            return {'error': 'Unsupported'}
        if params is None:
            params = []
        _LOGGER.debug('%s: Send miio command: %s(%s)', self.device.name_model, method, params)
        return await self.device.local.async_send(method, params)

    async def async_request_xiaomi_api(self, api, data=None, method='POST', crypt=True, **kwargs):
        cloud = self.device.cloud
        if not isinstance(cloud, MiotCloud):
            raise HomeAssistantError('Xiaomi cloud not supported for this entity')
        sid = kwargs.pop('sid', None) or CloudSid.XIAOMIIO
        if isinstance(sid, str):
            try:
                sid = CloudSid(sid)
            except ValueError as exc:
                raise HomeAssistantError('Xiaomi cloud SID not supported') from exc
        cloud = await cloud.async_change_sid(sid)
        if not isinstance(cloud, MiotCloud):
            raise HomeAssistantError('Xiaomi cloud is unavailable')
        if sid != CloudSid.XIAOMIIO and cloud.sid != sid.value:
            raise HomeAssistantError('Xiaomi cloud is unavailable')
        pms = kwargs.pop('params', None)
        dat = data or pms
        result = await cloud.async_request_api(api, data=dat, method=method, crypt=crypt, **kwargs)
        _LOGGER.debug('Xiaomi Api %s: %s', api, result)
        return result


class XEntity(BasicEntity):
    CLS: dict[str, Callable] = {}

    log = _LOGGER
    added = False
    _attr_available = False
    _attr_should_poll = False
    _attr_has_entity_name = True
    _miot_service: Optional[MiotService] = None
    _miot_property: Optional[MiotProperty] = None
    _miot_action: Optional[MiotAction] = None

    def __init__(self, device: 'Device', conv: 'BaseConv'):
        self.device = device
        self.hass = device.hass
        self.conv = conv
        self.attr = conv.full_name
        self.log = device.log
        self._device_marked_unavailable = False

        if isinstance(conv, MiotServiceConv):
            if conv.option.get('use_unique_attr'):
                self.entity_id = device.spec.generate_entity_id(
                    self,
                    conv.attr,
                    conv.domain,
                )
            else:
                self.entity_id = conv.service.generate_entity_id(self, conv.domain)
            self._attr_name = str(conv.service.friendly_desc)
            self._attr_translation_key = conv.service.name
            self._miot_service = conv.service
            self._miot_property = conv.prop

        elif isinstance(conv, MiotPropConv):
            self.entity_id = conv.prop.generate_entity_id(self, conv.domain)
            self._attr_name = str(conv.prop.friendly_desc)
            self._attr_translation_key = conv.prop.friendly_name
            self._miot_service = conv.prop.service
            self._miot_property = conv.prop
            if not conv.prop.readable:
                self._attr_available = True

        elif isinstance(conv, MiotActionConv):
            self.entity_id = device.spec.generate_entity_id(self, conv.action.name, conv.domain)
            self._attr_name = str(conv.action.friendly_desc)
            self._attr_translation_key = conv.action.friendly_name
            self._miot_service = conv.action.service
            self._miot_action = conv.action
            self._miot_property = conv.prop
            self._attr_available = True

        else:
            self.entity_id = device.spec.generate_entity_id(self, conv.attr, conv.domain)
            # self._attr_name = conv.attr.replace('_', '').title()
            self._attr_translation_key = conv.attr
            if isinstance(conv, InfoConv):
                self._attr_available = True

        if name := conv.option.get('name'):
            self._attr_name = name
            self._attr_translation_key = None

        self.listen_attrs = {self.attr} | set(conv.attrs)
        if getattr(self, '_attr_name', None):
            self._attr_name = self._attr_name.replace(device.name, '').strip()
        self._attr_unique_id = f'{device.unique_id}-{convert_unique_id(conv)}'
        self._attr_device_info = self.device.hass_device_info
        self._attr_extra_state_attributes = {}

        self._attr_icon = self.custom_config('icon') or conv.option.get('icon')
        self._attr_device_class = self.custom_config('device_class') or conv.option.get('device_class')

        if self._attr_translation_key:
            self._attr_translation_key = (  # hassfest
                self._attr_translation_key
                .replace(':', '-')
                .replace('.', '-')
            )

        cate = self.custom_config('entity_category') or conv.option.get('entity_category')
        if isinstance(cate, str):
            try:
                cate = EntityCategory(cate)
            except Exception:
                cate = None
        if cate:
            self._attr_entity_category = cate
        else:
            cats = {
                'configuration_entities': EntityCategory.CONFIG,
                'diagnostic_entities': EntityCategory.DIAGNOSTIC,
            }
            for k, v in cats.items():
                names = self.custom_config_list(k) or []
                if self._miot_property and self._miot_property.in_list(names):
                    self._attr_entity_category = v
                    break
                if self._miot_action and self._miot_action.in_list(names):
                    self._attr_entity_category = v
                    break

        self.on_init()
        self.device.add_listener(self.on_device_update)

    @cached_property
    def model(self):
        return self.device.model

    @cached_property
    def unique_mac(self):
        return self.device.info.unique_id

    def on_init(self):
        """Run on class init."""

    async def async_update(self):
        await self.device.update_status()

    def on_device_update(self, data: dict, only_info=False):
        state_change = False
        available = self.device.available

        if not only_info:
            pass
        elif isinstance(self.conv, InfoConv):
            self._attr_available = available = True
            self._attr_icon = data.get('icon', self._attr_icon)
            old_data = self._attr_extra_state_attributes.copy()
            old_data.pop('updated_at', None)
            if data == old_data:
                return
            data['updated_at'] = str(self.device.data.get('updated', ''))
            self._attr_extra_state_attributes = data
        else:
            return

        if keys := self.listen_attrs & data.keys():
            self._attr_available = available
            self._device_marked_unavailable = not available
            self.set_state(data)
            state_change = True
            for key in keys:
                if conv := self.device.find_converter(key):
                    self._attr_extra_state_attributes[conv.attr] = self.device.props.get(conv.attr)

        elif not only_info and not isinstance(self.conv, InfoConv):
            if not available and self._attr_available:
                self._attr_available = False
                self._device_marked_unavailable = True
                state_change = True
            elif available and self._device_marked_unavailable:
                self._device_marked_unavailable = False
                if not self._attr_available:
                    self._attr_available = True
                    state_change = True

        if state_change and self.added:
            self._async_write_ha_state()
            state = data.get(self.attr, data)
            _LOGGER.debug('%s: Entity state updated: %s', self.entity_id, state)

    def get_state(self) -> dict:
        """Run before entity remove if entity is subclass from RestoreEntity."""
        return {}

    def set_state(self, data: dict):
        """Run on data from device."""
        self._attr_state = data.get(self.attr)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        # filter None values
        if state := {k: v for k, v in self.get_state().items() if v is not None}:
            return RestoredExtraData(state)
        return None

    async def async_added_to_hass(self) -> None:
        self.added = True
        self.hass.data[DOMAIN]['entities'][self.entity_id] = self
        # Renaming the entity_id may remove and re-add this same object
        self.device.add_listener(self.on_device_update)

        if call := getattr(self, 'async_get_last_extra_data', None):
            data: RestoredExtraData = await call()
            if data and self.listen_attrs & data.as_dict().keys():
                self.set_state(data.as_dict())

    async def async_will_remove_from_hass(self) -> None:
        self.device.remove_listener(self.on_device_update)

    @cached_property
    def customize_keys(self):
        keys = []
        prop = getattr(self.conv, 'prop', None)
        action = getattr(self.conv, 'action', None)
        for mod in wildcard_models(self.device.model):
            if isinstance(action, MiotAction):
                keys.append(f'{mod}:{action.full_name}')
                keys.append(f'{mod}:{action.name}')
            if isinstance(prop, MiotProperty):
                keys.append(f'{mod}:{prop.full_name}')
                keys.append(f'{mod}:{prop.name}')
            if self.attr and not (prop or action):
                keys.append(f'{mod}:{self.conv.attr}')
        return keys


def convert_unique_id(conv: 'BaseConv'):
    if uid := conv.option.get('unique_id'):
        return uid
    if conv.option.get('use_unique_attr'):
        return conv.attr

    service = getattr(conv, 'service', None)
    if isinstance(conv, MiotServiceConv) and isinstance(service, MiotService):
        return service.iid

    action = getattr(conv, 'action', None)
    if isinstance(action, MiotAction):
        return action.unique_name

    prop = getattr(conv, 'prop', None)
    if isinstance(prop, MiotProperty):
        return prop.unique_name

    return conv.attr
