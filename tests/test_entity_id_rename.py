"""Renaming an entity_id must not detach the entity from the integration."""
from datetime import timedelta
from unittest.mock import patch

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_miot import DOMAIN
from custom_components.xiaomi_miot.core.converters import BaseConv
from custom_components.xiaomi_miot.core.hass_entity import XEntity


async def test_renamed_entity_keeps_receiving_device_updates(
    hass, make_device, load_miot_spec,
):
    device = make_device(load_miot_spec('xiaomi.plug.04.json'))
    entity = XEntity(device, BaseConv('test_value', 'sensor'))
    entity._attr_device_info = None
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    platform = EntityPlatform(
        hass=hass, logger=device.log, domain='sensor', platform_name=DOMAIN,
        platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    platform.config_entry = entry
    await platform.async_add_entities([entity])
    device.dispatch({'sensor.test_value': 1})
    assert hass.states.get(entity.entity_id).state == '1'

    er.async_get(hass).async_update_entity(
        entity.entity_id, new_entity_id='sensor.renamed',
    )
    await hass.async_block_till_done()
    device.dispatch({'sensor.test_value': 2})

    assert hass.states.get('sensor.renamed').state == '2'
    assert hass.data[DOMAIN]['entities']['sensor.renamed'] is entity
    assert device.listeners.count(entity.on_device_update) == 1
    await platform.async_reset()


def test_in_place_entity_id_change_rekeys_entity(hass, make_device, load_miot_spec):
    device = make_device(load_miot_spec('xiaomi.plug.04.json'))
    entity = XEntity(device, BaseConv('test_value', 'sensor'))
    old_entity_id = entity.entity_id
    entities = hass.data[DOMAIN]['entities']
    entities[old_entity_id] = entity
    entity.entity_id = 'sensor.renamed'

    # Older Home Assistant releases don't have the base method
    with patch.object(Entity, 'async_entity_id_changed', create=True):
        entity.async_entity_id_changed(old_entity_id)

    assert entities == {'sensor.renamed': entity}
