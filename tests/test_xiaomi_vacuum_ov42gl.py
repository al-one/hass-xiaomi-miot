import json

from custom_components.xiaomi_miot.core.converters import MiotActionConv
from custom_components.xiaomi_miot.core.device_customizes import DEVICE_CUSTOMIZES

MODEL = "xiaomi.vacuum.ov42gl"

EXCLUDED_SERVICE_IIDS = {10, 15, 17, 20, 22}  # vacuum_map, voice_management, ai_small_pictures, custom, self_check


def model_device(make_device, load_miot_spec):
    return make_device(
        load_miot_spec("xiaomi.vacuum.ov42gl.json"),
        model=MODEL,
        customizes=None,  # exercise the real built-in DEVICE_CUSTOMIZES entry, not a stub
    )


def test_noisy_internal_properties_are_excluded(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    mapped_props = {
        c.prop.name
        for c in device.converters
        if getattr(c, "prop", None) is not None
    }
    # `base_station_working_status` is deliberately NOT in this list: it has a dedicated
    # converter (see the base station activity test below) instead of being excluded.
    for excluded in [
        "common_params", "vacuum_route", "room_information",
        "fault_ids", "vacuum_frameware_version", "map_complete_dialog",
    ]:
        assert excluded not in mapped_props


def test_button_actions_cover_parameterless_actions_only(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    buttons = [c for c in device.converters if isinstance(c, MiotActionConv) and c.domain == "button"]
    names = {c.action.name for c in buttons}

    for expected in [
        "start_sweep", "pause_sweeping", "continue_sweep", "start_eject",
        "identify", "start_charge", "reset_filter_life", "reset_mop_life",
    ]:
        assert expected in names

    # Actions that require an `in` parameter can't work as a bare button
    # (see xiaomi_miot_tools_project README: this used to silently misfire).
    for needs_params in ["start_zone_sweep", "start_vacuum_room_sweep", "close_abnormal_card", "remote_control"]:
        assert needs_params not in names

    # `button_actions` is a flat name list matched against every service (it isn't
    # filtered by `exclude_miot_services`), so this only holds because none of the
    # names above happen to collide with an action in those utility services -
    # asserted explicitly so a future edit can't reintroduce one by accident.
    assert not any(c.action.service.iid in EXCLUDED_SERVICE_IIDS for c in buttons)


def test_no_disturb_switch_and_binary_sensors_present(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    by_domain = {}
    for c in device.converters:
        prop = getattr(c, "prop", None)
        if prop is not None:
            by_domain.setdefault(c.domain, set()).add(prop.name)

    assert "no_disturb" in by_domain.get("switch", set())
    assert "current_no_disturb" in by_domain.get("binary_sensor", set())
    assert "statistical_clean_area" in by_domain.get("sensor", set())
    assert "last_clean_time" in by_domain.get("sensor", set())


def test_last_clean_time_is_customized_as_timestamp(make_device, load_miot_spec):
    # Per-property overrides are looked up as "{model}:{prop.name}" (see
    # BasicEntity.customize_keys in core/hass_entity.py) -- matches the pattern
    # already used for xiaomi.vacuum.b108gl:cleaning_area.
    assert DEVICE_CUSTOMIZES[f"{MODEL}:last_clean_time"] == {"device_class": "timestamp"}

    device = model_device(make_device, load_miot_spec)
    prop = device.spec.get_services("vacuum")[0].get_property("last_clean_time")
    assert prop is not None


def test_dnd_and_schedule_are_not_wired_as_converters(make_device, load_miot_spec):
    # MiotOv42glVacuumEntity builds these entities itself (see
    # test_xiaomi_vacuum_ov42gl_schedule_entities.py); a converter would duplicate them.
    device = model_device(make_device, load_miot_spec)
    names = {c.full_name for c in device.converters}
    assert not {n for n in names if ".dnd_" in n or ".schedule_" in n}
    mapped_props = {c.prop.name for c in device.converters if getattr(c, "prop", None) is not None}
    assert not mapped_props & {"order_clean", "enable_time_period"}


def test_fault_conv_translates_confirmed_codes(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    payload = device.decode({"siid": 2, "piid": 3, "value": 320004})
    assert payload["sensor.fault"] == "Wheel Error (turn the robot upside down and clean the wheels)"

    payload = device.decode({"siid": 2, "piid": 3, "value": 0})
    assert payload["sensor.fault"] == "No Fault"

    payload = device.decode({"siid": 2, "piid": 3, "value": 210009})
    assert payload["sensor.fault"] == (
        "Couldn't Return to Charging Station (make sure the dock is powered on and its surroundings are clear)"
    )


def test_fault_conv_falls_back_for_unmapped_codes(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    payload = device.decode({"siid": 2, "piid": 3, "value": 999999})
    assert payload["sensor.fault"] == "Unknown fault (code 999999)"


def test_base_station_activity_conv_decodes_mode_and_progress(make_device, load_miot_spec):
    device = model_device(make_device, load_miot_spec)
    raw = json.dumps({"mode": 2, "progress": 69})
    payload = device.decode({"siid": 2, "piid": 18, "value": raw})
    assert payload["sensor.base_station_activity"] == "Dust Emptying (69%)"
