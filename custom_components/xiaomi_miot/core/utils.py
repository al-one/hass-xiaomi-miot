import os
import re
import json
import math
import locale
import aiohttp
import asyncio
import tzlocal
import logging
import fnmatch
import voluptuous as vol
from datetime import datetime, timedelta
from typing import Type, Tuple, Optional, Callable, Set
from functools import wraps
from homeassistant.core import HomeAssistant, split_entity_id  # noqa
from homeassistant.util import slugify, language as language_util
from homeassistant.util.dt import DEFAULT_TIME_ZONE, get_time_zone
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv

from .const import DOMAIN, BUILTIN_DEVICE_CUSTOMIZES, DEVICE_CUSTOMIZES, DATA_CUSTOMIZE
from .translation_languages import TRANSLATION_LANGUAGES

POWER_COST_PATTERN = re.compile(
    r'(?:^|\.)(power_cost_(today|month)(?:_\d+)?)$'
)


def cloud_property_observation(value, timestamp, now, value_range):
    """Validate an integer observation from the cloud or HA restore data."""
    if (type(timestamp) is not int or not 0 < timestamp <= now + 60
            or type(value) is not int or not value_range or len(value_range) < 2
            or not value_range[0] <= value <= value_range[1]):
        return None
    return {'value': value, 'timestamp': timestamp}


def cloud_property_fresh(observation, now, max_age):
    return bool(observation) and -60 <= now - observation['timestamp'] <= max_age


def latest_cloud_property(records, now, value_range):
    """Select an unambiguous integer observation, independent of record order."""
    if not isinstance(records, list):
        return None
    observations = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        try:
            values = json.loads(record.get('value'))
        except (TypeError, ValueError):
            continue
        if not isinstance(values, list) or len(values) != 1:
            continue
        timestamp = record.get('time')
        observation = cloud_property_observation(values[0], timestamp, now, value_range)
        if not observation:
            continue
        # Once conflicting, a timestamp stays ambiguous even on a third sample.
        if observations.setdefault(timestamp, observation) != observation:
            observations[timestamp] = None
    return max((obs for obs in observations.values() if obs),
               key=lambda obs: obs['timestamp'], default=None)


def parse_power_cost_records(records: list) -> list:
    """Decode statistics, keeping invalid dates and removing exact duplicates."""
    parsed = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            parsed.append({})
            continue
        try:
            value = json.loads(record.get('value', '[]'))
        except (TypeError, ValueError):
            value = []
        value = value if isinstance(value, list) else []
        timestamp = record.get('time')
        number = value[0] if value else None
        if (type(timestamp) is int and timestamp > 0
                and isinstance(number, (int, float))
                and normalize_power_cost_value(number) is not None):
            identity = (timestamp, number)
            if identity in seen:
                continue
            seen.add(identity)
        parsed.append({**record, 'value': value})
    return parsed


def power_cost_record_dates(records: list, now: datetime) -> tuple[set, set]:
    """Find observed local dates and ambiguous days, without inventing records."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    dates = set()
    conflicts = set()
    for record in records:
        try:
            timestamp = int(record.get('time', 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if not start.timestamp() <= timestamp < end.timestamp():
            continue
        values = record.get('value', [])
        number = values[0] if values else None
        if (not isinstance(number, (int, float))
                or normalize_power_cost_value(number) is None):
            continue
        day = datetime.fromtimestamp(timestamp, now.tzinfo).date()
        if day in dates:
            conflicts.add(day)
        dates.add(day)
    return dates, conflicts


def power_cost_period(attribute: str, timestamp: datetime) -> str | None:
    """Return the local reset period for a power cost attribute."""
    if match := POWER_COST_PATTERN.search(attribute):
        return timestamp.strftime(
            '%Y-%m-%d' if match.group(2) == 'today' else '%Y-%m'
        )
    return None


def normalize_power_cost_value(value) -> float | None:
    """Return a finite non-negative power cost value."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def power_cost_decreased(value: float, previous: float) -> bool:
    """Ignore arithmetic roundoff, not measurement-sized decreases."""
    return value < previous and previous - value > 8 * max(
        math.ulp(value), math.ulp(previous),
    )


