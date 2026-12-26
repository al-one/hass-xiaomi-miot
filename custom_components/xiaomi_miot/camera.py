"""Support for Xiaomi cameras."""
import asyncio
import aiohttp
import logging
import json
import time
import locale
import base64
import requests
import re
import collections
from os import urandom
from functools import partial
from urllib.parse import urlencode
from datetime import datetime, timedelta

from homeassistant.const import STATE_IDLE
from homeassistant.core import HomeAssistant
from homeassistant.components.camera import (
    DOMAIN as ENTITY_DOMAIN,
    Camera,
    CameraEntityFeature,  # v2022.5
    CameraState,
)
from homeassistant.components.ffmpeg import async_get_image, DATA_FFMPEG
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from haffmpeg.camera import CameraMjpeg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from . import (
    DOMAIN,
    CONF_MODEL,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    Device,
    HassEntry,
    XEntity,
    MiotEntity,
    MiotToggleEntity,
    BaseSubEntity,
    MiotCloud,
    MiCloudException,
    async_setup_config_entry,
    bind_services_to_entries,
)
from .core.miot_spec import (
    MiotSpec,
    MiotService,
)
from .core.vacuum_map_render import DEFAULT_SCALE, render_map_png

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'
SCAN_INTERVAL = timedelta(seconds=60)

SERVICE_TO_METHOD = {}

# https://github.com/AlexxIT/go2rtc/tree/master/internal/xiaomi
P2P_VENDORS = {1: 'tutk', 3: 'agora', 4: 'cs2', 6: 'mtp'}
P2P_IMAGE_TIMEOUT = 8
# a running xiaomi producer has no url in go2rtc's api and HA then fails every webrtc offer (go2rtc#2619)
P2P_IMAGE_INTERVAL = 60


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
        svs = spec.get_services(ENTITY_DOMAIN, 'camera_control', 'video_doorbell')
        if svs:
            svs = []  # migrate to converter
        elif spec.services:
            srv = None
            if spec.name in ['video_doorbell']:
                # loock.cateye.v02
                srv = spec.get_service('p2p_stream') or spec.first_service()
            elif model in [
                'lumi.lock.bmcn05',
                'lumi.lock.mcn002',
                'lumi.lock.wbmcn1',
                'loock.lock.t1pro',
            ]:
                srv = spec.first_service()
            if isinstance(srv, MiotService):
                svs = [srv]
        for srv in svs:
            entities.append(MiotCameraEntity(hass, config, srv))

        # Vacuum map camera (xiaomi.vacuum.ov42gl and any other model
        # sharing the same shape - same capability-based detection as
        # MiotOv42glVacuumEntity in vacuum.py, not a hardcoded model
        # check). A completely separate, simpler entity (RobotMapCamera
        # below), not MiotCameraEntity/BaseCameraEntity above - those
        # assume ffmpeg streaming/motion events, this is a locally
        # rendered static PNG re-drawn on every request.
        for vsrv in spec.get_services('vacuum'):
            if not (vsrv.get_property('room_information') and vsrv.get_action('start_vacuum_room_sweep')):
                continue
            map_srv = spec.get_service('vacuum_map')
            if map_srv and map_srv.get_property('map_obj_name'):
                entities.append(RobotMapCamera(config, vsrv))
    for entity in entities:
        hass.data[DOMAIN]['entities'][entity.unique_id] = entity
    async_add_entities(entities)
    bind_services_to_entries(hass, SERVICE_TO_METHOD)


