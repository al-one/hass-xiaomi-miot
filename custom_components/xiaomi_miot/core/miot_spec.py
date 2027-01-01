import logging
import asyncio
import platform
import random
import time
import re
from functools import cached_property
from collections.abc import Iterable

from homeassistant.core import HomeAssistant
from homeassistant.const import (
    LIGHT_LUX,
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.util.dt import now
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.storage import Store
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DOMAIN,
    TRANSLATION_LANGUAGES,
    UnitOfDensity,
    UnitOfRatio,
)
from .utils import get_translation_langs, convert_globs_to_pattern

_LOGGER = logging.getLogger(__name__)
RE_CJK = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')

# https://iot.mi.com/new/doc/accesses/direct-access/other-platform-access/control-api#MIOT%E7%8A%B6%E6%80%81%E7%A0%81
SPEC_ERRORS = {
    '000': 'Unknown',
    '001': 'Device does not exist',
    '002': 'Service does not exist',
    '003': 'Property does not exist',
    '004': 'Event does not exist',
    '005': 'Action does not exist',
    '006': 'Device description not found',
    '007': 'Device cloud not found',
    '008': 'Invalid IID (PID, SID, AID, etc.)',
    '009': 'Scene does not exist',
    '011': 'Device offline',
    '013': 'Property is not readable',
    '023': 'Property is not writable',
    '033': 'Property cannot be subscribed',
    '043': 'Property value error',
    '034': 'Action return value error',
    '015': 'Action execution error',
    '025': 'The number of action parameters does not match',
    '035': 'Action parameter error',
    '036': 'Device operation timeout',
    '100': 'The device cannot be operated in its current state',
    '101': 'IR device does not support this operation',
    '901': 'Token does not exist or expires',
    '902': 'Token is invalid',
    '903': 'Authorization expired',
    '904': 'Unauthorized voice device',
    '905': 'Device not bound',
    '999': 'Feature not online',
    '-4001': 'Property is not readable',
    '-4002': 'Property is not writable',
    '-4003': 'Property/Action/Event does not exist',
    '-4004': 'Other internal errors',
    '-4005': 'Property value error',
    '-4006': 'Action in parameters error',
    '-4007': 'did error',
}


# https://iot.mi.com/new/doc/tools-and-resources/design/spec/overall
# https://iot.mi.com/new/doc/tools-and-resources/design/spec/xiaoai
# https://iot.mi.com/new/doc/tools-and-resources/design/spec/shortcut
class MiotSpecInstance:
    def __init__(self, dat: dict):
        self.raw = dat
        self.iid = int(dat.get('iid') or 0)
        self.type = str(dat.get('type') or '')
        self.name = self.name_by_type(self.type)
        self.description = dat.get('description') or ''

    @staticmethod
    def format_name(nam):
        nam = f'{nam}'.strip()
        nam = re.sub(r'\W+', '_', nam).lower()
        return nam

    @staticmethod
    def format_desc_name(des, nam):
        des = str(des or '').strip()
        return MiotSpecInstance.format_name(des if des and des.isascii() else nam)

    @staticmethod
    def name_by_type(typ):
        arr = f'{typ}:::'.split(':')
        nam = arr[3] or ''
        return MiotSpecInstance.format_name(nam)

    @property
    def translation_keys(self):
        return ['_globals']

    @cached_property
    def translations(self):
        dic = TRANSLATION_LANGUAGES
        kls = self.translation_keys
        for k in kls:
            d = dic.get(k)
            if not isinstance(d, dict):
                continue
            dic = {**dic, **d}
        return dic

    def get_translation(self, des, viid=None, spec=True):
        dls = [
            des.lower(),
            des,
            des.replace('-', ' ').lower(),
            des.replace('-', ' '),
        ]
        tls = self.translations
        for d in dls:
            if d not in tls:
                continue
            ret = tls[d]
            if isinstance(ret, dict):
                if d not in ret:
                    continue
                ret = ret[d]
            return ret

        fun = getattr(self, 'get_spec_translation', None)
        ret = fun(viid=viid) if fun and spec else None
        if ret:
            return ret
        return des

    @staticmethod
    def spec_error(errno):
        err = f'{errno}'
        cod = err
        if err[:3] == '-70':
            cod = err[-3:]
        if cod in SPEC_ERRORS:
            err += f' {SPEC_ERRORS.get(cod)}'
        return err

    def __repr__(self):
        return f'{self.__class__.__name__}({self.type})'


