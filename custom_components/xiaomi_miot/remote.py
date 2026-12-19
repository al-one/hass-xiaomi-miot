"""Support remote entity for Xiaomi Miot."""
import logging
import asyncio
from datetime import datetime, time, timedelta
from functools import partial

from homeassistant.const import (
    CONF_HOST,
    CONF_TOKEN,
)
from homeassistant.components import remote, persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt
from homeassistant.components.remote import (
    DOMAIN as ENTITY_DOMAIN,
    RemoteEntity,
    RemoteEntityFeature,
)

from . import (
    DOMAIN,
    CONF_MODEL,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    MiotEntity,
    async_setup_config_entry,
)
from .core.utils import (
    split_entity_id,
    slugify_object_id,
    get_translations,
    DeviceException,
)
from .core.miot_spec import MiotSpec
from .core.xiaomi_cloud import (
    MiotCloud,
    MiCloudException,
)

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'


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
        host = config.get(CONF_HOST)
        token = config.get(CONF_TOKEN)
        if model == 'lumi.acpartner.v3':
            entities.append(AcpartnerRemoteEntity(config, spec))
        elif spec.name in ['remote_control', 'ir_remote_control']:
            if 'chuangmi.remote.' in model or 'chuangmi.ir.' in model:
                ChuangmiIr = await hass.async_add_executor_job(import_miio_chuangmi_remote)
                device = ChuangmiIr(host, token)
                entities.append(MiotRemoteEntity(config, spec, device))
        elif model in [
            'xiaomi.wifispeaker.l05c',
            'xiaomi.wifispeaker.lx5a',
            'xiaomi.wifispeaker.lx06',
            'xiaomi.wifispeaker.oh2p',
            'lumi.acpartner.v1',
            'lumi.acpartner.v2',
            'lumi.acpartner.mcn04',
        ]:
            entities.append(MiotRemoteEntity(config, spec))
    for entity in entities:
        hass.data[DOMAIN]['entities'][entity.unique_id] = entity
    async_add_entities(entities, update_before_add=True)


def import_miio_chuangmi_remote():
    try:
        from miio import ChuangmiIr
    except (ModuleNotFoundError, ImportError):
        from miio.integrations.chuangmi.remote import ChuangmiIr
    return ChuangmiIr