class BaseCameraEntity(Camera):
    _state_attrs: dict
    _last_image = None
    _last_url = None
    _url_expiration = 0
    _extra_arguments = None
    device: Device = None

    def __init__(self, hass: HomeAssistant):
        super().__init__()
        self._supported_features = CameraEntityFeature(0)
        self.access_tokens = collections.deque(self.access_tokens, 12 * 2)
        self._manager = hass.data.get(DATA_FFMPEG)
        # http://ffmpeg.org/ffmpeg-all.html
        self._ffmpeg_options = ''
        self._segment_iv_hex = urandom(16).hex()
        self._segment_iv_b64 = base64.b64encode(bytes.fromhex(self._segment_iv_hex)).decode()
        if not hasattr(self, '_attr_extra_state_attributes'):
            self._attr_extra_state_attributes = {}

    @property
    def brand(self):
        return self.device_info.get('manufacturer')

    @property
    def is_doorbell(self):
        if '.lock.' in self.model:
            return True
        service = getattr(self, '_miot_service', None)
        if service and service.name in ['video_doorbell']:
            return True
        return False

    async def image_source(self, **kwargs):
        raise NotImplementedError()

    async def async_camera_image(self, width=None, height=None):
        url = await self.image_source()
        if url:
            if '-i ' not in str(url):
                url = f'-i "{url}"'
            self._last_image = await async_get_image(
                self.hass,
                f'{self._ffmpeg_options or ""} {url}'.strip(),
                extra_cmd=self._extra_arguments,
                width=width,
                height=height,
            )
        return self._last_image

    async def handle_async_mjpeg_stream(self, request):
        if not self.is_on:
            _LOGGER.debug('%s: camera is off. %s', self.name, self._state_attrs)
            return
        url = await self.stream_source()
        if not url:
            _LOGGER.debug('%s: stream source is empty. %s', self.name, self._state_attrs)
            return
        if '-i ' not in str(url):
            url = f'-i "{url}"'
        stream = CameraMjpeg(self._manager.binary)
        await stream.open_camera(
            f'{self._ffmpeg_options or ""} {url}'.strip(),
            extra_cmd=self._extra_arguments,
        )
        try:
            stream_reader = await stream.get_reader()
            return await async_aiohttp_proxy_stream(
                self.hass,
                request,
                stream_reader,
                self._manager.ffmpeg_stream_content_type,
                timeout=60,
            )
        finally:
            try:
                await stream.close()
            except BrokenPipeError:
                _LOGGER.error('%s: Got BrokenPipeError when close stream: %s', self.name, url)

    async def _async_log_stderr_stream(self, stderr_reader):
        """Log output from ffmpeg."""
        while True:
            line = await stderr_reader.readline()
            if line == b'':
                return
            _LOGGER.info('%s: ffmpeg stderr: %s', self.name, line.rstrip())

    async def get_alarm_playlist(self, begin, ended=None, limit=2):
        cloud = self.device.cloud
        if not cloud:
            return None
        api = cloud.get_api_by_host('business.smartcamera.api.io.mi.com', 'miot/camera/app/v1/alarm/playlist/limit')
        rqd = {
            'did': self.device.did,
            'region': str(cloud.default_server).upper(),
            'language': locale.getlocale()[0],
            'beginTime': begin,
            'endTime': ended or int(time.time() * 1000 + 999),
            'limit': limit,
        }
        rdt = await cloud.async_request_api(api, rqd, method='GET', crypt=True) or {}
        rls = rdt.get('data', {}).get('playUnits') or []
        adt = {}
        if rls:
            fst = rls[0] or {}
            tim = fst.pop('createTime', 0) / 1000
            adt = {
                'motion_video_time': f'{datetime.fromtimestamp(tim)}',
                'motion_video_type': ','.join(fst.get('tags') or []),
                'motion_video_latest': fst,
            }
        else:
            self.log.warning('Camera alarm playlist is empty. %s', rdt)
        return adt

    async def get_alarm_eventlist(self, begin, ended=None, doorbell=False, limit=2):
        cloud = self.device.cloud
        if not cloud:
            return None
        api = cloud.get_api_by_host('business.smartcamera.api.io.mi.com', 'common/app/get/eventlist')
        rqd = {
            'did': self.device.did,
            'model': self.model,
            'doorBell': doorbell,
            'eventType': 'Default',
            'needMerge': True,
            'sortType': 'DESC',
            'region': str(cloud.default_server).upper(),
            'language': locale.getlocale()[0],
            'beginTime': begin,
            'endTime': ended or int(time.time() * 1000 + 999),
            'limit': limit,
        }
        rdt = await cloud.async_request_api(api, rqd, method='GET', crypt=True) or {}
        rls = rdt.get('data', {}).get('thirdPartPlayUnits') or []
        adt = {}
        if rls:
            fst = rls[0] or {}
            tim = fst.pop('createTime', 0) / 1000
            adt = {
                'motion_video_time': f'{datetime.fromtimestamp(tim)}',
                'motion_video_type': fst.get('eventType'),
                'motion_video_latest': fst,
            }
        else:
            self.log.info('Camera events is empty. %s', rdt)
        return adt

    def get_alarm_m3u8_url(self, fileId, isAlarm=False, videoCodec='H265'):
        cloud = self.device.cloud
        if not cloud or not fileId:
            return None
        pms = {
            'did': str(self.device.did),
            'model': self.device_info.get('model'),
            'fileId': fileId,
            'isAlarm': not not isAlarm,
            'videoCodec': videoCodec,
        }
        api = cloud.get_api_by_host('business.smartcamera.api.io.mi.com', 'common/app/m3u8')
        pms = cloud.rc4_params('GET', api, {'data': cloud.json_encode(pms)})
        pms['yetAnotherServiceToken'] = cloud.service_token
        return f'{api}?{urlencode(pms)}'

    def get_alarm_image_address(self, fileId, storeId, crypto=False):
        cloud = self.device.cloud
        if not (cloud and fileId and storeId):
            return None
        dat = {
            'did': str(self.device.did),
            'fileId': fileId,
            'stoId': storeId,
            'segmentIv': self._segment_iv_b64,
        }
        api = cloud.get_api_by_host('processor.smartcamera.api.io.mi.com', 'miot/camera/app/v1/img')
        pms = cloud.rc4_params('GET', api, {'data': cloud.json_encode(dat)})
        pms['yetAnotherServiceToken'] = cloud.service_token
        url = f'{api}?{urlencode(pms)}'
        if crypto:
            key = base64.b64decode(cloud.ssecurity).hex()
            url = f'-decryption_key {key} -decryption_iv {self._segment_iv_hex} -i "crypto+{url}"'
        return url