# https://iot.mi.com/new/doc/design/spec/xiaoai
class MiotSpec(MiotSpecInstance):
    def __init__(self, hass: HomeAssistant, dat: dict, translations=None, trans_options=None):
        self.hass = hass
        self.trans_options = trans_options
        self.spec_translations = translations or {}
        super().__init__(dat)
        self.services = {}
        self.services_count = {}
        self.services_properties = {}
        self.specs = {}
        self.custom_mapping = None
        self.custom_mapping_names = {}
        self.extend_specs(services=dat.get('services') or [])

    def extend_specs(self, services: list):
        for s in (services or []):
            srv = MiotService(s, self)
            if srv.iid in self.services:
                self.services[srv.iid].extend_specs(
                    properties=s.get('properties') or [],
                    actions=s.get('actions') or [],
                )
            elif srv.name:
                self.services[srv.iid] = srv

    def services_mapping(self, *args, **kwargs):
        dat = None
        eps = kwargs.pop('exclude_properties', [])
        ips = kwargs.pop('include_properties', [])
        urp = kwargs.pop('unreadable_properties', None)
        sls = self.get_services(*args, **kwargs)
        if self.custom_mapping:
            sis = list(map(lambda x: x.iid, sls))
            dat = {
                k: v
                for k, v in self.custom_mapping.items()
                if v.get('siid') in sis
            }
            return dat
        for s in sls:
            if dat is None:
                dat = {}
            nxt = s.mapping(excludes=eps, includes=ips, unreadable_properties=urp) or {}
            dat.update({**nxt, **dat})
        return dat

    def set_custom_mapping(self, mapping: dict):
        self.custom_mapping = mapping
        self.custom_mapping_names = {}
        for k, v in mapping.items():
            u = self.unique_prop(v, valid=True)
            if not u:
                continue
            self.custom_mapping_names[u] = k
        for s in self.services.values():
            for p in s.properties.values():
                u = self.unique_prop(s.iid, p.iid)
                n = self.custom_mapping_names.get(u)
                if not n:
                    continue
                p.full_name = n

    def get_services(self, *args, **kwargs):
        excludes = kwargs.get('excludes') or []
        excludes.append('device_information')
        return [
            s
            for s in self.services.values()
            if not s.in_list(excludes) and (not args or s.in_list(args))
        ]

    def get_service(self, *args):
        for a in args:
            for s in self.services.values():
                if not s.in_list([a]):
                    continue
                return s
        return None

    def first_service(self):
        for s in self.get_services():
            return s
        return None

    def get_property(self, *args, only_format=None, exclude_format=None):
        for srv in self.services.values():
            if p := srv.get_property(*args, only_format=only_format, exclude_format=exclude_format):
                return p
        return None

    def get_properties(self, *args, only_format=None, exclude_format=None):
        lst = []
        for srv in self.services.values():
            lst.extend(srv.get_properties(*args, only_format=only_format, exclude_format=exclude_format))
        return lst

    def generate_entity_id(self, entity, suffix=None, domain=None):
        return self.generate_entity_id_by_mac(entity.unique_mac, suffix, domain)

    def generate_entity_id_by_mac(self, mac, suffix=None, domain=None):
        mod = f'{self.type}::::'.split(':')[5]
        if not mod:
            return None
        mac = re.sub(r'[\W_]+', '', mac)
        eid = f'{mod}_{mac[-4:]}'
        if suffix:
            eid = f'{eid}_{suffix}'
        eid = re.sub(r'\W+', '_', eid).lower()
        if not domain:
            domain = DOMAIN
        return f'{domain}.{eid}'

    def is_english_locale(self):
        hass = self.hass
        if not hass:
            return False
        lang = None
        if isinstance(getattr(hass, 'data', None), dict):
            dom = hass.data.get(DOMAIN)
            if isinstance(dom, dict):
                cfg = dom.get('config')
                if isinstance(cfg, dict):
                    lang = cfg.get('language')
        if not lang:
            lang = getattr(getattr(hass, 'config', None), 'language', None)
        lang = str(lang or '').strip().lower()
        return lang == 'en' or lang.startswith(('en-', 'en_'))

    def get_spec_translation(self, siid, piid=None, aiid=None, viid=None):
        if viid != None and not self.trans_options:
            return None
        key = MiotSpec.spec_lang_key(siid, piid=piid, aiid=aiid, viid=viid)
        langs = get_translation_langs(self.hass, list(self.spec_translations.keys()))
        for lang in langs:
            dic = self.spec_translations.get(lang) or {}
            val = dic.get(key)
            if val != None:
                return val
        return None

    @staticmethod
    async def async_from_model(hass, model, use_remote=False):
        typ = await MiotSpec.async_get_model_type(hass, model, use_remote)
        return await MiotSpec.async_from_type(hass, typ)

    @staticmethod
    async def async_get_model_type(hass, model, use_remote=False):
        if not model:
            return None
        fnm = f'{DOMAIN}/instances.json'
        store = Store(hass, 1, fnm)
        try:
            cached = await store.async_load() or {}
        except (ValueError, HomeAssistantError):
            await store.async_remove()
            cached = {}
        now = int(time.time())
        dat = {}
        if not use_remote:
            dat = cached
            ptm = dat.pop('_updated_time', 0)
            if dat and now - ptm > 86400 * 7:
                dat = {}
        if not dat:
            try:
                url = '/miot-spec-v2/instances?status=all'
                dat = await MiotSpec.async_download_miot_spec(hass, url, tries=3, timeout=90)
                if dat:
                    sdt = {
                        '_updated_time': now,
                    }
                    for v in (dat.get('instances') or []):
                        m = v.get('model')
                        o = sdt.get(m) or {}
                        if o:
                            if o.get('status') == 'released' and v.get('status') != o.get('status'):
                                continue
                            if v.get('version') < o.get('version'):
                                continue
                        v.pop('model', None)
                        sdt[m] = v
                    await store.async_save(sdt)
                    dat = sdt
                    _LOGGER.info(
                        'Renew miot spec instances: %s, count: %s, model: %s',
                        fnm, len(sdt) - 1, model,
                    )
            except Exception as exc:
                if not cached:
                    raise exc
                dat = cached
                _LOGGER.warning('Get miot specs filed: %s, use cached.', exc)
        typ = None
        if 'instances' in dat:
            for v in (dat.get('instances') or []):
                if model == v.get('model'):
                    typ = v.get('type')
                    break
        elif model in dat:
            typ = dat[model].get('type')
        return typ

    @staticmethod
    async def async_from_type(hass, typ, trans_options=False):
        if not typ:
            return None
        fnm = f'{DOMAIN}/{typ}.json'
        if platform.system() == 'Windows':
            fnm = fnm.replace(':', '_')
        store = Store(hass, 1, fnm)
        try:
            cached = await store.async_load() or {}
        except (ValueError, HomeAssistantError):
            await store.async_remove()
            cached = {}
        dat = cached
        ptm = dat.pop('_updated_time', 0)
        now = int(time.time())
        ttl = 60
        if dat.get('services'):
            ttl = 86400 * random.randint(30, 50)
        if dat and now - ptm > ttl:
            dat = {}
        if not dat.get('type'):
            try:
                url = f'/miot-spec-v2/instance?type={typ}'
                dat = await MiotSpec.async_download_miot_spec(hass, url, tries=3)
                dat['_updated_time'] = now
                await store.async_save(dat)
            except Exception as exc:
                if cached:
                    dat = cached
                else:
                    dat = {
                        'type': typ or 'unknown',
                        'exception': f'{exc}',
                        '_updated_time': now,
                    }
                    await store.async_save(dat)
                    _LOGGER.warning('Get miot-spec for %s failed: %s', typ, exc)

        translations = await MiotSpec.async_get_langs(hass, typ)
        return MiotSpec(hass, dat, translations, trans_options=trans_options)

    @staticmethod
    def unique_prop(siid, piid=None, aiid=None, eiid=None, valid=False):
        if isinstance(siid, dict):
            piid = piid or siid.get('piid')
            aiid = aiid or siid.get('aiid')
            eiid = eiid or siid.get('eiid')
            siid = siid.get('siid')
        typ = 'prop'
        iid = piid
        if aiid:
            typ = 'action'
            iid = aiid
        if eiid:
            typ = 'event'
            iid = eiid
        if valid and not iid:
            return None
        return f'{typ}.{siid}.{iid}'

    @staticmethod
    def spec_lang_key(siid, piid=None, aiid=None, viid=None):
        key = f'service:{siid:03}'
        if aiid != None:
            return f'{key}:action:{aiid:03}'
        if piid != None:
            key = f'{key}:property:{piid:03}'
        if viid != None:
            key = f'{key}:valuelist:{viid:03}'
        return key

    @staticmethod
    async def async_get_langs(hass, typ):
        if not typ:
            return None
        fnm = f'{DOMAIN}/spec-langs/{typ}.json'
        if platform.system() == 'Windows':
            fnm = fnm.replace(':', '_')
        store = Store(hass, 1, fnm)
        try:
            cached = await store.async_load() or {}
        except (ValueError, HomeAssistantError):
            await store.async_remove()
            cached = {}
        dat = cached
        ptm = dat.pop('_updated_time', 0)
        now = int(time.time())
        ttl = 60
        if dat.get('data'):
            ttl = 86400 * random.randint(30, 50)
        if dat and now - ptm > ttl:
            dat = {}
        if not dat.get('type'):
            try:
                url = f'/instance/v2/multiLanguage?urn={typ}'
                dat = await MiotSpec.async_download_miot_spec(hass, url, tries=3)
                dat['_updated_time'] = now
                await store.async_save(dat)
            except Exception as exc:
                if cached:
                    dat = cached
                else:
                    dat = {
                        'type': typ or 'unknown',
                        'exception': f'{exc}',
                        '_updated_time': now,
                    }
                    await store.async_save(dat)
                    _LOGGER.warning('Get miot-spec langs for %s failed: %s', typ, exc)
        return dat.get('data') or {}

    @staticmethod
    async def async_download_miot_spec(hass, path, tries=1, timeout=30):
        session = async_get_clientsession(hass)
        hosts = [
            'https://miot-spec.org',
            'https://spec.miot-spec.com',
        ]
        exception = None
        while tries > 0:
            for host in hosts:
                url = f'{host}{path}'
                try:
                    request = await session.get(url=url, timeout=timeout)
                    if request.status == 200:
                        return await request.json() or {}
                    raise UserWarning(f'Got status code {request.status} when trying to request {url}')
                except asyncio.TimeoutError as exc:
                    exception = exc
                    _LOGGER.warning('Timeout when trying to request %s', url)
                except Exception as exc:
                    exception = exc
                    _LOGGER.warning('Got exception %s when trying to request %s', exc, url)
            tries -= 1
            await asyncio.sleep(1)
        if exception:
            raise exception


