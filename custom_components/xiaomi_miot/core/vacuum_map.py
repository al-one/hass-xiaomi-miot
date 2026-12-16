"""Fetch and decode a Xiaomi vacuum map without retaining map content."""

import asyncio
import base64
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
import re
from time import time as _epoch_now
import zlib

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from homeassistant.core import HomeAssistant
from yarl import URL

from .xiaomi_cloud import CloudSid, MiotCloud

_SIGNING_API = '/v2/home/get_interim_file_url_pro'
_FDS_AUTHORITY = re.compile(r"[a-z0-9-]+\.fds\.api\.xiaomi\.com(?::443)?", re.ASCII | re.IGNORECASE)
_EXPIRY_MARGIN = 10
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_MAX_JSON_BYTES = 16 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_SIGNING_TIMEOUT = 15
_DOWNLOAD_TIMEOUT = ClientTimeout(total=15)


class VacuumMapError(Exception):
    """A transport failure whose message is safe to log or show to the user."""

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _fds_url(value: object) -> URL:
    if isinstance(value, str) and value and not any(ord(c) <= 32 or ord(c) == 127 for c in value):
        try:
            # Do not requote or normalize a signed path or query.
            url = URL(value, encoded=True)
            if (
                url.scheme == "https"
                and _FDS_AUTHORITY.fullmatch(url.raw_authority)
                and url.raw_path != "/"
                and "#" not in value
            ):
                return url
        except ValueError:
            pass
    raise VacuumMapError("Vacuum map signing returned an unsafe URL")


def _signed_download(response: object) -> tuple[URL, float]:
    code = response.get("code") if isinstance(response, dict) else None
    if type(code) is not int or code != 0:
        raise VacuumMapError("Vacuum map signing failed")
    result = response.get("result")
    if not isinstance(result, dict) or result.get("method", "GET") != "GET":
        raise VacuumMapError("Vacuum map signing returned invalid metadata")
    url = _fds_url(result.get("url"))
    expiry = result.get("expires_time")
    try:
        if isinstance(expiry, bool):
            raise ValueError
        expiry = float(expiry)
    except (TypeError, ValueError, OverflowError):
        raise VacuumMapError("Vacuum map signing returned invalid expiry") from None
    if not math.isfinite(expiry):
        raise VacuumMapError("Vacuum map signing returned invalid expiry")
    if expiry >= 100_000_000_000:  # Epoch milliseconds, rather than seconds.
        expiry /= 1000
    if expiry <= _epoch_now():
        raise VacuumMapError("Vacuum map signing returned an expired URL")
    return url, expiry


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = float(value)
        else:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                # The obsolete asctime form carries no zone; RFC 7231 dates are UTC.
                date = date.replace(tzinfo=timezone.utc)
            seconds = max(0.0, date.timestamp() - _epoch_now())
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    return seconds if math.isfinite(seconds) else None


def _decode_map(data: bytearray) -> dict:
    try:
        compressed = base64.b64decode(data.strip(), validate=True)
        inflater = zlib.decompressobj()
        raw = inflater.decompress(compressed, _MAX_JSON_BYTES + 1)
        if len(raw) > _MAX_JSON_BYTES:
            raise VacuumMapError("Vacuum map decode: JSON too large")
        if not inflater.eof or inflater.unused_data:
            raise VacuumMapError("Vacuum map decode: invalid zlib stream")
        decoded = json.loads(raw)
    except (ValueError, zlib.error, RecursionError):
        raise VacuumMapError("Vacuum map decode: invalid payload") from None
    if not isinstance(decoded, dict):
        raise VacuumMapError("Vacuum map decode: expected a JSON object")
    return decoded


def vacuum_map_cloud_scope(cloud: MiotCloud) -> tuple[str, str]:
    """Snapshot the region and account of a mutable cloud session."""
    return cloud.default_server, str(cloud.user_id or cloud.username or '')