class MiotRemoteEntity(MiotEntity, RemoteEntity):
    _entity_domain = ENTITY_DOMAIN
    def __init__(self, config, miot_spec: MiotSpec, device=None):
        self._miot_spec = miot_spec
        super().__init__(miot_service=None, device=device, config=config, logger=_LOGGER)
        self._attr_should_poll = False
        self._supported_features = RemoteEntityFeature.LEARN_COMMAND
        self._translations = get_translations('ir_devices')
        if self.entity_id:
            obj = split_entity_id(self.entity_id)[1]
            self.entity_id = f'{ENTITY_DOMAIN}.{slugify_object_id(obj)}'

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        did = self.miot_did
        mic = self.miot_cloud
        irs = []
        if did and isinstance(mic, MiotCloud):
            rdt = await mic.async_request_api('v2/irdevice/controllers', {'parent_id': did}) or {}
            rds = (rdt.get('result') or {}).get('controllers') or []
            if not rdt:
                dls = await mic.async_get_devices() or []
                for d in dls:
                    if did == d.get('parent_id'):
                        rds.append(d)
            for d in rds:
                ird = d.get('did')
                rdt = await mic.async_request_api('v2/irdevice/controller/keys', {'did': ird}) or {}
                kys = (rdt.get('result') or {}).get('keys', {})
                irs.append({
                    'did': ird,
                    'name': d.get('name'),
                    'keys': kys,
                })
                add_selects = self._add_entities.get('select')
                if not kys:
                    self.logger.info('%s: IR device %s(%s) have no keys: %s', self.name_model, ird, d.get('name'), rdt)
                elif add_selects and ird not in self._subs:
                    from .select import SelectSubEntity
                    ols = []
                    for k in kys:
                        nam = k.get('display_name') or k.get('name')
                        if not nam:
                            continue
                        nam = self._translations.get(nam, nam)
                        ols.append(nam)
                    self._subs[ird] = SelectSubEntity(self, ird, option={
                        'name': d.get('name'),
                        'entity_id': slugify_object_id(f'remote_{ird}'),
                        'options': ols,
                        'async_select_option': self.async_press_ir_key,
                    })
                    add_selects([self._subs[ird]], update_before_add=False)
        if irs:
            self._state_attrs['ir_devices'] = irs

    def is_on(self):
        return True

    async def async_send_command(self, command, **kwargs):
        """Send commands to a device."""
        repeat = kwargs.get(remote.ATTR_NUM_REPEATS, remote.DEFAULT_NUM_REPEATS)
        delays = kwargs.get(remote.ATTR_DELAY_SECS, remote.DEFAULT_DELAY_SECS)
        did = kwargs.get(remote.ATTR_DEVICE)
        for _ in range(repeat):
            for cmd in command:
                try:
                    if f'{cmd}'[:4] == 'key:':
                        ret = await self.async_send_cloud_command(did, cmd)
                    elif f'{cmd}'.startswith('FE'):
                        ret = await self.miot_device.async_send('send_ir_code', [cmd])
                    else:
                        ret = self.hass.async_add_executor_job(self.miot_device.play, cmd)
                    self.logger.info('%s: Send IR command %s(%s) result: %s', self.name_model, cmd, kwargs, ret)
                except (DeviceException, MiCloudException) as exc:
                    self.logger.error('%s: Send IR command %s(%s) failed: %s', self.name_model, cmd, kwargs, exc)
                await asyncio.sleep(delays)

    async def async_send_cloud_command(self, did, command):
        key = f'{command}'
        if key[:4] == 'key:':
            key = key[4:]
        try:
            key = int(key)
        except (TypeError, ValueError):
            key = None
        if not did or not key:
            self.logger.warning('%s: IR command %s to %s invalid for cloud.', self.name_model, command, did)
            return False
        mic = self.miot_cloud
        if not mic:
            return False
        res = await mic.async_request_api('v2/irdevice/controller/key/click', {
            'did': did,
            'key_id': key,
        }) or {}
        if res.get('code'):
            self.logger.warning('%s: Send IR command %s(%s) failed: %s', self.name_model, command, did, res)
        return res

    async def async_learn_command(self, **kwargs):
        """Learn a command from a device."""
        if not self.miot_device:
            return {'error': f'Not support for {self.model}'}
        timeout = int(kwargs.get(remote.ATTR_TIMEOUT) or 30)
        res = {}
        key = int(kwargs.get(remote.ATTR_DEVICE, 999999))
        try:
            for idx in range(timeout):
                if hasattr(self.miot_device, 'read'):
                    learn = self.hass.async_add_executor_job(self.miot_device.learn, key)
                    read = self.hass.async_add_executor_job(self.miot_device.read, key)
                else:
                    learn = self.miot_device.async_send('start_ir_learn', [key])
                    read = self.miot_device.async_send('get_ir_learn_result')
                if idx == 0:
                    await learn
                await asyncio.sleep(1)
                res = await read
                if isinstance(res, dict) and res.get('code'):
                    break
                if isinstance(res, list) and res and str(res[0]).startswith('FE'):
                    # lumi.acpartner.v*
                    res = {'result': res}
                    break
        except Exception as exc:
            res = {'error': f'{exc}'}
            self.logger.warning(
                '%s: Learn command failed, the device ID must between 1 and 1000000. %s',
                self.name_model, exc,
            )
        persistent_notification.async_create(
            self.hass,
            f'{res}',
            'Remote learn result',
            f'{DOMAIN}-remote-learn',
        )
        return res

    def delete_command(self, **kwargs):
        """Delete commands from the database."""
        raise NotImplementedError()

    async def async_press_ir_key(self, select, **kwargs):
        key = None
        did = kwargs.get('attr')
        for d in self._state_attrs.get('ir_devices', []):
            if did and did != d.get('did'):
                continue
            for k in d.get('keys', []):
                if select not in [
                    k.get('display_name'),
                    k.get('name'),
                    self._translations.get(k.get('display_name') or k.get('name')),
                ]:
                    continue
                key = k.get('id')
        if key:
            return await self.async_send_cloud_command(did, key)
        return False