# https://miot-spec.org/miot-spec-v2/spec/services
class MiotService(MiotSpecInstance):
    def __init__(self, dat: dict, spec: MiotSpec):
        self.spec = spec
        super().__init__(dat)
        self.unique_name = f'{self.name}-{self.iid}'
        self.desc_name = self.format_desc_name(self.description, self.name)
        self.friendly_desc = self.get_translation(self.description or self.name)
        spec.services_count.setdefault(self.name, 0)
        spec.services_count[self.name] += 1
        self.properties = {}
        self.actions = {}
        self.extend_specs(properties=dat.get('properties') or [], actions=dat.get('actions') or [])

    def in_list(self, lst):
        pattern = convert_globs_to_pattern(lst)
        if not pattern:
            return False
        names = [
            self.name,
            self.friendly_desc,
            self.unique_name,
            self.desc_name,
        ]
        for name in names:
            if pattern.match(name):
                return True
        return False

    def extend_specs(self, properties: list, actions: list):
        for p in properties:
            iid = int(p.get('iid') or 0)
            if old := self.properties.get(iid):
                self.spec.services_properties.pop(old.full_name, None)
                p = {**old.raw, **p}
            prop = MiotProperty(p, self)
            if not prop.name:
                continue
            self.properties[prop.iid] = prop
            self.spec.specs[prop.unique_prop] = prop
        for a in actions:
            iid = int(a.get('iid') or 0)
            if old := self.actions.get(iid):
                a = {**old.raw, **a}
            act = MiotAction(a, self)
            if not act.name:
                continue
            self.actions[act.iid] = act
            self.spec.specs[act.unique_prop] = act

    @property
    def name_count(self):
        return self.spec.services_count.get(self.name) or 0

    def mapping(self, excludes=None, includes=None, **kwargs):
        dat = {}
        if not isinstance(excludes, list):
            excludes = []
        if not isinstance(includes, list):
            excludes = []
        for p in self.properties.values():
            if not isinstance(p, MiotProperty):
                continue
            if not p.full_name:
                continue
            if not p.readable:
                if not kwargs.get('unreadable_properties'):
                    continue
                if not p.writeable:
                    continue
            if p.in_list(excludes):
                continue
            if includes and not p.in_list(includes):
                continue
            dat[p.full_name] = {
                'siid': self.iid,
                'piid': p.iid,
            }
        return dat

    def get_properties(self, *args, only_format=None, exclude_format=None, **kwargs):
        excludes = kwargs.get('excludes') or []
        return [
            p
            for p in self.properties.values()
            if not p.in_list(excludes)
               and (not args or p.in_list(args, only_format=only_format, exclude_format=exclude_format))
        ]

    def get_property(self, *args, only_format=None, exclude_format=None):
        for a in args:
            for p in self.properties.values():
                if not p.in_list([a], only_format=only_format, exclude_format=exclude_format):
                    continue
                return p
        return None

    def bool_property(self, *args):
        return self.get_property(*args, only_format='bool')

    def get_property_by_full_name(self, full_name):
        if full_name in self.spec.specs:
            return self.spec.specs[full_name]
        if '.' in full_name:
            srv, prop = f'{full_name}'.split('.', 1)
            srv = self.spec.get_service(srv) if srv else None
            if srv:
                return srv.get_property(prop)
        return self.get_property(full_name)

    def get_actions(self, *args):
        return [
            a
            for a in self.actions.values()
            if a.in_list(args) or not args
        ]

    def get_action(self, *args):
        for a in self.actions.values():
            if a.in_list(args):
                return a
        return None

    def search_action(self, *args, **kwargs):
        for v in self.actions.values():
            dls = [
                v.name,
                v.description,
                self.desc_name,
                self.friendly_desc,
            ]
            for d in dls:
                if d not in args:
                    continue
                return v
        return None

    def unique_prop(self, **kwargs):
        return self.spec.unique_prop(self.iid, **kwargs)

    def generate_entity_id(self, entity, domain=None):
        return self.spec.generate_entity_id(entity, self.desc_name, domain)

    def get_spec_translation(self, piid=None, aiid=None, viid=None):
        return self.spec.get_spec_translation(self.iid, piid=piid, aiid=aiid, viid=viid)

    @property
    def translation_keys(self):
        return ['_globals', self.name]

    @property
    def entity_icon(self):
        icon = None
        name = self.name
        if name in ['washer']:
            icon = 'mdi:washing-machine'
        elif name in ['fish_tank']:
            icon = 'mdi:fishbowl'
        elif name in ['pet_drinking_fountain']:
            icon = 'mdi:fountain'
        return icon