class VacuumMapClient:
    """Cache only the signed URL; callers serialize fetches for one device."""

    def __init__(self, hass: HomeAssistant):
        self._hass = hass
        self._cached: tuple[tuple, URL, float] | None = None
        self._generation = 0

    def clear(self) -> None:
        """Invalidate the cached URL, including any signature request in flight."""
        self._cached = None
        self._generation += 1

    @staticmethod
    def _key(cloud: MiotCloud, obj_name: str) -> tuple:
        return cloud, *vacuum_map_cloud_scope(cloud), obj_name

    async def async_fetch(self, cloud: MiotCloud, obj_name: str) -> dict:
        """Download fresh map data, re-signing once if access is denied."""
        if cloud is None or cloud.sid != CloudSid.XIAOMIIO:
            self.clear()
            raise VacuumMapError("Vacuum map signing requires xiaomiio cloud")
        if not isinstance(obj_name, str) or not obj_name.strip():
            self.clear()
            raise VacuumMapError("Vacuum map signing requires an object name")

        generation = self._generation
        key = self._key(cloud, obj_name)

        def check_scope():
            if vacuum_map_cloud_scope(cloud) != key[1:3]:
                self._cached = None
                raise VacuumMapError("Vacuum map cloud scope changed")

        for attempt in range(2):
            cached = self._cached
            if (
                cached and cached[0][0] is cloud and cached[0][1:] == key[1:]
                and cached[2] > _epoch_now() + _EXPIRY_MARGIN
            ):
                _, url, _ = cached
            else:
                self._cached = None
                try:
                    async with asyncio.timeout(_SIGNING_TIMEOUT):
                        response = await cloud.async_request_api(
                            _SIGNING_API, {"obj_name": obj_name}, method="POST",
                            debug=False, timeout=_SIGNING_TIMEOUT, raise_timeout=True,
                        )
                except TimeoutError:
                    raise VacuumMapError("Vacuum map signing request timed out") from None
                except Exception:
                    # Cloud errors can carry request or response details.
                    raise VacuumMapError("Vacuum map signing request failed") from None
                check_scope()
                url, expiry = _signed_download(response)
                if generation == self._generation:
                    self._cached = (key, url, expiry)

            status, body = await self._async_download(url)
            check_scope()
            if status not in (401, 403):
                result = await self._hass.async_add_executor_job(_decode_map, body)
                check_scope()
                return result
            self._cached = None
            if attempt:
                raise VacuumMapError(f"Vacuum map download: HTTP {status}")

    async def _async_download(self, url: URL) -> tuple[int, bytearray]:
        try:
            # A short-lived session sends no account credentials and cannot
            # retain server cookies or survive a device reload.
            async with (
                ClientSession(
                    cookie_jar=DummyCookieJar(),
                    trust_env=False,
                    auto_decompress=False,
                    headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
                ) as session,
                session.get(url, allow_redirects=False, timeout=_DOWNLOAD_TIMEOUT) as response,
            ):
                status = response.status
                if status in (401, 403):
                    return status, bytearray()
                if status != 200:
                    retry_after = _retry_after(response.headers.get("Retry-After")) if status in (429, 503) else None
                    raise VacuumMapError(f"Vacuum map download: HTTP {status}", retry_after=retry_after)
                if response.content_length is not None and response.content_length > _MAX_DOWNLOAD_BYTES:
                    raise VacuumMapError("Vacuum map download: body too large")
                body = bytearray()
                async for chunk in response.content.iter_chunked(_CHUNK_BYTES):
                    if len(body) + len(chunk) > _MAX_DOWNLOAD_BYTES:
                        raise VacuumMapError("Vacuum map download: body too large")
                    body.extend(chunk)
                return status, body
        except TimeoutError:
            raise VacuumMapError("Vacuum map download timed out") from None
        except (ClientError, ValueError, OSError):
            raise VacuumMapError("Vacuum map download failed") from None
