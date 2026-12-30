"""Support for Xiaomi switches."""
import logging
from datetime import timedelta

from homeassistant.components.switch import (
    DOMAIN as ENTITY_DOMAIN,
    SwitchEntity as BaseEntity,
    SwitchDeviceClass,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import (
    DOMAIN,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    XEntity,
    MiotToggleEntity,
    ToggleSubEntity,
    async_setup_config_entry,
)
from .core.miot_spec import MiotService
from .core.utils import DeviceException

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'


async def async_setup_entry(hass, config_entry, async_add_entities):
    entry = HassEntry.init(hass, config_entry)
    for device in entry.devices.values():
        if device.model == 'xiaomi.aircondition.ma1':
            _add_self_clean_switch(device)
    entry.new_adder(ENTITY_DOMAIN, async_add_entities)
    await async_setup_config_entry(hass, config_entry, async_setup_platform, async_add_entities, ENTITY_DOMAIN)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    hass.data.setdefault(DATA_KEY, {})
    hass.data[DOMAIN]['add_entities'][ENTITY_DOMAIN] = async_add_entities
    config['hass'] = hass


class SwitchEntity(XEntity, BaseEntity, RestoreEntity):
    def get_state(self) -> dict:
        return {self.attr: self._attr_is_on}

    def set_state(self, data: dict):
        val = self.conv.value_from_dict(data)
        if val is None:
            return
        self._attr_is_on = bool(val)

    async def async_turn_on(self):
        await self.device.async_write({self.attr: True})

    async def async_turn_off(self):
        await self.device.async_write({self.attr: False})


XEntity.CLS[ENTITY_DOMAIN] = SwitchEntity


def _add_self_clean_switch(device):
    if not device.miio2miot or not device.use_local:
        return
    prop = device.spec.get_property('maintenance.clean')
    if not prop or prop.full_name not in device.miot_mapping():
        return
    # Reuse a manually configured switch instead of exposing two controls.
    conv = device.find_converter(f'switch.{prop.full_name}') or device.add_converter_by_property(
        prop, domain=ENTITY_DOMAIN,
    )
    conv.with_option(entity_type='ma1_self_clean', name='Self-clean', icon='mdi:air-filter')


class Ma1SelfCleanSwitch(XEntity, BaseEntity):
    """MA1 reports running, percent, stage and whether stopping is allowed."""

    _stages = {1: 'condensing', 2: 'freezing', 3: 'defrosting', 4: 'drying'}

    @staticmethod
    def _parse(value):
        if not isinstance(value, str):
            return None
        try:
            active, progress, stage, stoppable = map(int, value.split(','))
        except ValueError:
            return None
        if active not in (0, 1) or stoppable not in (0, 1) or not -1 <= progress <= 100:
            return None
        return bool(active), progress, stage, bool(stoppable)

    def set_state(self, data):
        status = self._parse(self.conv.value_from_dict(data))
        attrs = self._attr_extra_state_attributes
        if status is None:
            self._attr_is_on = None
            attrs.clear()
            return
        active, progress, stage, stoppable = status
        running = active and progress != 100
        phase = 'completed' if progress == 100 else 'idle'
        eta = None
        if running:
            phase = self._stages.get(stage, 'unknown')
            # The device reports progress only. Mi Home estimates a 30-minute cycle.
            if self._attr_is_on and attrs.get('progress') == progress:
                eta = attrs.get('estimated_finish')
            elif progress >= 0:
                remaining = timedelta(minutes=30) * (100 - progress) / 100
                eta = (dt_util.now() + remaining).isoformat(timespec='seconds')
        self._attr_is_on = running
        attrs.update({
            'stage': phase,
            'progress': progress if progress >= 0 else None,
            'can_stop': running and stoppable,
            'estimated_finish': eta,
        })

    async def async_turn_on(self, **kwargs):
        await self._async_set_clean(True)

    async def async_turn_off(self, **kwargs):
        await self._async_set_clean(False)

    async def _async_set_clean(self, enable):
        local = self.device.local
        if not local:
            raise HomeAssistantError('Self-clean requires a local connection')
        try:
            # Read again before acting. A cleaning stage can become non-interruptible between polls.
            result = await local.async_send('get_prop', ['clean'])
            status = self._parse(result[0]) if isinstance(result, list) and len(result) == 1 else None
            if status is None:
                raise HomeAssistantError('Cannot read self-clean status')
            active, progress, _, stoppable = status
            if enable == active or (active and progress == 100):
                return
            if enable:
                if await local.async_send('get_prop', ['power']) != [0]:
                    raise HomeAssistantError('Turn off the air conditioner before starting self-clean')
            elif not stoppable:
                raise HomeAssistantError('Self-clean cannot be stopped during this stage')
            if await local.async_send('set_clean', [int(enable)], tries=1) != ['ok']:
                raise HomeAssistantError('Air conditioner did not acknowledge self-clean')
        except (DeviceException, OSError) as exc:
            raise HomeAssistantError('Self-clean command failed') from exc
        await self.device.update_main_status()


XEntity.CLS['ma1_self_clean'] = Ma1SelfCleanSwitch


class MiotSwitchEntity(MiotToggleEntity, BaseEntity):
    _entity_domain = ENTITY_DOMAIN
    def __init__(self, config: dict, miot_service: MiotService):
        super().__init__(miot_service, config=config, logger=_LOGGER)
        self._attr_icon = self._miot_service.entity_icon

    @property
    def device_class(self):
        if cls := self.get_device_class(SwitchDeviceClass):
            return cls
        typ = f'{self.model} {self._miot_service.spec.type}'
        if 'outlet' in typ or '.plug.' in typ:
            return SwitchDeviceClass.OUTLET
        return SwitchDeviceClass.SWITCH


class SwitchSubEntity(ToggleSubEntity, BaseEntity):
    def __init__(self, parent, attr='switch', option=None, **kwargs):
        kwargs.setdefault('domain', ENTITY_DOMAIN)
        super().__init__(parent, attr, option, **kwargs)

    def update(self, data=None):
        super().update(data)