# https://miot-spec.org/miot-spec-v2/spec/properties
class MiotProperty(MiotSpecInstance):
    def __init__(self, dat: dict, service: MiotService):
        self.service = service
        self.siid = service.iid
        super().__init__(dat)
        self.unique_name = f'{service.unique_name}.{self.name}-{self.iid}'
        self.unique_prop = self.service.unique_prop(piid=self.iid)
        self.desc_name = self.format_desc_name(self.description, self.name)
        self.friendly_name = f'{service.name}.{self.name}'
        self.format = dat.get('format') or ''
        self.access = dat.get('access') or []
        self.unit = dat.get('unit') or ''
        self.value_list = dat.get('value-list') or []
        self.value_range = dat.get('value-range') or []
        self.full_name = ''
        if self.name and service.name:
            if self.name == service.name:
                self.full_name = self.name
            else:
                self.full_name = self.friendly_name

            if service.name_count > 1:
                self.full_name = f'{service.unique_name}.{self.name}'
            if self.full_name in service.spec.services_properties:
                self.full_name = f'{service.unique_name}.{self.desc_name}'
            if self.full_name in service.spec.services_properties:
                self.full_name = self.unique_name

            if self.full_name in ['battery.battery_level']:
                self.full_name = self.name
            elif not (self.readable or self.writeable):
                self.full_name = self.name
            elif len(self.full_name) >= 32:
                # miot did length must less than 32
                self.full_name = f'{self.desc_name}-{self.siid}-{self.iid}'
            service.spec.services_properties[self.full_name] = {
                'siid': self.siid,
                'piid': self.iid,
            }
        self.friendly_desc = self.short_desc

    def in_list(self, lst, only_format=None, exclude_format=None):
        value_type = self.format
        if self.value_list:
            value_type = 'list'
        elif self.value_range:
            value_type = 'range'
        if only_format:
            only_format = set(only_format) if isinstance(only_format, Iterable) else {only_format}
            if not (only_format & {value_type, self.format}):
                return False
        if exclude_format:
            exclude_format = set(exclude_format) if isinstance(exclude_format, Iterable) else {exclude_format}
            if exclude_format & {value_type, self.format}:
                return False

        pattern = convert_globs_to_pattern(lst)
        if not pattern:
            return False
        names = [
            self.name,
            self.friendly_name,  # service.prop
            self.full_name,
            self.unique_name,  # service-2.prop-1
            self.unique_prop,  # prop.2.1
            f'{self.service.name}.{self.desc_name}',
            self.desc_name,
        ]
        for name in names:
            if pattern.match(name):
                return True
        return False

    @staticmethod
    def _fallback_english_desc(inst, des):
        if des and RE_CJK.search(des) and inst.name and not RE_CJK.search(inst.name):
            ret = inst.get_translation(inst.name, spec=False)
            return inst.name if RE_CJK.search(ret) else ret
        return des

    @property
    def short_desc(self):
        serv = self.service
        is_en = serv.spec.is_english_locale()
        sde = ''
        if self.name in ['on', 'switch']:
            sde = serv.get_spec_translation() or ''
        pde = self.get_spec_translation() or ''
        if is_en:
            if RE_CJK.search(pde):
                pde = ''
            if RE_CJK.search(sde):
                if pde:
                    sde = serv.get_translation((serv.description or serv.name).strip(), spec=False)
                    sde = self._fallback_english_desc(serv, sde)
                else:
                    sde = ''
        if sde and pde:
            pde = pde.replace(sde, '')
        des = f'{sde} {pde}'.strip()
        if not des:
            sde = (serv.description or serv.name).strip()
            pde = (self.description or self.name).strip()
            if sde == pde:
                des = pde
            else:
                des = f'{sde} {pde}'.strip()
            ret = self.get_translation(des, spec=False)
            if ret != des:
                return ret
            sde = serv.get_translation(sde, spec=False)
            pde = self.get_translation(pde, spec=False)
            if is_en:
                sde = self._fallback_english_desc(serv, sde)
                pde = self._fallback_english_desc(self, pde)
            if sde.lower() != pde.lower():
                return f'{sde} {pde}'.strip()
            des = pde if pde != self.name else sde
        arr = des.split(' ')
        return ' '.join(dict(zip(arr, arr)).keys())

    @property
    def readable(self):
        return 'read' in self.access

    @property
    def writeable(self):
        return 'write' in self.access

    def generate_entity_id(self, entity, domain=None):
        eid = self.service.spec.generate_entity_id(entity, self.desc_name, domain)
        eid = re.sub(r'_(\d(?:_|$))', r'\1', eid)  # issue#153
        return eid

    def get_spec_translation(self, viid=None):
        if viid == None:
            return self.service.get_spec_translation(piid=self.iid)
        idx = 0
        for v in self.value_list:
            if viid == v.get('value'):
                return self.service.get_spec_translation(piid=self.iid, viid=idx)
            idx += 1
        return None

    @property
    def translation_keys(self):
        return [
            '_globals',
            self.service.name,
            self.name,
            f'{self.service.name}.{self.name}',
        ]

    def from_dict(self, dat: dict, default=None):
        return dat.get(self.full_name, default)

    def from_device(self, device, default=None):
        props = getattr(device, 'props', {}) if device else {}
        return self.from_dict(props, default)

    def description_to_dict(self, dat: dict):
        if not self.value_list:
            return None
        val = self.from_dict(dat)
        if val is None:
            return val
        des = self.list_description(val)
        if des:
            dat[f'{self.full_name}_desc'] = des
        return des

    def list_value(self, des):
        if des is not None and self.value_range:
            try:
                if self.range_step() % 1 > 0:
                    val = float(des)
                else:
                    val = int(des)
            except (TypeError, ValueError):
                val = None
            return val
        rls = []
        for v in self.value_list:
            val = v.get('value')
            vde = v.get('description')
            if des is None:
                rls.append(val)
            elif des in [vde, f'{vde}'.lower(), self.get_translation(vde, viid=val)]:
                return val
        return rls if des is None else None

    def list_description(self, val, lower=False):
        rls = []
        for v in self.value_list:
            vid = v.get('value')
            des = str(self.get_translation(v.get('description'), viid=vid))
            if lower:
                des = des.lower()
            if val is None:
                if des == '':
                    des = str(vid)
                rls.append(des)
            elif val == vid:
                return des
        if rls and val is None:
            return rls
        if self.value_range:
            if val is None:
                # range to list
                return self.list_descriptions()
            else:
                return str(val)
        return rls if val is None else None

    def list_descriptions(self, max_length=200, lower=False):
        if self.value_list:
            return self.list_description(None, lower)
        elif self.value_range:
            lst = []
            cur = self.range_min()
            rmx = self.range_max()
            stp = self.range_step()
            cnt = 0
            while cur <= rmx:
                cnt += 1
                if cnt > max_length:
                    lst.append(f'{rmx}')
                    break
                lst.append(f'{cur}')
                cur += stp
            return lst
        return []

    def list_search(self, *args, **kwargs):
        rls = []
        get_first = kwargs.get('get_first')
        for v in self.value_list:
            des = str(v.get('description') or '')
            dls = [
                des,
                des.lower(),
                self.format_name(des),
                self.get_translation(des, viid=v.get('value', -1)),
            ]
            for d in dls:
                if d not in args:
                    continue
                if get_first:
                    return v.get('value')
                rls.append(v.get('value'))
        return rls if not get_first else None

    def list_first(self, *args):
        return self.list_search(*args, get_first=True)

    def range_min(self):
        if self.value_range:
            return self.value_range[0]
        return None

    def range_max(self):
        if len(self.value_range) > 1:
            return self.value_range[1]
        return None

    def range_step(self):
        if len(self.value_range) > 2:
            return self.value_range[2]
        return None

    def range_valid(self, val):
        if not self.value_range:
            return True
        range_min = self.range_min()
        range_max = self.range_max()
        if None in [range_min, range_max]:
            return True
        if val == None:
            return False
        try:
            val = float(val)
        except (TypeError, ValueError):
            return False
        return range_min <= val <= range_max

    @property
    def is_bool(self):
        return self.format == 'bool'

    @property
    def is_integer(self):
        if self.format in [
            'int8', 'int16', 'int32', 'int64',
            'uint8', 'uint16', 'uint32', 'uint64',
        ]:
            return True
        if self.format in ['string']:
            return False
        if self.value_list:
            return True
        return False

    def use_desc(self, domain=None):
        if domain not in ['sensor', 'select']:
            return False
        if self.value_list:
            return True
        return False

    @property
    def unit_of_measurement(self):
        if self.value_list:
            return None
        name = self.name
        unit = self.unit
        aliases = {
            'celsius': UnitOfTemperature.CELSIUS,
            'fahrenheit': UnitOfTemperature.FAHRENHEIT,
            'kelvin': UnitOfTemperature.KELVIN,
            'percentage': PERCENTAGE,
            'lux': LIGHT_LUX,
            'watt': UnitOfPower.WATT,
            'pascal': UnitOfPressure.PA,
            'μg/m3': UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            'mg/m3': UnitOfDensity.MILLIGRAMS_PER_CUBIC_METER,
            'p/m3': 'p/m³',
        }
        names = {
            'current_step_count': 'steps',
            'heart_rate': 'bpm',
            'power_consumption': UnitOfEnergy.WATT_HOUR,
            'electric_current': UnitOfElectricCurrent.AMPERE,
            'voltage': UnitOfElectricPotential.VOLT,
            'pm2_5_density': UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            'tds_in': UnitOfRatio.PARTS_PER_MILLION,
            'tds_out': UnitOfRatio.PARTS_PER_MILLION,
        }
        if unit in aliases:
            unit = aliases[unit]
        elif name in names:
            unit = names[name]
        elif not unit or unit in ['none', 'null']:
            unit = None
        return unit

    @property
    def state_class(self):
        names = {
            'battery_level': SensorStateClass.MEASUREMENT,
            'electric_power': SensorStateClass.MEASUREMENT,
            'electric_current': SensorStateClass.MEASUREMENT,
            'power_consumption': SensorStateClass.TOTAL_INCREASING,
            'temperature': SensorStateClass.MEASUREMENT,
            'relative_humidity': SensorStateClass.MEASUREMENT,
            'humidity': SensorStateClass.MEASUREMENT,
            'co2_density': SensorStateClass.MEASUREMENT,
            'co_density': SensorStateClass.MEASUREMENT,
            'pm2_5_density': SensorStateClass.MEASUREMENT,
            'tvoc_density': SensorStateClass.MEASUREMENT,
            'tds_in': SensorStateClass.MEASUREMENT,
            'tds_out': SensorStateClass.MEASUREMENT,
            'filter_used_flow': SensorStateClass.TOTAL_INCREASING,
        }
        if self.name in names and self.value_range:
            return names[self.name]
        return None

    @property
    def device_class(self):
        ret = None
        name = self.full_name
        props = {
            'charging_state': None,
        }
        if self.value_range:
            props.update({
                'atmospheric_pressure': SensorDeviceClass.PRESSURE,
                'temperature': SensorDeviceClass.TEMPERATURE,
                'relative_humidity': SensorDeviceClass.HUMIDITY,
                'humidity': SensorDeviceClass.HUMIDITY,
                'battery_level': SensorDeviceClass.BATTERY,
                '.battery': SensorDeviceClass.BATTERY,
                'illumination': SensorDeviceClass.ILLUMINANCE,
                'voltage': SensorDeviceClass.VOLTAGE,
                'electric_current': SensorDeviceClass.CURRENT,
                'electric_power': SensorDeviceClass.POWER,
                'co2_density': SensorDeviceClass.CO2,
                'co_density': SensorDeviceClass.CO,
                'co2': SensorDeviceClass.CO2,
                'pm2_5_density': SensorDeviceClass.PM25,
                'pm25': SensorDeviceClass.PM25,
                'pm10': SensorDeviceClass.PM10,
            })
        if self.name in props:
            ret = props[self.name]
        else:
            for k, v in props.items():
                if k not in name:
                    continue
                ret = v
                break
        return ret

    @property
    def entity_icon(self):
        icon = None
        name = self.name
        icons = {
            'co2_density': 'mdi:molecule-co2',
            'current_step_count': 'mdi:walk',
            'drying_level': 'mdi:tumble-dryer',
            'filter_life_level': 'mdi:percent',
            'filter_used_flow': 'mdi:water-percent',
            'filter_used_time': 'mdi:clock',
            'heart_rate': 'mdi:heart-pulse',
            'mode': 'mdi:menu',
            'nozzle_position': 'mdi:spray',
            'on': 'mdi:power',
            'pm2_5_density': 'mdi:air-filter',
            'smoke_concentration': 'mdi:smoking',
            'spin_speed': 'mdi:speedometer',
            'target_temperature': 'mdi:coolant-temperature',
            'target_water_level': 'mdi:water-plus',
            'tds_in': 'mdi:water',
            'tds_out': 'mdi:water-check',
            'washing_strength': 'mdi:waves',
        }
        if name in ['heat_level']:
            icon = 'mdi:radiator'
            if self.service.name in ['seat']:
                icon = 'mdi:car-seat-heater'
        elif name in icons:
            icon = icons[name]
        elif self.service.name in ['oven', 'microwave_oven']:
            icon = 'mdi:microwave'
        elif self.service.name in ['health_pot']:
            return 'mdi:coffee'
        return icon

    @property
    def entity_category(self):
        cate = None
        name = self.name
        names = {
            'battery_level': EntityCategory.DIAGNOSTIC.value,
            'countdown_time': EntityCategory.CONFIG.value,
            'fan_init_power_opt': EntityCategory.CONFIG.value,
            'init_power_opt': EntityCategory.CONFIG.value,
            'off_delay_time': EntityCategory.CONFIG.value,
        }
        if name in names:
            cate = names[name]
        return cate