class CameraEntity(XEntity, BaseCameraEntity):
    _attr_should_poll = True
    _attr_camera_image = None
    _attr_stream_source = None
    _last_motion_time = None
    _use_p2p_stream = False
    _p2p_stream_url = None
    _p2p_stream_expires = 0
    _p2p_image_task = None
    _p2p_image_size = None
    _p2p_image_time = 0

    def on_init(self):
        BaseCameraEntity.__init__(self, self.hass)
        self._attr_brand = self.device_info.get('manufacturer')
        self._attr_model = self.device_info.get('model')
        # live view via go2rtc's xiaomi source (bundled with HA since go2rtc 1.9.13)
        if self._miot_service and self._miot_service.spec.get_service('p2p_stream'):
            self._use_p2p_stream = self.custom_config_bool('use_p2p_stream', True)
        if self._use_p2p_stream:
            self._attr_supported_features = CameraEntityFeature.STREAM
            self._p2p_stream_lock = asyncio.Lock()

    @property
    def available(self):
        if self._use_p2p_stream:
            return self.device.available
        return self._attr_available

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self._attr_should_poll:
            await self.async_update_ha_state(True)

    def get_state(self) -> dict:
        return {}

    def set_state(self, data: dict):
        if 'motion_video_latest' in self.device.props:
            self._attr_available = True
            self._attr_should_poll = False
            self.update_motion_video(self.device.props)

    async def image_source(self):
        return self._attr_camera_image

    async def stream_source(self):
        if self._use_p2p_stream:
            url = await self.async_get_p2p_stream_url()
            if url and self.is_supported_by_webrtc_provider(url):
                return url
        return self._attr_stream_source

    def is_supported_by_webrtc_provider(self, url):
        # the go2rtc bundled with HA does not load the xiaomi module,
        # an external go2rtc (`go2rtc: url:` in configuration.yaml) is required
        try:
            from homeassistant.components.camera.webrtc import DATA_WEBRTC_PROVIDERS
        except ImportError:
            return False
        providers = self.hass.data.get(DATA_WEBRTC_PROVIDERS) or []
        if any(p.async_is_supported(url) for p in providers):
            return True
        self.log.info('Camera p2p stream is not supported by any webrtc provider, requires go2rtc with xiaomi module')
        return False

    async def async_camera_image(self, width=None, height=None):
        provider = getattr(self, '_webrtc_provider', None)
        if self._use_p2p_stream and provider:
            if self._last_image and time.time() - self._p2p_image_time < P2P_IMAGE_INTERVAL:
                return self._last_image
            # go2rtc decodes HEVC for each snapshot (5-7s, more on a cold P2P connect) and HA cancels at 10s,
            # so the request is shared by concurrent callers and keeps running to refresh the image for the next one
            task = self._p2p_image_task
            if not task or task.done() or self._p2p_image_size != (width, height):
                task = self.hass.async_create_background_task(
                    self.async_get_provider_image(provider, width, height),
                    f'{self.entity_id} p2p image',
                )
                self._p2p_image_task = task
                self._p2p_image_size = (width, height)
            try:
                async with asyncio.timeout(P2P_IMAGE_TIMEOUT):
                    if image := await asyncio.shield(task):
                        return image
            except TimeoutError:
                self.log.info('Get camera image from %s timed out', type(provider).__name__)
            if self._last_image:
                return self._last_image
        return await super().async_camera_image(width, height)

    async def async_get_provider_image(self, provider, width=None, height=None):
        try:
            image = await provider.async_get_image(self, width=width, height=height)
        except Exception as exc:
            self.log.info('Get camera image from %s failed: %s', type(provider).__name__, exc)
            return None
        if image:
            self._last_image = image
            self._p2p_image_time = time.time()
        return image

    async def async_get_p2p_stream_url(self):
        if self._p2p_stream_url and time.time() < self._p2p_stream_expires:
            return self._p2p_stream_url
        # concurrent offers must share one key pair, each new url makes go2rtc open another producer
        async with self._p2p_stream_lock:
            if self._p2p_stream_url and time.time() < self._p2p_stream_expires:
                return self._p2p_stream_url
            try:
                return await self.async_request_p2p_stream_url()
            except (MiCloudException, requests.exceptions.RequestException, aiohttp.ClientError, OSError) as exc:
                self.log.info('Get camera p2p stream failed: %s', exc)
                return None

    async def async_request_p2p_stream_url(self):
        cloud = self.device.cloud
        host = self.device.info.host
        if not cloud or not host:
            return None
        did = str(self.device.did)
        if '.cateye.' in self.model:
            # battery doorbells are sleeping and must be woken up before streaming,
            # `wakeup` times out on some models (madv/midr) while `wakeup_host` works
            for method, params in [('wakeup_host', {}), ('wakeup', {'video': '1'})]:
                rdt = await cloud.async_request_api(f'home/rpc/{did}', {
                    'id': 1,
                    'method': method,
                    'params': params,
                }) or {}
                if rdt.get('code') == 0:
                    break

        key = X25519PrivateKey.generate()
        client_private = key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        ).hex()
        client_public = key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        ).hex()
        query = {
            'did': did,
            'model': self.model,
        }
        expires = None
        # debug=False keeps the key material of the responses out of the log
        rdt = await cloud.async_request_api('v2/device/miss_get_vendor', {
            'app_pubkey': client_public,
            'did': did,
            'support_vendors': 'TUTK_CS2_MTP',
        }, debug=False) or {}
        res = rdt.get('result') or {}
        if vendor := res.get('vendor'):
            vid = vendor.get('vendor')
            params = vendor.get('vendor_params') or {}
            query.update({
                'client_public': client_public,
                'client_private': client_private,
                'device_public': res.get('public_key'),
                'sign': res.get('sign'),
                'vendor': P2P_VENDORS.get(vid, vid),
            })
            if vid == 1:
                query['uid'] = params.get('p2p_id')
            expires = params.get('expires')
        else:
            # legacy cameras without miss support
            rdt = await cloud.async_request_api('device/devicepass', {
                'did': did,
                'toSignAppData': client_public,
            }, debug=False) or {}
            res = rdt.get('result') or {}
            query['uid'] = res.get('p2p_id')
            if res.get('signForAppData'):
                query.update({
                    'client_public': client_public,
                    'client_private': client_private,
                    'device_public': res.get('p2p_dev_public_key'),
                    'sign': res['signForAppData'],
                })
            else:
                query['password'] = res.get('password')
        if missing := [k for k, v in query.items() if not v]:
            self.log.info(
                'Get camera p2p stream failed (offline or unsupported), missing %s, code: %s, message: %s',
                missing, rdt.get('code'), rdt.get('message'),
            )
            return None

        # keep the url until the keys expire, go2rtc reuses the producer of an unchanged url
        now = time.time()
        try:
            expires = int(expires) - 600 if expires else now + 3600
        except (TypeError, ValueError):
            expires = now + 3600
        self._p2p_stream_expires = min(expires, now + 86400)
        self._p2p_stream_url = f'xiaomi://{host}?{urlencode(query)}'
        self.log.debug('Camera p2p stream: xiaomi://%s did=%s vendor=%s', host, did, query.get('vendor', 'legacy'))
        return self._p2p_stream_url

    def update_motion_video(self, data: dict):
        tim = data.get('motion_video_time')
        if self._last_motion_time == tim:
            return
        self._last_motion_time = tim
        self._attr_extra_state_attributes.update({
            'motion_video_time': tim,
            'motion_video_type': data.get('motion_video_type'),
        })
        if adt := data.get('motion_video_latest'):
            if fid := adt.get('fileId'):
                self._attr_camera_image = self.get_alarm_image_address(fid, adt.get('imgStoreId'), True)
                self._attr_stream_source = self.get_alarm_m3u8_url(fid, adt.get('isAlarm'))
                self._attr_extra_state_attributes.update({
                    'stream_address': self._attr_stream_source,
                })

    async def async_update(self):
        adt = None
        stm = int(time.time() - 86400 * 7) * 1000
        if not self.device.cloud:
            pass
        elif self.custom_config_bool('miio_event_human_visit_details_template'):
            await self.device.update_miio_cloud_records()
        elif self.custom_config_bool('use_alarm_playlist'):
            adt = await self.get_alarm_playlist(stm)
        else:
            adt = await self.get_alarm_eventlist(stm, None, self.is_doorbell)
        if adt:
            self.log.debug('Camera alarm data: %s', adt)
            self._attr_available = True
            self.update_motion_video(adt)


