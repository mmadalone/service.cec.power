"""resources/settings.xml against the code, the language file and the harness."""
import re
import xml.etree.ElementTree as ET

import pytest

from conftest import DEFAULT_SETTINGS, ROOT

SETTINGS = ROOT / "resources" / "settings.xml"
STRINGS = ROOT / "resources" / "language" / "resource.language.en_gb" / "strings.po"


def settings():
    return {s.get("id"): s for s in ET.parse(SETTINGS).iter("setting")}


def test_tv_off_choices():
    found = settings()
    assert "pause_on_tv_off" not in found
    for sid, default, count in (("tv_off_video", "1", 3), ("tv_off_livetv", "3", 4)):
        setting = found[sid]
        assert setting.get("type") == "integer" and setting.find("default").text == default
        values = [opt.text for opt in setting.iter("option")]
        assert values == [str(v) for v in range(count)]


@pytest.mark.parametrize("sid", ["pause_resume_on_return", "input_switch_debounce_ms"])
def test_shown_whenever_a_tv_off_choice_can_pause(sid):
    # Both also govern the TV-off pause and the return to Kodi since 0.9.0.
    conditions = {(c.get("setting"), c.get("operator"), c.text)
                  for c in settings()[sid].iter("condition")}
    assert conditions == {("pause_on_input_switch", "is", "true"),
                          ("tv_off_video", "!is", "0"), ("tv_off_livetv", "!is", "0")}


def test_every_label_has_a_string():
    labels = set(re.findall(r'label="(\d+)"', SETTINGS.read_text()))
    strings = set(re.findall(r'msgctxt "#(\d+)"', STRINGS.read_text()))
    assert labels <= strings


def test_harness_defaults_match_the_settings_file():
    found = settings()
    assert set(found) == set(DEFAULT_SETTINGS)
    for sid in ("tv_off_video", "tv_off_livetv", "mute_on_tv_off", "pause_resume_on_return"):
        assert str(DEFAULT_SETTINGS[sid]).lower() == found[sid].find("default").text
