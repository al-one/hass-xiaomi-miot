"""Manage manual scenes for one Xiaomi cloud account."""

import asyncio
from collections import Counter
import logging

from aiohttp import ClientError

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .xiaomi_cloud import MiCloudException, manual_scene_id

_LOGGER = logging.getLogger(__name__)
REFRESH_INTERVAL = 600
HOME_READ_CONCURRENCY = 3
SCENE_REQUEST_ERRORS = (MiCloudException, ClientError, OSError, ValueError)


def scene_key(scene):
    return scene['home_id'], scene['scene_id']


def _home_scope(home_id, owner_uid, name):
    return {
        'home_id': manual_scene_id(home_id),
        'owner_uid': manual_scene_id(owner_uid),
        'home_name': name.strip() if isinstance(name, str) else '',
    }


def manual_scene_button_names(scenes):
    names = [f'{s.get("home_name") or s["home_id"]} {s["scene_name"]}' for s in scenes]
    counts = Counter(names)
    return [f'{name} {s["home_id"]}-{s["scene_id"]}' if counts[name] > 1 else name
            for s, name in zip(scenes, names)]


def scene_error(key):
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


class ManualScenes:
    """One entry owns its metadata task, snapshots, listeners and executions."""

    def __init__(self, entry):
        self.entry = entry
        self.hass = entry.hass
        self.cloud = entry.cloud
        self._account = self.cloud.unique_id
        self.signal = f'{DOMAIN}.manual_scenes.{entry.id}'
        self._store = Store(self.hass, 1, f'{DOMAIN}.manual_scenes.{entry.id}', private=True)
        self._homes = {}
        self._scenes = {}
        self._names = {}
        self._task = None
        self._timer = None
        self._pending = False
        self._loaded = False
        self._cache_dirty = False
        self._cache_unreadable = False
        self._closed = False
        self._cloud_available = True  # No separate network probe is introduced.
        self._executions = {}
        self._unsub_stop = None

    @property
    def enabled(self):
        return (not self._closed and not self.hass.is_stopping
                and self.cloud.unique_id == self._account
                and not self.entry.get_config('disable_manual_scenes', False))

    @property
    def scenes(self):
        return {key: dict(value) for key, value in self._scenes.items()}

    @property
    def scene_keys(self):
        return self._scenes.keys()

    def get_scene(self, key):
        scene = self._scenes.get(key)
        return dict(scene) if scene else None

    def name(self, key):
        return self._names.get(key)

    def route(self, key):
        """Return the available route, not a guarantee of execution."""
        return 'cloud' if self.enabled and key in self._scenes and self._cloud_available else None

    def notify(self):
        if not self._closed:
            async_dispatcher_send(self.hass, self.signal)

    def _set_scenes(self, scenes):
        if self._scenes != scenes:
            self._scenes = scenes
            self._names = dict(zip(scenes, manual_scene_button_names(scenes.values())))
            self._cache_dirty = True
            self.notify()

    def cloud_status(self, available):
        """Passive feedback from the existing cloud traffic; no extra ping."""
        if not self.enabled or available == self._cloud_available:
            return
        self._cloud_available = available
        self.notify()
        if available:
            self.request_refresh()

    def _selected(self, home_id):
        mode = self.entry.get_config('filter_home_id')
        if not mode:
            return True
        values = self.entry.get_config('home_id_list', []) or []
        matches = home_id in {str(value) for value in values}
        return matches if mode == 'include' else not matches

    def _parse_scenes(self, home, records):
        if not isinstance(records, list):
            raise MiCloudException('Xiaomi manual scene list is invalid')
        scenes = {}
        for record in records:
            if not isinstance(record, dict):
                raise MiCloudException('Xiaomi manual scene record is invalid')
            name = record.get('scene_name')
            if not isinstance(name, str) or not name.strip():
                raise MiCloudException('Xiaomi manual scene name is invalid')
            for field in ('home_id', 'owner_uid'):
                if field in record and manual_scene_id(record[field]) != home[field]:
                    raise MiCloudException('Xiaomi manual scene scope does not match')
            scene = {**home, 'scene_id': manual_scene_id(record.get('scene_id')), 'scene_name': name}
            if record.get('room_id') is not None:
                scene['room_id'] = manual_scene_id(record['room_id'])
            key = scene_key(scene)
            if key in scenes and scenes[key] != scene:
                raise MiCloudException('Xiaomi manual scene list has conflicting records')
            scenes[key] = scene
        return scenes

    async def async_start(self):
        """Only the cache is awaited during platform setup."""
        if self._loaded or not self.enabled:
            return
        self._unsub_stop = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self.async_close,
        )
        try:
            cached = await self._store.async_load()
        except (HomeAssistantError, OSError, ValueError):
            cached = None
            self._cache_dirty = self._cache_unreadable = True
            _LOGGER.debug('Manual scene cache unavailable')
        if self._closed:
            return
        if isinstance(cached, dict) and cached.get('account') == self._account:
            self._restore_homes(cached.get('homes'))
        self._loaded = True
        self.request_refresh()

    def _restore_homes(self, homes):
        """Keep only selected homes with an unambiguous owner and scene list."""
        if not isinstance(homes, list):
            return
        by_home = {}
        conflicts = set()
        for home in homes:
            try:
                scoped = _home_scope(home['home_id'], home['owner_uid'], home.get('home_name'))
                home_id = scoped['home_id']
                if not self._selected(home_id):
                    continue
                records = self._parse_scenes(scoped, home['scenes'])
            except (KeyError, TypeError, MiCloudException):
                continue
            if home_id in by_home and (self._homes[home_id] != scoped or by_home[home_id] != records):
                conflicts.add(home_id)
            self._homes[home_id] = scoped
            by_home[home_id] = records
        for home_id in conflicts:
            del self._homes[home_id], by_home[home_id]
        self._set_scenes({key: scene for records in by_home.values() for key, scene in records.items()})
        self._cache_dirty = len(by_home) != len(homes)

    def request_refresh(self):
        if not self.enabled or not self._loaded:
            return
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._task is not None:
            self._pending = True
            return
        self._task = self.hass.async_create_background_task(
            self._refresh(), 'xiaomi_miot manual scenes', eager_start=False,
        )

    async def _refresh(self):
        try:
            await self._refresh_homes()
        except SCENE_REQUEST_ERRORS:
            _LOGGER.debug('Manual scene metadata refresh unavailable')
        finally:
            self._task = None
            pending, self._pending = self._pending, False
            if self.enabled:
                if pending:
                    self.request_refresh()
                else:
                    self._timer = self.hass.loop.call_later(REFRESH_INTERVAL, self.request_refresh)

    async def _refresh_homes(self):
        homes = await self.cloud.async_get_manual_scene_homes()
        if not self.enabled:
            return
        # Validate the complete home snapshot before removing any old home.
        selected = {}
        for home in homes:
            item = _home_scope(home.get('id'), home.get('uid', self.cloud.user_id), home.get('name'))
            home_id = item['home_id']
            if home_id in selected and selected[home_id] != item:
                raise MiCloudException('Conflicting Xiaomi scene home identities')
            if self._selected(home_id):
                selected[home_id] = item
        # A new authoritative scope revokes the old owner before any list I/O.
        if selected != self._homes:
            retained = {key: dict(scene, home_name=selected[key[0]]['home_name'])
                        for key, scene in self._scenes.items()
                        if key[0] in selected
                        and scene['owner_uid'] == selected[key[0]]['owner_uid']}
            self._homes = selected
            self._cache_dirty = True
            self._set_scenes(retained)
        by_home = {home_id: {} for home_id in selected}
        for key, scene in self._scenes.items():
            by_home[key[0]][key] = scene
        homes_to_read = iter(selected.items())
        incomplete = False

        async def read_homes():
            nonlocal incomplete
            for home_id, home in homes_to_read:
                if not self.enabled:
                    return
                try:
                    records = await self.cloud.async_get_manual_scene_home(home)
                    by_home[home_id] = self._parse_scenes(home, records)
                except SCENE_REQUEST_ERRORS:
                    incomplete = True
                    _LOGGER.debug('Manual scene home refresh unavailable; retaining scoped metadata')

        async with asyncio.TaskGroup() as group:
            workers = [group.create_task(read_homes())
                       for _ in range(min(HOME_READ_CONCURRENCY, len(selected)))]
            # TaskGroup alone treats a cancelled child as success. Propagate it
            # so the group joins its siblings without publishing a partial list.
            await asyncio.gather(*workers)
        if not self.enabled:
            return
        updated = {key: scene for scenes in by_home.values() for key, scene in scenes.items()}
        self._set_scenes(updated)
        # Never replace an unreadable cache with a partial snapshot.
        if not self._cache_dirty or (self._cache_unreadable and incomplete):
            return
        payload = {'account': self._account, 'homes': [
            {**home, 'scenes': list(by_home[home_id].values())}
            for home_id, home in selected.items()
        ]}
        try:
            await self._store.async_save(payload)
        except (HomeAssistantError, OSError, ValueError):
            # In-memory empty homes remain authoritative even if saving fails.
            _LOGGER.debug('Manual scene cache save unavailable')
        else:
            self._cache_dirty = self._cache_unreadable = False

    async def async_execute(self, scene):
        return await self.cloud.async_run_manual_scene(scene)

    async def async_run(self, key):
        if self.route(key) is None:
            raise scene_error('scene_unavailable')
        if key in self._executions:
            raise scene_error('scene_busy')
        scene = self.get_scene(key)
        self._executions[key] = asyncio.current_task()
        try:
            if await self.async_execute(scene) is not True:
                raise scene_error('scene_failed')
        except SCENE_REQUEST_ERRORS as exc:
            raise scene_error('scene_result_unknown') from exc
        finally:
            self._executions.pop(key, None)

    async def async_close(self, event=None):
        if self._closed:
            return
        self._closed = True
        if self._unsub_stop:
            if event is None:
                self._unsub_stop()
            self._unsub_stop = None
        self._pending = False
        if self._timer:
            self._timer.cancel()
            self._timer = None
        tasks = set(self._executions.values())
        if self._task:
            tasks.add(self._task)
        tasks.discard(asyncio.current_task())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._executions.clear()


async def async_remove_scene_cache(hass, entry_id):
    await Store(hass, 1, f'{DOMAIN}.manual_scenes.{entry_id}').async_remove()
