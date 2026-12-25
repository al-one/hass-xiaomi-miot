"""Support for Xiaomi image entities."""
import logging

from homeassistant.components.image import (
    DOMAIN as ENTITY_DOMAIN,
    ImageEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import (
    DOMAIN,
    CONF_MODEL,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    MiotEntity,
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

SERVICE_TO_METHOD = {}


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
        for vsrv in spec.get_services('vacuum'):
            if not (vsrv.get_property('room_information') and vsrv.get_action('start_vacuum_room_sweep')):
                continue
            map_srv = spec.get_service('vacuum_map')
            if map_srv and map_srv.get_property('map_obj_name'):
                entities.append(RobotMapImageEntity(hass, config, vsrv))
    for entity in entities:
        hass.data[DOMAIN]['entities'][entity.unique_id] = entity
    async_add_entities(entities)
    bind_services_to_entries(hass, SERVICE_TO_METHOD)


class RobotMapImageEntity(MiotEntity, ImageEntity):
    """Renders the vacuum's cloud map (vacuum_map.map_obj_name) as a PNG image.

    Subscribes to `Device.vacuum_map_coordinator` so cloud downloads stay in
    one place (`Device.data['vacuum_map']`) and renders PNG bytes on demand
    with an in-memory cache keyed by map object identity and layer toggles.
    """

    _attr_should_poll = False
    _attr_content_type = 'image/png'

    def __init__(self, hass: HomeAssistant, config: dict, miot_service: MiotService):
        MiotEntity.__init__(self, miot_service, config=config, logger=_LOGGER)
        ImageEntity.__init__(self, hass)
        self._name = f'{self.device_name} Map'
        self._unique_id = f'{self._unique_id}-map'
        self.entity_id = self._miot_service.spec.generate_entity_id(self, 'map', ENTITY_DOMAIN)
        self._available = True
        self._map_data = None
        self._render_cache_key = None
        self._render_cache_png = None

    def _toggle_entity_ids(self):
        prefix = self.entity_id_prefix.split('.', 1)[-1]
        return (
            f'switch.{prefix}_map_show_base',
            f'switch.{prefix}_map_show_robot',
            f'switch.{prefix}_map_show_zones',
        )

    def _toggle(self, entity_id):
        state = self.hass.states.get(entity_id)
        return True if state is None else state.state == 'on'

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        coordinator = self.device.vacuum_map_coordinator
        if not coordinator:
            self.logger.info('%s: no vacuum map coordinator (map disabled?), map image disabled', self.name_model)
            return
        self._map_data = self.device.data.get('vacuum_map')
        if isinstance(self._map_data, dict):
            self._attr_image_last_updated = dt_util.utcnow()
        self.async_on_remove(coordinator.async_add_listener(self._handle_map_coordinator_update))
        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                list(self._toggle_entity_ids()),
                self._handle_toggle_change,
            )
        )

    @callback
    def _handle_map_coordinator_update(self):
        new_data = self.device.data.get('vacuum_map')
        if new_data is not self._map_data:
            self._map_data = new_data
            self._attr_image_last_updated = dt_util.utcnow() if isinstance(self._map_data, dict) else None
            self.async_write_ha_state()

    @callback
    def _handle_toggle_change(self, _event):
        if isinstance(self._map_data, dict):
            self._attr_image_last_updated = dt_util.utcnow()
            self.async_write_ha_state()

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

    async def async_image(self) -> bytes | None:
        if not isinstance(self._map_data, dict):
            return None
        base_id, robot_id, zones_id = self._toggle_entity_ids()
        show_base = self._toggle(base_id)
        show_robot = self._toggle(robot_id)
        show_zones = self._toggle(zones_id)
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
