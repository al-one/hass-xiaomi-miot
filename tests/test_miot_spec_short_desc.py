import pytest

from custom_components.xiaomi_miot.core.const import DOMAIN, TRANSLATION_LANGUAGES
from custom_components.xiaomi_miot.core.miot_spec import MiotSpec


def _make_spec(
    hass,
    *,
    service_name='voice',
    service_desc='主机语音相关服务',
    prop_name='volume',
    prop_desc='音量',
    translations=None,
):
    dat = {
        'type': 'urn:miot-spec-v2:device:vacuum:0000A006:ijai-v3:1',
        'description': 'Robot Cleaner',
        'services': [
            {
                'iid': 5,
                'type': f'urn:ijai-spec:service:{service_name}:00007804:ijai-v3:1',
                'description': service_desc,
                'properties': [
                    {
                        'iid': 1,
                        'type': f'urn:ijai-spec:property:{prop_name}:00000001:ijai-v3:1',
                        'description': prop_desc,
                        'format': 'uint8',
                        'access': ['read', 'write', 'notify'],
                    },
                ],
            },
        ],
    }
    return MiotSpec(hass, dat, translations=translations)


@pytest.mark.parametrize('language', ['en', 'en-US', 'en-GB'])
def test_short_desc_falls_back_from_chinese_under_english_locale(hass, language):
    hass.config.language = language
    spec = _make_spec(hass)
    prop = spec.services[5].properties[1]

    assert prop.short_desc == 'voice volume'
    assert prop.friendly_desc == 'voice volume'


@pytest.mark.parametrize('language', ['zh-Hans', 'zh-Hant', 'de'])
def test_short_desc_keeps_chinese_under_non_english_locale(hass, language):
    hass.config.language = language
    spec = _make_spec(hass)
    prop = spec.services[5].properties[1]

    assert prop.short_desc == '主机语音相关服务 音量'
    assert prop.friendly_desc == '主机语音相关服务 音量'


def test_short_desc_respects_integration_language_override(hass):
    hass.config.language = 'en'
    hass.data[DOMAIN]['config'] = {'language': 'zh'}
    spec = _make_spec(hass)
    prop = spec.services[5].properties[1]

    assert prop.short_desc == '主机语音相关服务 音量'


def test_short_desc_preserves_english_part_when_only_one_side_is_chinese(hass):
    hass.config.language = 'en'

    spec_prop_zh = _make_spec(hass, service_desc='Voice', prop_desc='音量')
    assert spec_prop_zh.services[5].properties[1].short_desc == 'Voice volume'

    spec_serv_zh = _make_spec(hass, service_desc='主机语音相关服务', prop_desc='Volume')
    assert spec_serv_zh.services[5].properties[1].short_desc == 'voice Volume'


def test_short_desc_deduplicates_matching_fallback_names(hass):
    hass.config.language = 'en'

    spec_same_zh = _make_spec(hass, service_name='volume', service_desc='音量', prop_name='volume', prop_desc='音量')
    assert spec_same_zh.services[5].properties[1].short_desc == 'volume'

    spec_mixed_case = _make_spec(hass, service_name='voice', service_desc='Voice', prop_name='voice', prop_desc='语音')
    assert spec_mixed_case.services[5].properties[1].short_desc == 'Voice'


def test_short_desc_falls_back_when_english_spec_translation_is_chinese(hass):
    hass.config.language = 'en'

    spec = _make_spec(
        hass,
        translations={
            'en': {
                'service:005': '主机语音相关服务',
                'service:005:property:001': '音量',
            },
        },
    )
    assert spec.services[5].properties[1].short_desc == 'voice volume'

    spec_on = _make_spec(
        hass,
        prop_name='on',
        prop_desc='Switch Status',
        translations={
            'en': {
                'service:005': '主机语音相关服务',
                'service:005:property:001': 'Switch Status',
            },
        },
    )
    assert spec_on.services[5].properties[1].short_desc == 'voice Switch Status'


def test_short_desc_prefers_english_spec_and_builtin_translations(hass, monkeypatch):
    hass.config.language = 'en'

    spec_trans = _make_spec(
        hass,
        translations={'en': {'service:005:property:001': 'Voice Volume'}},
    )
    assert spec_trans.services[5].properties[1].short_desc == 'Voice Volume'

    monkeypatch.setitem(TRANSLATION_LANGUAGES, 'voice', {'音量': 'Speaker Volume'})
    spec_dict = _make_spec(hass)
    assert spec_dict.services[5].properties[1].short_desc == 'voice Speaker Volume'


def test_short_desc_keeps_non_cjk_unicode_under_english_locale(hass):
    hass.config.language = 'en'
    spec = _make_spec(hass, service_desc='Environment', prop_desc='Temperature (°C)')
    assert spec.services[5].properties[1].short_desc == 'Environment Temperature (°C)'


def test_short_desc_fixture_zhimi_heater_nb1_chinese_property(hass, load_miot_spec):
    hass.config.language = 'en'
    spec = load_miot_spec('zhimi.heater.nb1.json')
    prop = spec.services[8].properties[1]

    assert prop.short_desc == 'private_service button_pressed'
    assert prop.friendly_desc == 'private_service button_pressed'