# https://miot-spec.org/miot-spec-v2/spec/actions
class MiotAction(MiotSpecInstance):
    def __init__(self, dat: dict, service: MiotService):
        self.service = service
        self.siid = service.iid
        super().__init__(dat)
        self.unique_name = f'{service.unique_name}.{self.name}-{self.iid}'
        self.unique_prop = self.service.unique_prop(aiid=self.iid)
        self.full_name = f'{service.name}.{self.name}'
        self.friendly_name = f'{service.name}.{self.name}'
        self.friendly_desc = self.get_translation(self.description or self.name)
        self.ins = dat.get('in') or []
        self.out = dat.get('out') or []

    def in_list(self, lst):
        pattern = convert_globs_to_pattern(lst)
        if not pattern:
            return False
        names = [
            self.name,
            self.friendly_name,
            self.full_name,
            self.unique_name,
            self.unique_prop,
        ]
        for name in names:
            if pattern.match(name):
                return True
        return False

    def in_properties(self):
        properties = []
        for pid in self.ins:
            properties.append(self.service.properties.get(pid))
        return properties

    def in_params_from_attrs(self, dat: dict, with_piid=True):
        pms = []
        for pid in self.ins:
            prop = self.service.properties.get(pid)
            val = dat.get(prop.full_name) if prop else None
            pms.append({
                'piid': pid,
                'value': val,
            } if with_piid else val)
        return pms

    def in_params(self, params: list):
        pms = []
        for pid, val in zip(self.ins, params):
            if not (isinstance(val, dict) and 'piid' in val):
                val = {
                    'piid': pid,
                    'value': val,
                }
            pms.append(val)
        return pms

    def out_results(self, out=None):
        kls = []
        for pid in self.out:
            prop = self.service.properties.get(pid)
            if prop:
                kls.append(prop.full_name)
        if out is None:
            out = []
        if len(kls) == len(out):
            return dict(zip(kls, out))
        return None

    def get_spec_translation(self, viid=None):
        return self.service.get_spec_translation(aiid=self.iid)

    @property
    def translation_keys(self):
        return [
            '_globals',
            self.service.name,
        ]