class AcpartnerRemoteEntity(MiotRemoteEntity):
    """Alarm clock support for the Aqara AC Partner v3."""

    _scene_identify = 'lumi_gateway_clock_timer'
    _scene_type = 8
    _scene_method = 'play_alarm_clock'

    def __init__(self, config, miot_spec: MiotSpec):
        super().__init__(config, miot_spec)
        self._alarm_lock = asyncio.Lock()

    async def _async_scene_request(self, api, data):
        response = await self.async_request_xiaomi_api(api, data=data)
        if not isinstance(response, dict) or response.get('code') != 0 or response.get('error'):
            raise HomeAssistantError(f'Xiaomi cloud did not complete {api}')
        return response.get('result')

    async def _async_list_alarm_scenes(self, did):
        result = await self._async_scene_request('scene/list', {
            'did': did, 'st_id': self._scene_type, 'identify': self._scene_identify,
        })
        if isinstance(result, dict):
            result = list(result.values())
        if not isinstance(result, list):
            raise HomeAssistantError('Xiaomi cloud returned an invalid alarm scene list')
        return {
            str(scene['us_id']): scene
            for scene in result
            if isinstance(scene, dict)
            and scene.get('us_id')
            and scene.get('st_id') == self._scene_type
            and scene.get('identify') == self._scene_identify
            and scene.get('authed') == [did]
            and isinstance(scene.get('setting'), dict)
            and scene['setting'].get('on_method') == self._scene_method
        }

    @staticmethod
    def _alarm_scene_response(scene):
        setting = scene['setting']
        return {
            'us_id': str(scene['us_id']),
            'name': scene.get('name', ''),
            'schedule': setting.get('on_time'),
            'enabled': str(setting.get('enable_timer')) == '1',
        }

    @staticmethod
    def _alarm_schedule(schedule, hour, minute, days, date):
        parts = schedule.split() if isinstance(schedule, str) else []
        if len(parts) != 5:
            raise HomeAssistantError('The alarm scene does not have a supported schedule')
        if hour is not None:
            parts[1] = str(hour)
        if minute is not None:
            parts[0] = str(minute)
        if date is not None:
            try:
                alarm_at = datetime.combine(date, time(int(parts[1]), int(parts[0])))
            except ValueError as exc:
                raise HomeAssistantError('A date alarm requires a specific hour and minute') from exc
            # Xiaomi stores month and day without a year.
            remaining = alarm_at - dt.now().replace(tzinfo=None)
            if not timedelta(0) < remaining <= timedelta(days=365):
                raise HomeAssistantError('Alarm date and time must be in the next 365 days')
            parts[2:] = [str(date.day), str(date.month), '*']
        elif days is not None:
            # The action uses Monday=bit 0. Cron uses Sunday=0.
            weekdays = ','.join(str((index + 1) % 7) for index in range(7) if days & (1 << index))
            parts[2:] = ['*', '*', '*' if days == 127 else weekdays]
        return ' '.join(parts)

    async def async_acpartner_alarm_scene(
        self, operation, us_id=None, hour=None, minute=None, days=None, date=None, name=None, enabled=None,
    ):
        did = str(self.miot_did or '')
        if not did:
            raise HomeAssistantError('Xiaomi cloud device ID is unavailable')
        async with self._alarm_lock:
            scenes = await self._async_list_alarm_scenes(did)
            if operation == 'list':
                return {'alarms': [self._alarm_scene_response(scene) for scene in scenes.values()]}
            if operation == 'create':
                return await self._async_create_alarm_scene(
                    did, scenes, hour, minute, days, date, name, enabled,
                )

            if us_id not in scenes:
                raise HomeAssistantError('Alarm scene ID was not found on the target AC Partner')
            scene = scenes[us_id]
            setting = dict(scene['setting'])
            if operation == 'disable':
                enabled = False
            if enabled is not None:
                setting['enable_timer'] = '1' if enabled else '0'
            if any(value is not None for value in (hour, minute, days, date)):
                setting['on_time'] = self._alarm_schedule(
                    setting.get('on_time'), hour, minute, days, date,
                )
            return await self._async_save_alarm_scene(
                did, us_id, scene['name'] if name is None else name, setting, scenes,
            )

    async def _async_create_alarm_scene(self, did, scenes, hour, minute, days, date, name, enabled):
        schedule = self._alarm_schedule('0 0 * * *', hour, minute, days, date)
        setting = {
            'enable_timer': '0' if enabled is False else '1',
            'enable_timer_on': '1',
            'enable_timer_off': '0',
            'on_time': schedule,
            'off_time': schedule,
            'on_method': self._scene_method,
            'off_method': self._scene_method,
            'on_param': ['on', '20', 50],
            'off_param': '',
            'on_filter': '',
            'off_filter': '',
            'timer_type': '0',
        }
        return await self._async_save_alarm_scene(did, '0', name or 'Alarm', setting, scenes)

    async def _async_save_alarm_scene(self, did, us_id, name, setting, previous):
        data = {
            'did': did, 'st_id': self._scene_type, 'identify': self._scene_identify,
            'authed': [did], 'us_id': us_id, 'name': name, 'setting': setting,
        }
        try:
            reply = await self._async_scene_request('scene/edit', data)
        except (HomeAssistantError, MiCloudException) as exc:
            raise HomeAssistantError('Alarm scene write outcome is uncertain. List alarms before retrying.') from exc
        if not isinstance(reply, dict) or reply.get('status') != 0 or not reply.get('us_id'):
            raise HomeAssistantError('Xiaomi did not acknowledge the alarm scene write. List alarms before retrying.')
        saved_id = str(reply['us_id'])
        if (us_id == '0' and saved_id in previous) or (us_id != '0' and saved_id != us_id):
            raise HomeAssistantError('Xiaomi returned an unexpected alarm scene ID. List alarms before retrying.')
        try:
            saved = (await self._async_list_alarm_scenes(did)).get(saved_id)
        except (HomeAssistantError, MiCloudException) as exc:
            raise HomeAssistantError('Alarm scene was saved, but readback failed. List alarms before retrying.') from exc
        # Xiaomi may mirror on_time into off_time when the off trigger is disabled.
        expected = dict(setting)
        if expected.get('enable_timer_off') == '0':
            expected.pop('off_time', None)
        if (
            saved is None or saved.get('name') != name
            or any(saved['setting'].get(key) != value for key, value in expected.items())
        ):
            raise HomeAssistantError('Alarm scene readback did not match the requested settings')
        return self._alarm_scene_response(saved)