XEntity.CLS[ENTITY_DOMAIN] = CameraEntity


class MiotCameraEntity(MiotToggleEntity, BaseCameraEntity):
    _entity_domain = ENTITY_DOMAIN
    _srv_stream = None
    _act_start_stream = None
    _act_stop_stream = None
    _prop_stream_address = None
    _prop_expiration_time = None
    _prop_motion_tracking = None
    _stream_refresh_unsub = None
    _motion_entity = None
    _motion_enable = None
    _use_motion_stream = False
    _sub_motion_stream = False

    def __init__(self, hass: HomeAssistant, config: dict, miot_service: MiotService):
        super().__init__(miot_service, config=config, logger=_LOGGER)
        BaseCameraEntity.__init__(self, hass)
        if self._prop_power:
            self._supported_features |= CameraEntityFeature.ON_OFF
        if miot_service:
            self._prop_motion_tracking = miot_service.bool_property('motion_detection', 'motion_tracking')

    async def async_added_to_hass(self):
        await super().async_added_to_hass()

        sls = ['camera_stream_for_google_home', 'camera_stream_for_amazon_alexa']
        if self.custom_config_bool('use_rtsp_stream'):
            sls.reverse()
        for s in sls:
            if not self._miot_service:
                break
            srv = self._miot_service.spec.get_service(s)
            if not srv:
                continue
            act = srv.get_action('start_hls_stream', 'start_rtsp_stream')
            if act:
                self._srv_stream = srv
                self._act_start_stream = act
                self._act_stop_stream = srv.get_action('stop_stream')
                self._prop_stream_address = srv.get_property('stream_address')
                self._prop_expiration_time = srv.get_property('expiration_time')
                break
        if self._prop_stream_address:
            self._supported_features |= CameraEntityFeature.STREAM
            self._sub_motion_stream = True
        elif self._miot_service.name in ['camera_control'] or self.is_doorbell:
            if self.custom_config_bool('use_motion_stream'):
                pass
            elif self.custom_config_bool('sub_motion_stream'):
                pass
            else:
                self._use_motion_stream = True

    @property
    def should_poll(self):
        return True

    @property
    def state(self):  # noqa
        if self.is_recording:
            return CameraState.RECORDING
        if self.is_streaming:
            return CameraState.STREAMING
        return STATE_IDLE

    async def async_update(self):
        self._state_attrs.pop('motion_video_latest', None)  # remove
        await super().async_update()
        if not self._available:
            return

        self._motion_enable = self.custom_config_bool('use_motion_stream', self._use_motion_stream)
        add_cameras = self._add_entities.get(ENTITY_DOMAIN)
        if not self._motion_entity \
                and add_cameras \
                and self.custom_config_bool('sub_motion_stream', self._sub_motion_stream):
            self._motion_entity = MotionCameraEntity(self, self.hass)
            self._subs['motion_event'] = self._motion_entity
            add_cameras([self._motion_entity], update_before_add=True)

        adt = None
        stm = int(time.time() - 86400 * 7) * 1000
        if not self._motion_enable and not self._motion_entity:
            pass
        elif 'motion_video_latest' in self._state_attrs:
            adt = {
                'motion_video_updated': 1,
            }
        elif not self.xiaomi_cloud:
            pass
        elif self.custom_config_bool('use_alarm_playlist'):
            adt = await self.get_alarm_playlist(stm)
        else:
            adt = await self.get_alarm_eventlist(stm, None, self.is_doorbell)
        if adt:
            self._supported_features |= CameraEntityFeature.STREAM
            await self.async_update_attrs(adt)
            if self._motion_enable:
                await self.async_update_attrs(self.motion_event_attributes)
            if self._motion_entity:
                await self.hass.async_add_executor_job(self._motion_entity.update)

    @property
    def is_on(self):
        if self._prop_power:
            return self._prop_power.from_device(self.device) and True
        return True

    async def stream_source(self, **kwargs):
        fun = self.async_get_stream_address()
        if self._motion_enable:
            kwargs['crypto'] = True
            fun = self.hass.async_add_executor_job(partial(self.get_motion_stream_address, **kwargs))
            idx = self.custom_config_integer('motion_stream_slice')
            if idx is not None:
                kwargs['index'] = idx
                fun = self.hass.async_add_executor_job(partial(self.get_motion_stream_slice_video), **kwargs)
        return await fun

    async def image_source(self, **kwargs):
        if self._motion_enable:
            kwargs['crypto'] = True
            return self.get_motion_image_address(**kwargs)
        return await self.stream_source()

    async def async_get_stream_address(self, **kwargs):
        now = time.time()
        if now >= self._url_expiration:
            self._last_url = None
            _LOGGER.debug('%s: camera stream: %s expired: %s', self.name_model, self._last_url, self._url_expiration)
        result = {}
        if not self._act_start_stream:
            self.update_attrs({
                'miot_error': 'Nonsupport start hls/rstp stream via miot-spec',
            })
        elif not self._last_url:
            updater = 'lan'
            try:
                vav = self.custom_config_integer('video_attribute')
                vap = self._srv_stream.get_property('video_attribute')
                if vav is None and vap and vap.value_list:
                    vav = (vap.value_list.pop(0) or {}).get('value')
                if self.xiaomi_cloud:
                    if self._act_stop_stream:
                        await self.async_call_action(self._act_stop_stream)
                    result = await self.async_call_action(self._act_start_stream, [] if vav is None else [vav]) or {}
                    updater = 'cloud'
                if isinstance(result, dict):
                    _LOGGER.debug('%s: Get miot camera stream from %s: %s', self.name_model, updater, result)
                else:
                    _LOGGER.warning('%s: Get miot camera stream error from %s: %s', self.name_model, updater, result)
                    result = {}
            except MiCloudException as exc:
                _LOGGER.error('%s: Get miot camera stream from %s failed: %s', self.name_model, updater, exc)
            odt = self._act_start_stream.out_results(result.get('out')) or {
                'stream_address': '',
            }
            self._url_expiration = 0
            if self._prop_expiration_time:
                self._url_expiration = int(self._prop_expiration_time.from_dict(odt) or 0) / 1000
            if self._url_expiration:
                self._url_expiration -= 10
            else:
                self._url_expiration = now + 60 * 4.5
            if self._prop_stream_address:
                self._last_url = self._prop_stream_address.from_dict(odt)
                self.schedule_update_ha_state()
                self.async_check_stream_address(self._last_url)
                if not kwargs.get('scheduled') or self.custom_config('keep_streaming'):
                    self._schedule_stream_refresh()
            odt['expire_at'] = f'{datetime.fromtimestamp(self._url_expiration)}'
            self.update_attrs(odt)
        self._attr_is_streaming = self._last_url and True
        if self._attr_is_streaming:
            self.update_attrs({
                'miot_error': None,
            })
        return self._last_url

    def async_check_stream_address(self, url):
        if not url or self.custom_config_bool('disable_check_stream'):
            return False
        res = requests.head(url)
        if res.status_code > 200:
            self.update_attrs({
                'stream_http_status':  res.status_code,
                'stream_http_reason':  res.reason,
            })
            _LOGGER.warning(
                '%s: stream address status invalid: %s (%s)',
                self.name,
                res.status_code,
                res.reason,
            )
            return False
        return True

    async def _handle_stream_refresh(self, now, *_):
        self._stream_refresh_unsub = None
        await self.stream_source(scheduled=True)

    def _schedule_stream_refresh(self):
        if self._stream_refresh_unsub is not None:
            self._stream_refresh_unsub()
        self._stream_refresh_unsub = async_track_point_in_utc_time(
            self.hass,
            self._handle_stream_refresh,  # noqa
            datetime.fromtimestamp(self._url_expiration),
        )

    @property
    def motion_event_attributes(self):
        return {
            'motion_video_time': self._state_attrs.get('motion_video_time'),
            'motion_video_type': self._state_attrs.get('motion_video_type'),
            'stream_address': self.get_motion_stream_address(),
            'image_address': self.get_motion_image_address(),
        }

    def get_motion_stream_address(self, **kwargs):
        mic = self.xiaomi_cloud
        if not mic:
            _LOGGER.info('%s: camera does not have cloud.', self.name)
            return None
        mvd = self._state_attrs.get('motion_video_latest') or {}
        fid = mvd.get('fileId')
        if not fid:
            _LOGGER.info('%s: camera does not have motion file in cloud.', self.name)
            return None
        url = self.get_alarm_m3u8_url(fid, mvd.get('isAlarm'))
        _LOGGER.debug('%s: Got stream url: %s', self.name_model, url)
        return url

    def get_motion_video_address(self, **kwargs):
        mic = self.xiaomi_cloud
        if not mic:
            _LOGGER.info('%s: camera does not have cloud.', self.name)
            return None
        mvd = self._state_attrs.get('motion_video_latest') or {}
        fid = mvd.get('fileId')
        vid = mvd.get('videoStoreId')
        if not fid or not vid:
            _LOGGER.info('%s: camera does not have motion video in cloud.', self.name)
            return None
        dat = {
            'did': str(self.miot_did),
            'fileId': fid,
            'stoId': vid,
            'segmentIv': self._segment_iv_b64,
        }
        api = mic.get_api_by_host('processor.smartcamera.api.io.mi.com', 'miot/camera/app/v1/mp4')
        pms = mic.rc4_params('GET', api, {'data': mic.json_encode(dat)})
        pms['yetAnotherServiceToken'] = mic.service_token
        url = f'{api}?{urlencode(pms)}'
        _LOGGER.debug('%s: Got video url: %s', self.name_model, url)

        if kwargs.get('debug'):
            req = requests.get(url)
            if float(req.headers.get('x-xiaomi-status-code', 200)) >= 400:
                try:
                    signed_nonce = mic.signed_nonce(pms['_nonce'])
                    rdt = json.loads(MiotCloud.decrypt_data(signed_nonce, req.text).decode())
                    _LOGGER.info('%s: video stream content: %s', self.name_model, rdt)
                except (TypeError, ValueError):
                    pass
        if kwargs.get('crypto'):
            key = base64.b64decode(mic.ssecurity).hex()
            url = f'-decryption_key {key} -decryption_iv {self._segment_iv_hex} -i "crypto+{url}"'
        return url

    def get_motion_stream_slice_video(self, **kwargs):
        url = self.get_motion_stream_address()
        if not url:
            _LOGGER.info('%s: camera does not have motion stream in cloud.', self.name)
            return None
        req = requests.get(url)
        if float(req.headers.get('x-xiaomi-status-code', 200)) >= 400:
            _LOGGER.warning('%s: camera motion stream with a failed http code: %s', self.name_model, req)
            return url
        aes_key = None
        aes__iv = None
        mat = re.search(r'AES-128,\s*URI="?(https?://[^",]+)"?,\s*IV=(?:0x)?(\w+)', req.text)
        if mat:
            aes_key, aes__iv = mat.groups()
        mat = re.findall(r'[\r\n](https?://[^\r\n]+)', req.text)
        idx = kwargs.get('index', -1)
        mp4 = mat.pop(idx) if mat else None
        if mp4 and aes_key:
            req = requests.get(aes_key)
            key = req.content.hex()
            mp4 = f'-decryption_key {key} -decryption_iv {aes__iv} -i "crypto+{mp4}"'
            _LOGGER.debug('%s: Got video url: %s', self.name_model, mp4)
        return mp4

    def get_motion_image_address(self, **kwargs):
        mic = self.xiaomi_cloud
        if not mic:
            _LOGGER.info('%s: camera does not have cloud.', self.name)
            return None
        mvd = self._state_attrs.get('motion_video_latest') or {}
        fid = mvd.get('fileId')
        iid = mvd.get('imgStoreId')
        if not fid or not iid:
            _LOGGER.info('%s: camera does not have motion image in cloud.', self.name)
            return None
        dat = {
            'did': str(self.miot_did),
            'fileId': fid,
            'stoId': iid,
            'segmentIv': self._segment_iv_b64,
        }
        api = mic.get_api_by_host('processor.smartcamera.api.io.mi.com', 'miot/camera/app/v1/img')
        pms = mic.rc4_params('GET', api, {'data': mic.json_encode(dat)})
        pms['yetAnotherServiceToken'] = mic.service_token
        url = f'{api}?{urlencode(pms)}'
        _LOGGER.debug('%s: Got image url: %s', self.name_model, url)

        if kwargs.get('crypto'):
            key = base64.b64decode(mic.ssecurity).hex()
            url = f'-decryption_key {key} -decryption_iv {self._segment_iv_hex} -i "crypto+{url}"'
        return url

    @property
    def motion_detection_enabled(self):
        if self._prop_motion_tracking:
            return self._prop_motion_tracking.from_device(self.device)
        return None

    async def async_enable_motion_detection(self):
        if self._prop_motion_tracking:
            return await self.async_set_property(self._prop_motion_tracking, True)
        return False

    async def async_disable_motion_detection(self):
        if self._prop_motion_tracking:
            return await self.async_set_property(self._prop_motion_tracking, False)
        return False