def get_value(obj, key, def_value=None, sep='.'):
    keys = f'{key}'.split(sep)
    result = obj
    for k in keys:
        if result is None:
            return None
        if isinstance(result, dict):
            result = result.get(k, def_value)
        elif isinstance(result, (list, tuple)):
            try:
                result = result[int(k)]
            except Exception:
                result = def_value
    return result


def slugify_object_id(value):
    if obj := slugify(f'{value}'):
        return obj
    obj = re.sub(r'\W+', '_', f'{value}').lower().strip('_')
    return obj or 'miot'


_UNSERIALIZABLE = object()


def _get_customize_via_model(source, model, key=None, default=None):
    cfg = {}
    for m in wildcard_models(model):
        cus = source.get(m) or {}
        if key is not None and key not in cus:
            continue
        if cus:
            cfg = {**cus, **cfg}
    return cfg if key is None else cfg.get(key, default)


def get_customize_via_model(model, key=None, default=None):
    return _get_customize_via_model(DEVICE_CUSTOMIZES, model, key, default)


def get_builtin_customize_via_model(model, key=None, default=None):
    return _get_customize_via_model(BUILTIN_DEVICE_CUSTOMIZES, model, key, default)


def get_customize_via_entity(entity, key=None, default=None):
    if key is None:
        default = {}
    if not isinstance(entity, Entity):
        return default
    cfg = {}
    if entity.hass and entity.entity_id:
        cfg = {
            **(entity.hass.data[DATA_CUSTOMIZE].get(entity.entity_id) or {}),
            **(entity.hass.data[DOMAIN].get(DATA_CUSTOMIZE, {}).get(entity.entity_id) or {}),
        }
        if key is not None and key in cfg:
            return cfg.get(key)
    mls = []
    if model := getattr(entity, 'model', None):
        if hasattr(entity, 'customize_keys'):
            mls.extend(entity.customize_keys)
        mls.append(model)
    for mod in mls:
        cus = get_customize_via_model(mod)
        cfg = {**cus, **cfg}
    return cfg if key is None else cfg.get(key, default)


def get_builtin_customize_via_entity(entity, key=None, default=None):
    if key is None:
        default = {}
    if not isinstance(entity, Entity):
        return default
    cfg = {}
    mls = []
    if model := getattr(entity, 'model', None):
        if hasattr(entity, 'customize_keys'):
            mls.extend(entity.customize_keys)
        mls.append(model)
    for mod in mls:
        cus = get_builtin_customize_via_model(mod)
        cfg = {**cus, **cfg}
    return cfg if key is None else cfg.get(key, default)


