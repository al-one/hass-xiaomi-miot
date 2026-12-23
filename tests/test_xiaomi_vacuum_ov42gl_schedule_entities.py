"""Tests for the DND and cleaning schedule entities of xiaomi.vacuum.ov42gl (H50 Pro).

The packing helpers are covered in test_xiaomi_vacuum_ov42gl_schedule.py. These tests
check that MiotOv42glVacuumEntity reads the raw property once, builds its sub-entities
from it, and never loses the other fields when a single one of them is written.
"""

import json
from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.xiaomi_miot.core.vacuum_schedule import pack_dnd_schedule
from custom_components.xiaomi_miot.vacuum import MiotOv42glVacuumEntity

MODEL = "xiaomi.vacuum.ov42gl"
DND_PROP = (11, 2)
SCHEDULE_PROP = (2, 19)

# 21:05-07:06, captured with the Xiaomi Home app
DND_SAMPLE = 352651014

# Mon+Wed+Fri at 09:46, vacuum-only, captured with the Xiaomi Home app
SCHEDULE_SAMPLE = {
    "id": [1785851231],
    "on": [1],
    "week": [170],  # 128 (flag) + 32 (Mon) + 8 (Wed) + 2 (Fri)
    "time": [2350],  # 9 * 256 + 46
    "clean_conf": [{"mode": 1, "mop": 1}],
}


@pytest.fixture
def make_vacuum(hass, make_device, load_miot_spec, monkeypatch):
    monkeypatch.setattr(
        "homeassistant.helpers.entity.Entity.async_write_ha_state", lambda self: None,
    )

    def _make(raw_values):
        device = make_device(load_miot_spec("xiaomi.vacuum.ov42gl.json"), model=MODEL)
        added = {}
        for domain in ("switch", "time", "select"):
            device.entry.adders[domain] = (
                lambda entities, update_before_add=False: added.update({e._attr: e for e in entities})
            )
        vacuum = MiotOv42glVacuumEntity(
            {"hass": hass, "device": device, "model": MODEL, "name": "Test Vacuum"},
            device.spec.get_service("vacuum"),
        )
        vacuum.hass = hass
        vacuum._async_read_raw_property = AsyncMock(side_effect=lambda siid, piid: raw_values.get((siid, piid)))
        vacuum.async_set_miot_property = AsyncMock(return_value=SimpleNamespace(is_success=True, error=None))
        return vacuum, added

    return _make


def last_write(vacuum):
    siid, piid, value = vacuum.async_set_miot_property.await_args.args
    return (siid, piid), value


async def test_dnd_entities_show_the_period_read_from_the_device(make_vacuum):
    vacuum, added = make_vacuum({DND_PROP: DND_SAMPLE})
    await vacuum._async_setup_dnd_entities()

    assert added["dnd_start"].native_value == time(21, 5)
    assert added["dnd_end"].native_value == time(7, 6)


async def test_dnd_write_preserves_the_other_half(make_vacuum):
    vacuum, added = make_vacuum({DND_PROP: DND_SAMPLE})
    await vacuum._async_setup_dnd_entities()

    await added["dnd_start"].async_set_value(time(22, 30))
    assert last_write(vacuum) == (DND_PROP, pack_dnd_schedule(22, 30, 7, 6))

    # The second write has to keep the value of the first one, not the one read at setup.
    await added["dnd_end"].async_set_value(time(6, 15))
    assert last_write(vacuum) == (DND_PROP, pack_dnd_schedule(22, 30, 6, 15))
    assert added["dnd_start"].native_value == time(22, 30)
    assert added["dnd_end"].native_value == time(6, 15)


async def test_dnd_write_defaults_unread_half_to_midnight(make_vacuum):
    vacuum, added = make_vacuum({})
    await vacuum._async_setup_dnd_entities()

    await added["dnd_start"].async_set_value(time(22, 30))
    assert last_write(vacuum) == (DND_PROP, pack_dnd_schedule(22, 30, 0, 0))


async def test_failed_dnd_write_raises_and_is_not_remembered(make_vacuum):
    vacuum, added = make_vacuum({DND_PROP: DND_SAMPLE})
    await vacuum._async_setup_dnd_entities()

    vacuum.async_set_miot_property.return_value = SimpleNamespace(is_success=False, error="timeout")
    with pytest.raises(HomeAssistantError):
        await added["dnd_start"].async_set_value(time(22, 30))
    assert added["dnd_start"].native_value == time(21, 5)

    vacuum.async_set_miot_property.return_value = SimpleNamespace(is_success=True, error=None)
    await added["dnd_end"].async_set_value(time(6, 15))
    assert last_write(vacuum) == (DND_PROP, pack_dnd_schedule(21, 5, 6, 15))


async def test_schedule_entities_show_the_schedule_read_from_the_device(make_vacuum):
    vacuum, added = make_vacuum({SCHEDULE_PROP: json.dumps(SCHEDULE_SAMPLE)})
    await vacuum._async_setup_schedule_entities()

    assert added["schedule_enabled"].is_on is True
    assert added["schedule_time"].native_value == time(9, 46)
    assert added["schedule_mode"].current_option == "Sweep"
    assert added["schedule_mode"].options == ["Sweep", "Mop", "Sweep Mop", "Sweep Before Mopping"]
    days_on = {
        attr.removeprefix("schedule_day_")
        for attr, entity in added.items()
        if attr.startswith("schedule_day_") and entity.is_on
    }
    assert days_on == {"monday", "wednesday", "friday"}


async def test_schedule_writes_preserve_the_rest_of_the_schedule(make_vacuum):
    vacuum, added = make_vacuum({SCHEDULE_PROP: json.dumps(SCHEDULE_SAMPLE)})
    await vacuum._async_setup_schedule_entities()

    await added["schedule_day_tuesday"].async_turn_on()
    prop, value = last_write(vacuum)
    expected = {**SCHEDULE_SAMPLE, "week": [170 | 16]}
    assert prop == SCHEDULE_PROP
    assert json.loads(value) == expected

    # `mop` has no entity of its own and must survive a mode change.
    await added["schedule_mode"].async_select_option("Sweep Mop")
    expected = {**expected, "clean_conf": [{"mode": 3, "mop": 1}]}
    assert json.loads(last_write(vacuum)[1]) == expected

    await added["schedule_time"].async_set_value(time(6, 5))
    expected = {**expected, "time": [6 * 256 + 5]}
    assert json.loads(last_write(vacuum)[1]) == expected

    await added["schedule_enabled"].async_turn_off()
    expected = {**expected, "on": [0]}
    assert json.loads(last_write(vacuum)[1]) == expected


async def test_turning_off_the_last_schedule_day_clears_the_week(make_vacuum):
    vacuum, added = make_vacuum({SCHEDULE_PROP: json.dumps({**SCHEDULE_SAMPLE, "week": [128 | 32]})})
    await vacuum._async_setup_schedule_entities()

    await added["schedule_day_monday"].async_turn_off()
    assert json.loads(last_write(vacuum)[1])["week"] == [0]