class MotionCameraEntity(BaseSubEntity, BaseCameraEntity):
    def __init__(self, parent, hass: HomeAssistant, option=None):
        super().__init__(parent, 'motion_event', option, domain=ENTITY_DOMAIN)
        BaseCameraEntity.__init__(self, hass)
        self._available = True
        self._supported_features |= CameraEntityFeature.STREAM

    def update(self, data=None):
        super().update(data)
        self._available = not not self.parent_attributes.get('motion_video_latest')
        if not self._available:
            return
        self.update_attrs(self._parent.motion_event_attributes, update_parent=False)

    async def stream_source(self, **kwargs):
        kwargs['crypto'] = True
        return await self.hass.async_add_executor_job(
            partial(self._parent.get_motion_stream_address, **kwargs)
        )

    async def image_source(self, **kwargs):
        kwargs['crypto'] = True
        return self._parent.get_motion_image_address(**kwargs)


class RobotMapCamera(MiotEntity, Camera):
    """Renders the vacuum's own map (map_obj_name, SIID10 PIID1, on the
    'vacuum_map' service) as a static PNG. Unlike the rest of this model's
    map handling (listing/switching/renaming saved maps, zones, rooms -
    see vacuum.py), the actual rendered image is cloud-only: the
    manufacturer's map file is a blob on Xiaomi's cloud storage, readable
    only via a signed download URL + a decrypt algorithm with no local
    equivalent (see core/vacuum_map_codec.py's own docstring). The download+decrypt
    itself is owned by Device.update_vacuum_map's own coordinator
    (self.device.vacuum_map_coordinator) - this entity only subscribes to it
    and reads the already-decoded `self.device.data['vacuum_map']`, rather
    than polling the cloud a second time on its own.

    Redraws the PNG on every request (not just on the 30s poll) so the
    three vacuum.py-owned layer toggles (switch.{prefix}_map_show_base/
    robot/zones) apply instantly - only the underlying map JSON is
    cached/polled.
    """

    _attr_should_poll = False

    def __init__(self, config: dict, miot_service: MiotService):
        MiotEntity.__init__(self, miot_service, config=config, logger=_LOGGER)
        Camera.__init__(self)
        # Camera.supported_features requires a CameraEntityFeature flag
        # instance, not a plain int - BaseCameraEntity above sets this the
        # same way for the same reason.
        self._supported_features = CameraEntityFeature(0)
        self._name = f'{self.device_name} Map'
        self._unique_id = f'{self._unique_id}-map'
        # Device-scoped (not just `camera.map`) so a second vacuum of the
        # same model doesn't collide with this one - same mechanism every
        # other entity in this integration uses (__init__.py's
        # entity_id_prefix / MiotEntity's own generate_entity_id).
        self.entity_id = self._miot_service.spec.generate_entity_id(self, 'map', ENTITY_DOMAIN)
        # MiotEntity.__init__ defaults this to False, only ever flipped to
        # True by the standard polling cycle (async_update_from_device) -
        # which this entity deliberately skips (_attr_should_poll = False,
        # the map coordinator listener drives refreshes instead), so it
        # would otherwise stay unavailable forever and the frontend would
        # never even try to fetch an image. Availability here is tracked by
        # whether a map has been successfully downloaded at least once
        # (self._map_data), not generic device polling.
        self._available = True
        self._map_data = None
        self._render_cache_key = None
        self._render_cache_png = None

    @property
    def is_on(self):
        # HA's own CameraImageView rejects the image request with a plain
        # 503 (before ever calling async_camera_image) whenever is_on is
        # falsy. MiotEntity comes first in this class's MRO and defines
        # its own `is_on` (reads self._state, a toggle-entity concept),
        # which otherwise wins over Camera.is_on (self._attr_is_on) -
        # setting the attribute alone silently did nothing. Overriding
        # the property directly here is the only way to guarantee
        # Camera's semantics apply. This map camera has no on/off concept
        # of its own (same reasoning MiotCameraEntity.is_on below uses
        # for a camera with no power property) - but it does have a "no
        # map fetched yet" state (right after startup, or while the cloud
        # account is unauthenticated - see _async_refresh_map), and without
        # this check that state hit async_camera_image, returned None, and
        # surfaced to the frontend as a raw 500 (_async_get_image raises
        # HomeAssistantError on a None image, which CameraImageView turns
        # into HTTPInternalServerError) instead of a clean "unavailable".
        return isinstance(self._map_data, dict)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # Opt-out for anyone who doesn't want the cloud-dependent visual
        # map: a dedicated custom_config flag, NOT `exclude_miot_services:
        # vacuum_map` - that key is already set for this model in the
        # built-in device_customizes.py (to keep the vacuum_map service's
        # raw properties out of the generic pipeline), which would make
        # this entity self-disable for every user of this model the
        # instant it shipped, not just those who actually opted out - a
        # regression discovered and fixed 2026-08-16 the same day this
        # feature was added, before any release. `Device.init_coordinators`
        # checks the same flag before even creating
        # `self.device.vacuum_map_coordinator`, so when it's set there's no
        # coordinator to subscribe to below - the entity stays registered
        # (so re-enabling later needs no restart) but never fetches
        # anything. Map *listing* (vacuum.py: save/switch/rename saved
        # maps) is local-only and deliberately unaffected by this flag.
        coordinator = self.device.vacuum_map_coordinator
        if not coordinator:
            self.logger.info('%s: no vacuum map coordinator (disable_map_camera set?), map camera disabled', self.name_model)
            return
        self._map_data = self.device.data.get('vacuum_map')
        self.async_on_remove(coordinator.async_add_listener(self._handle_map_coordinator_update))

    def _handle_map_coordinator_update(self):
        self._map_data = self.device.data.get('vacuum_map')
        self.async_write_ha_state()

    def _toggle(self, entity_id):
        """Fail-open (missing/unavailable helper == show the layer) - same
        default the input_boolean-based version this replaces used."""
        state = self.hass.states.get(entity_id)
        return True if state is None else state.state == 'on'

    @property
    def extra_state_attributes(self):
        if not isinstance(self._map_data, dict):
            return {}
        return {
            'origin_x': self._map_data.get('origin_x'),
            'origin_y': self._map_data.get('origin_y'),
            'resolution': self._map_data.get('resolution'),
            'width': self._map_data.get('width'),
            'height': self._map_data.get('height'),
            'scale': DEFAULT_SCALE,
        }

    async def async_camera_image(self, width=None, height=None):
        if not isinstance(self._map_data, dict):
            return None
        # Device-scoped (see __init__) - vacuum.py's MAP_DISPLAY_TOGGLES
        # switches are created with the same prefix, so this always finds
        # this camera's own vacuum's toggles, not another H50 Pro's.
        # entity_id_prefix is itself a full "xiaomi_miot.<prefix>" entity_id
        # (see __init__.py's BaseEntity.entity_id_prefix) - split off that
        # leading domain, same as BaseSubEntity.generate_entity_id does for
        # every other consumer of this property, so the object_id half
        # doesn't end up with a stray "xiaomi_miot." baked into it.
        prefix = self.entity_id_prefix.split('.', 1)[-1]
        show_base = self._toggle(f'switch.{prefix}_map_show_base')
        show_robot = self._toggle(f'switch.{prefix}_map_show_robot')
        show_zones = self._toggle(f'switch.{prefix}_map_show_zones')
        # _map_data is only ever replaced wholesale with a new dict when its
        # content actually changed (never mutated in place - see
        # Device.update_vacuum_map), so its id() is a cheap, reliable "has
        # anything actually changed" check. Without this, every dashboard
        # viewer/reload/poll re-runs the full Pillow render (drawing
        # paths/zones/icons) even when the map and toggles are identical to
        # the last request - wasted CPU on every request, not just when
        # something new is available.
        cache_key = (id(self._map_data), show_base, show_robot, show_zones)
        if cache_key == self._render_cache_key and self._render_cache_png is not None:
            return self._render_cache_png
        png = await self.hass.async_add_executor_job(
            lambda: render_map_png(
                self._map_data,
                show_charge_station=show_base,
                show_robot_position=show_robot,
                show_forbidden_zones=show_zones,
            )
        )
        self._render_cache_key = cache_key
        self._render_cache_png = png
        return png