class MiotResults:
    _results: list = None
    updater: str = None
    updated = None
    errors = None
    has_error = None

    def __init__(self, results=None, mapping=None):
        self.mapping = mapping or {}
        self.results: list[MiotResult] = []
        if results:
            self.set_results(results)

    def set_results(self, results, mapping=None):
        if mapping:
            self.mapping = mapping
        self._results = results
        for v in results or []:
            if not isinstance(v, dict):
                continue
            r = MiotResult(v)
            self.results.append(r)
            if not self.has_error and not r.is_success:
                self.has_error = r
        self.updated = now()

    @property
    def is_empty(self):
        return len(self.results) < 1

    @property
    def is_valid(self):
        return not self.is_empty if self._results else isinstance(self._results, list)

    @property
    def first(self):
        if self.is_empty:
            return None
        return self.results[0]

    def to_attributes(self, attrs=None, mapping=None):
        rmp = {}
        if not mapping:
            mapping = self.mapping
        for k, v in mapping.items():
            u = MiotSpec.unique_prop(v.get('siid'), piid=v.get('piid'))
            rmp[u] = k
        if attrs is None:
            attrs = {}
        for prop in self.results:
            k = rmp.get(prop.unique_prop)
            if k == None:
                continue
            e = prop.code
            ek = f'{k}.error'
            if e == 0:
                attrs[k] = prop.value
                if ek in attrs:
                    attrs.pop(ek, None)
            else:
                attrs[ek] = prop.spec_error
        return attrs

    def to_json(self):
        return [r.to_json() for r in self.results]

    def __str__(self):
        return f'{self._results}'

    def __repr__(self):
        return f'{self._results}'


class MiotResult:
    def __init__(self, result: dict, **kwargs):
        result.update(kwargs)
        self.result = result
        self.code = result.get('code')
        self.value = result.get('value')
        self.did = result.get('did')
        self.siid = result.get('siid')
        self.piid = result.get('piid')
        self.unique_prop = MiotSpec.unique_prop(self.siid, piid=self.piid)
        self.error = result.get('error')

    def get(self, key, default=None):
        return self.result.get(key, default)

    @property
    def is_success(self):
        # 0: successful
        # 1: operation not completed
        return self.code in [0, 1]

    @property
    def spec_error(self):
        return MiotSpec.spec_error(self.code)

    def to_json(self):
        return self.result

    def __str__(self):
        return f'{self.result}'

    def __repr__(self):
        return f'{self.result}'
