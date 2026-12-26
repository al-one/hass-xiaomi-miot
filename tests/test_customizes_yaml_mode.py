"""Tests for built-in customize snapshot, diff filtering, rebuild, and YAML mode."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers.entity import Entity

from custom_components.xiaomi_miot import (
    DOMAIN,
    async_reload_integration_config,
    async_setup_entry,
    rebuild_device_customizes,
)
from custom_components.xiaomi_miot.config_flow import XiaomiMiotFlowHandler
from custom_components.xiaomi_miot.core.const import (
    BUILTIN_DEVICE_CUSTOMIZES,
    DATA_CUSTOMIZE,
    DEVICE_CUSTOMIZES,
)
from custom_components.xiaomi_miot.core.utils import (
    filter_customize_overrides,
    get_builtin_customize_via_entity,
    get_builtin_customize_via_model,
    get_customize_via_model,
    is_same_customize_value,
    sanitize_customize_for_yaml,
)


class _DummyEntity(Entity):
    _attr_extra_state_attributes = {}

    def __init__(self, hass, entity_id, model, customize_keys=None):
        self.hass = hass
        self.entity_id = entity_id
        self.model = model
        self.customize_keys = customize_keys or []


@pytest.fixture(autouse=True)
def _restore_device_customizes(hass):
    yield
    hass.data[DOMAIN]["config"] = {}
    hass.data[DOMAIN]["extend_miot_specs"] = {}
    hass.data[DOMAIN]["ui_device_customizes"] = {}
    hass.data[DOMAIN][DATA_CUSTOMIZE] = {}
    rebuild_device_customizes(hass)


def _make_flow(hass, entry=None, context=None):
    flow = XiaomiMiotFlowHandler()
    flow.hass = hass
    flow.context = context or {}
    flow.async_set_unique_id = AsyncMock(return_value=entry)
    flow.async_show_form = MagicMock(side_effect=lambda **kwargs: {"type": "form", **kwargs})
    flow.async_abort = MagicMock(side_effect=lambda **kwargs: {"type": "abort", **kwargs})
    flow.async_create_entry = MagicMock(side_effect=lambda **kwargs: {"type": "create_entry", **kwargs})
    return flow


def _schema_default(result, field_name):
    for key in result["data_schema"].schema:
        if getattr(key, "schema", None) == field_name:
            return key.default()
    raise AssertionError(f"Field {field_name} not found in schema")


def test_builtin_snapshot_is_isolated_from_runtime_and_aliases(hass):
    alias_a = "mrbond.airer.m31a"
    alias_b = "hyd.airer.h51a"
    assert alias_a in BUILTIN_DEVICE_CUSTOMIZES
    assert alias_b in BUILTIN_DEVICE_CUSTOMIZES

    hass.data[DOMAIN]["ui_device_customizes"] = {alias_a: {"interval_seconds": 123}}
    rebuild_device_customizes(hass)

    assert DEVICE_CUSTOMIZES[alias_a]["interval_seconds"] == 123
    assert DEVICE_CUSTOMIZES[alias_b].get("interval_seconds") != 123
    assert BUILTIN_DEVICE_CUSTOMIZES[alias_a].get("interval_seconds") != 123


def test_get_builtin_customize_via_model_ignores_runtime_overrides(hass):
    model = "090615.curtain.wsdml1"
    hass.data[DOMAIN]["config"] = {
        "device_customizes": {
            model: {"chunk_properties": 9, "custom_yaml_key": "from_yaml"},
        }
    }
    hass.data[DOMAIN]["ui_device_customizes"] = {
        model: {"auto_cloud": False, "custom_ui_key": "from_ui"},
    }
    hass.data[DOMAIN]["extend_miot_specs"] = {
        model: [{"siid": 1}],
    }
    rebuild_device_customizes(hass)

    builtin = get_builtin_customize_via_model(model)
    assert builtin["auto_cloud"] is True
    assert builtin["chunk_properties"] == 1
    assert builtin["switch_properties"] == "on,wake_up_mode"
    assert "custom_yaml_key" not in builtin
    assert "custom_ui_key" not in builtin
    assert "extend_miot_specs" not in builtin


def test_get_builtin_customize_via_entity_ignores_data_customize_and_runtime(hass):
    model = "090615.curtain.wsdml1"
    entity_id = "cover.test_curtain"
    ent = _DummyEntity(hass, entity_id, model, customize_keys=[f"{model}:motor"])
    hass.data[DATA_CUSTOMIZE][entity_id] = {"icon": "mdi:curtain"}
    hass.data[DOMAIN][DATA_CUSTOMIZE] = {entity_id: {"interval_seconds": 99}}
    hass.data[DOMAIN]["ui_device_customizes"] = {model: {"chunk_properties": 7}}
    rebuild_device_customizes(hass)

    builtin = get_builtin_customize_via_entity(ent)
    assert builtin["chunk_properties"] == 1
    assert "icon" not in builtin
    assert "interval_seconds" not in builtin


def test_is_same_customize_value_and_filter_overrides():
    assert is_same_customize_value(True, True) is True
    assert is_same_customize_value(True, 1) is False
    assert is_same_customize_value(False, 0) is False
    assert is_same_customize_value({"a": 1, "b": [2, 3]}, {"b": [2, 3], "a": 1}) is True
    assert is_same_customize_value({"a": [1, 2]}, {"a": [2, 1]}) is False
    assert is_same_customize_value({"a": True}, {"a": 1}) is False

    builtin = {
        "auto_cloud": True,
        "chunk_properties": 1,
        "nested": {"a": 1, "b": 2},
    }
    overrides = {
        "auto_cloud": 1,
        "chunk_properties": 1,
        "nested": {"b": 2, "a": 1},
        "interval_seconds": 15,
    }
    assert filter_customize_overrides(overrides, builtin) == {
        "auto_cloud": 1,
        "interval_seconds": 15,
    }
    assert filter_customize_overrides(None, builtin) == {}


def test_sanitize_customize_for_yaml_drops_non_yaml_and_extend():
    class _FakeConv:
        pass

    data = {
        "auto_cloud": True,
        "chunk_properties": 1,
        "extend_miot_specs": [{"siid": 1}],
        "append_converters": [{"class": _FakeConv, "services": ["climate"]}],
        "chunk_coordinators": [{"interval": 10, "props": "on"}],
        "bad_float": float("inf"),
        "nested_bad": {"ok": 1, "bad": _FakeConv},
    }
    assert sanitize_customize_for_yaml(data) == {
        "auto_cloud": True,
        "chunk_properties": 1,
        "chunk_coordinators": [{"interval": 10, "props": "on"}],
    }


async def test_rebuild_priority_and_restore_on_removal(hass):
    model = "090615.curtain.wsdml1"
    hass.data[DOMAIN]["extend_miot_specs"] = {model: [{"siid": 2}]}
    await async_reload_integration_config(
        hass,
        {"device_customizes": {model: {"chunk_properties": 3, "interval_seconds": 25}}},
    )
    entry = SimpleNamespace(
        entry_id="customizes-eid",
        unique_id=f"{DOMAIN}-customizes",
        data={
            "customizing_device": {
                model: {"chunk_properties": 5, "exclude_miot_properties": "foo"},
            },
            "customizing_entity": {
                "cover.test": {"entity_category": "config"},
            },
        },
        options={},
        update_listeners=[object()],
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    await async_setup_entry(hass, entry)
    assert DEVICE_CUSTOMIZES[model]["extend_miot_specs"] == [{"siid": 2}]
    assert DEVICE_CUSTOMIZES[model]["interval_seconds"] == 25
    assert DEVICE_CUSTOMIZES[model]["chunk_properties"] == 5
    assert DEVICE_CUSTOMIZES[model]["exclude_miot_properties"] == "foo"
    assert hass.data[DOMAIN][DATA_CUSTOMIZE] == {"cover.test": {"entity_category": "config"}}

    # Emptying both dicts must still route through async_setup_customizes and restore lower layers.
    empty_entry = SimpleNamespace(
        entry_id="customizes-eid",
        unique_id=f"{DOMAIN}-customizes",
        data={"customizing_device": {}, "customizing_entity": {}},
        options={},
        update_listeners=[object()],
    )
    await async_setup_entry(hass, empty_entry)
    assert DEVICE_CUSTOMIZES[model]["chunk_properties"] == 3
    assert DEVICE_CUSTOMIZES[model]["interval_seconds"] == 25
    assert "exclude_miot_properties" not in DEVICE_CUSTOMIZES[model]
    assert hass.data[DOMAIN][DATA_CUSTOMIZE] == {}

    # Clearing YAML config restores built-in values (inherited from 090615.curtain.*).
    await async_reload_integration_config(hass, {})
    assert "chunk_properties" not in DEVICE_CUSTOMIZES[model]
    assert get_customize_via_model(model)["chunk_properties"] == 1
    assert "interval_seconds" not in DEVICE_CUSTOMIZES[model]


async def test_yaml_mode_device_shows_only_overrides_and_builtin_tip(hass):
    model = "090615.aircondition.ktf"
    hass.data[DOMAIN]["config"] = {
        "device_customizes": {
            model: {"yaml_only_option": "yes"},
        }
    }
    rebuild_device_customizes(hass)
    entry = SimpleNamespace(
        entry_id="customizes-eid",
        data={
            "customizing_device": {
                model: {
                    "current_temp_property": "setmode.roomtemp",
                    "interval_seconds": 20,
                }
            }
        },
    )
    flow = _make_flow(hass, entry=entry, context={"customizing_via": "customizing_device"})
    result = await flow.async_step_customizing({"model": model, "yaml_mode": True})

    assert _schema_default(result, "yaml_customizes") == {"interval_seconds": 20}
    tip = result["description_placeholders"]["tip"]
    assert "current_temp_property: setmode.roomtemp" in tip
    assert "append_converters" not in tip
    assert "yaml_only_option" not in tip


async def test_yaml_mode_device_save_strips_builtin_and_pops_when_empty(hass):
    model = "090615.curtain.wsdml1"
    entry = SimpleNamespace(
        entry_id="customizes-eid",
        data={"customizing_device": {model: {"interval_seconds": 10}}},
    )
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()

    flow = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_device",
            "last_step": True,
            "customize_key": model,
            "yaml_mode": True,
        },
    )
    result = await flow.async_step_customizing(
        {
            "yaml_customizes": {
                "auto_cloud": True,
                "chunk_properties": 1,
                "interval_seconds": 30,
            }
        }
    )
    assert result["type"] == "abort"
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["customizing_device"][model] == {"interval_seconds": 30}

    # Submitting only built-in values removes the model key entirely.
    flow2 = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_device",
            "last_step": True,
            "customize_key": model,
            "yaml_mode": True,
        },
    )
    await flow2.async_step_customizing({"yaml_customizes": {"auto_cloud": True, "chunk_properties": 1}})
    saved2 = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert model not in saved2["customizing_device"]


async def test_yaml_mode_entity_shows_only_overrides_and_save_strips_builtin(hass):
    model = "090615.curtain.wsdml1"
    entity_id = "cover.my_curtain"
    ent = _DummyEntity(hass, entity_id, model)
    hass.data[DOMAIN]["entities"][entity_id] = ent
    hass.states.async_set(entity_id, "open", {"friendly_name": "My Curtain"})

    entry = SimpleNamespace(
        entry_id="customizes-eid",
        data={
            "customizing_entity": {
                entity_id: {
                    "auto_cloud": True,
                    "entity_category": "config",
                }
            }
        },
    )
    flow = _make_flow(hass, entry=entry, context={"customizing_via": "customizing_entity"})
    result = await flow.async_step_customizing({"entity": entity_id, "yaml_mode": True})

    assert _schema_default(result, "yaml_customizes") == {"entity_category": "config"}
    assert "chunk_properties: 1" in result["description_placeholders"]["tip"]

    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    save_flow = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_entity",
            "last_step": True,
            "customize_key": entity_id,
            "yaml_mode": True,
        },
    )
    await save_flow.async_step_customizing(
        {"yaml_customizes": {"auto_cloud": True, "entity_category": "diagnostic"}}
    )
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["customizing_entity"][entity_id] == {"entity_category": "diagnostic"}


async def test_yaml_mode_strips_extend_miot_specs_on_display_and_save(hass):
    model = "090615.curtain.wsdml1"
    entry = SimpleNamespace(
        entry_id="customizes-eid",
        data={
            "customizing_device": {
                model: {
                    "extend_miot_specs": [{"siid": 9}],
                    "interval_seconds": 22,
                }
            }
        },
    )
    flow = _make_flow(hass, entry=entry, context={"customizing_via": "customizing_device"})
    result = await flow.async_step_customizing({"model": model, "yaml_mode": True})
    assert _schema_default(result, "yaml_customizes") == {"interval_seconds": 22}

    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    save_flow = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_device",
            "last_step": True,
            "customize_key": model,
            "yaml_mode": True,
        },
    )
    await save_flow.async_step_customizing(
        {"yaml_customizes": {"extend_miot_specs": [{"siid": 10}], "interval_seconds": 40}}
    )
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved["customizing_device"][model] == {"interval_seconds": 40}

    # Submitting only extend_miot_specs removes the model key.
    save_flow2 = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_device",
            "last_step": True,
            "customize_key": model,
            "yaml_mode": True,
        },
    )
    await save_flow2.async_step_customizing({"yaml_customizes": {"extend_miot_specs": [{"siid": 10}]}})
    saved2 = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert model not in saved2["customizing_device"]


@pytest.mark.parametrize("bad_yaml", [["not", "a", "dict"], "plain_string", False, 0])
async def test_yaml_mode_rejects_non_dict_without_deleting_existing(hass, bad_yaml):
    model = "090615.curtain.wsdml1"
    entry = SimpleNamespace(
        entry_id="customizes-eid",
        data={
            "customizing_device": {
                model: {"interval_seconds": 22, "auto_cloud": True},
            }
        },
    )
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()

    flow = _make_flow(
        hass,
        entry=entry,
        context={
            "customizing_via": "customizing_device",
            "last_step": True,
            "customize_key": model,
            "yaml_mode": True,
        },
    )
    result = await flow.async_step_customizing({"yaml_customizes": bad_yaml})

    assert result["type"] == "form"
    assert result["errors"] == {"yaml_customizes": "invalid_yaml"}
    assert result["last_step"] is True
    assert flow.context["last_step"] is True
    assert flow.context["customize_key"] == model
    assert flow.context["yaml_mode"] is True
    assert _schema_default(result, "yaml_customizes") == {"interval_seconds": 22}
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_reload.assert_not_awaited()


async def test_form_mode_keeps_prefilling_defaults(hass):
    model = "090615.curtain.wsdml1"
    entry = SimpleNamespace(entry_id="customizes-eid", data={})
    flow = _make_flow(hass, entry=entry, context={"customizing_via": "customizing_device"})
    result = await flow.async_step_customizing({"model": model, "yaml_mode": False})

    assert _schema_default(result, "chunk_properties") == 1
    assert "auto_cloud" in _schema_default(result, "bool2selects")