def is_same_customize_value(left, right) -> bool:
    """Compare customize values without conflating bool and int/float."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(is_same_customize_value(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(is_same_customize_value(a, b) for a, b in zip(left, right))
    return left == right


def filter_customize_overrides(customizes: dict | None, builtin: dict | None) -> dict:
    """Return only entries missing from builtin or differing in value."""
    if not isinstance(customizes, dict):
        return {}
    base = builtin if isinstance(builtin, dict) else {}
    return {
        k: v
        for k, v in customizes.items()
        if k not in base or not is_same_customize_value(v, base[k])
    }


def _sanitize_yaml_value(value):
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else _UNSERIALIZABLE
    if type(value) is dict:
        result = {}
        for k, v in value.items():
            if type(k) not in (bool, int, float, str):
                return _UNSERIALIZABLE
            sanitized = _sanitize_yaml_value(v)
            if sanitized is _UNSERIALIZABLE:
                return _UNSERIALIZABLE
            result[k] = sanitized
        return result
    if type(value) in (list, tuple):
        result = []
        for item in value:
            sanitized = _sanitize_yaml_value(item)
            if sanitized is _UNSERIALIZABLE:
                return _UNSERIALIZABLE
            result.append(sanitized)
        return result
    return _UNSERIALIZABLE


def sanitize_customize_for_yaml(customizes: dict | None) -> dict:
    """Drop extend_miot_specs and entries that cannot be safely dumped as YAML."""
    if not isinstance(customizes, dict):
        return {}
    result = {}
    for k, v in customizes.items():
        if k == 'extend_miot_specs' or type(k) is not str:
            continue
        sanitized = _sanitize_yaml_value(v)
        if sanitized is _UNSERIALIZABLE:
            continue
        result[k] = sanitized
    return result


class CustomConfigHelper:
    def custom_config(self, key=None, default=None):
        raise NotImplementedError

    def custom_config_bool(self, key=None, default=None):
        val = self.custom_config(key, default)
        try:
            val = cv.boolean(val)
        except vol.Invalid:
            val = default
        return val

    def custom_config_number(self, key=None, default=None):
        num = default
        val = self.custom_config(key)
        if val is not None:
            try:
                num = float(f'{val}')
            except (TypeError, ValueError):
                num = default
        return num

    def custom_config_integer(self, key=None, default=None):
        num = self.custom_config_number(key, default)
        if num is not None:
            num = int(num)
        return num

    def custom_config_list(self, key=None, default=None):
        lst = self.custom_config(key)
        if lst is None:
            return default
        if isinstance(lst, (int, float, bool)):
            lst = [lst]
        elif not isinstance(lst, list):
            lst = f'{lst}'.split(',')
            lst = list(map(lambda x: x.strip(), lst))
        return lst

    def custom_config_json(self, key=None, default=None):
        dic = self.custom_config(key)
        if dic:
            if not isinstance(dic, (dict, list)):
                try:
                    dic = json.loads(dic or '{}')
                except (TypeError, ValueError):
                    dic = None
            if isinstance(dic, (dict, list)):
                return dic
        return default


def get_manifest(field=None, default=None):
    manifest = {}
    with open(f'{os.path.dirname(__file__)}/../manifest.json') as fil:
        manifest = json.load(fil) or {}
    return manifest.get(field, default) if field else manifest


async def async_get_manifest(hass: HomeAssistant, field=None, default=None):
    return await hass.async_add_executor_job(get_manifest, field, default)


def local_zone(hass=None):
    try:
        if isinstance(hass, HomeAssistant):
            return get_time_zone(hass.config.time_zone)
        return tzlocal.get_localzone()
    except KeyError:
        pass
    return DEFAULT_TIME_ZONE


def in_china(hass=None):
    if isinstance(hass, HomeAssistant):
        if hass.config.time_zone in ['Asia/Shanghai', 'Asia/Hong_Kong']:
            return True
    try:
        return f'{locale.getdefaultlocale()[0]}'[:3] == 'zh_'
    except (KeyError, Exception):
        pass
    return False


def wildcard_models(model):
    if not model:
        return []
    if ':' in model:
        return [model]
    wil = re.sub(r'\.[^.]+$', '.*', model)
    return [
        model,
        wil,
        re.sub(r'^[^.]+\.', '*.', wil),
        '*',
    ]


def convert_globs_to_pattern(globs: list[str] | None):
    """Convert a list of globs to a re pattern list."""
    if not globs:
        return None
    translated_patterns = [
        pattern for glob in set(globs) if (pattern := fnmatch.translate(str(glob)))
    ]
    if not translated_patterns:
        return None
    inner = '|'.join(translated_patterns)
    combined = f'(?:{inner})'
    return re.compile(combined)


def get_translation(key, keys=None):
    dic = get_translations(*(keys or []))
    val = dic.get(key, key)
    if isinstance(val, str):
        return val
    return key


def get_translations(*keys):
    dic = {
        **TRANSLATION_LANGUAGES,
        **(TRANSLATION_LANGUAGES.get('_globals', {})),
    }
    for k in keys:
        tls = TRANSLATION_LANGUAGES.get(k)
        if not isinstance(tls, dict):
            continue
        dic.update(tls)
    return dic


def get_translation_langs(hass: HomeAssistant, langs=None):
    lang = hass.config.language
    if not langs:
        return [lang]
    if 'en' not in langs:
        langs.append('en')
    return language_util.matches(lang, langs)


class DeviceException(Exception):
    """Exception wrapping any communication errors with the device."""


def is_offline_exception(exc):
    err = f'{exc}'
    ret = 'Unable to discover the device' in err
    if not ret:
        ret = 'No response from the device' in err
    if not ret:
        ret = 'OSError: [Errno 64] Host is down' in err
    if not ret:
        ret = 'OSError: [Errno 65] No route to host' in err
    return ret


def update_attrs_with_suffix(attrs, new_dict):
    updated_attrs = {}
    for key, value in new_dict.items():
        if key in attrs:
            suffix = 2
            while f"{key}_{suffix}" in attrs:
                suffix += 1
            updated_key = f"{key}_{suffix}"
        else:
            updated_key = key

        updated_attrs[updated_key] = value
    attrs.update(updated_attrs)


def logger_filter(record):
    def sub(msg):
        return re.sub(r'[\w/+-]{30,}', '***', msg)
    if isinstance(record, str):
        return sub(record)
    if isinstance(record, logging.LogRecord):
        record.msg = sub(record.msg)
        return True
    return record


def int_to_rgb(x: int) -> Tuple[int, int, int]:
    """Return a RGB tuple from integer."""
    red = (x >> 16) & 0xFF
    green = (x >> 8) & 0xFF
    blue = x & 0xFF
    return red, green, blue


def rgb_to_int(x: Tuple[int, int, int]) -> int:
    """Return an integer from RGB tuple."""
    return int(x[0] << 16 | x[1] << 8 | x[2])


def aiohttp_retry(
    max_retries: int = 3,
    backoff_factor: float = 2.0,
    retry_on_status: Optional[Set[int]] = None,
    exceptions: Tuple[Type[BaseException], ...] = (aiohttp.ClientError, asyncio.TimeoutError),
    logger=None,
):
    if retry_on_status is None:
        retry_on_status = {500, 502, 503, 504}

    def decorator(func: Callable):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except exceptions as exc:
                    if logger:
                        logger.warning(
                            "Error while executing request from %s, attempt: %s",
                            func.__name__, attempt, exc_info=True,
                        )
                    last_exception = exc
                    if attempt == max_retries:
                        break
                    is_retryable_status = isinstance(exc, aiohttp.ClientConnectorDNSError)
                    if isinstance(exc, aiohttp.ClientResponseError) and exc.status in retry_on_status:
                        is_retryable_status = True
                    if not is_retryable_status:
                        break
                    delay = backoff_factor * (2 ** attempt)
                    await asyncio.sleep(delay)
            if last_exception:
                raise last_exception
        return wrapper
    return decorator


async def async_analytics_track_event(hass: HomeAssistant, event, action, label, value=0, **kwargs):
    pms = {
        'model': label,
        'event': event,
        'action': action,
        'label': label,
        'value': value,
        'tz': hass.config.time_zone,
        'ver': await async_get_manifest(hass, 'version', ''),
        **kwargs,
    }
    url = 'https://hacc.miot-spec.com/api/track'
    try:
        session = async_get_clientsession(hass)
        return await session.post(url, data=pms, timeout=3)
    except (Exception, ValueError):
        return False


class RC4:
    _idx = 0
    _jdx = 0
    _ksa: list

    def __init__(self, pwd):
        self.init_key(pwd)

    def init_key(self, pwd):
        cnt = len(pwd)
        ksa = list(range(256))
        j = 0
        for i in range(256):
            j = (j + ksa[i] + pwd[i % cnt]) & 255
            ksa[i], ksa[j] = ksa[j], ksa[i]
        self._ksa = ksa
        self._idx = 0
        self._jdx = 0
        return self

    def crypt(self, data):
        if isinstance(data, str):
            data = data.encode()
        ksa = self._ksa
        i = self._idx
        j = self._jdx
        out = []
        for byt in data:
            i = (i + 1) & 255
            j = (j + ksa[i]) & 255
            ksa[i], ksa[j] = ksa[j], ksa[i]
            out.append(byt ^ ksa[(ksa[i] + ksa[j]) & 255])
        self._idx = i
        self._jdx = j
        self._ksa = ksa
        return bytearray(out)

    def init1024(self):
        self.crypt(bytes(1024))
        return self
