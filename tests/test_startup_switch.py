"""0.9.2: the start-up switch. At a real Kodi start (not an add-on restart), if the TV is on
and its input is unknown, the add-on sends <Active Source> (never <Image View On>) after a
fresh power check at least 10 s after start, so a TV still going to standby after Kodi's stop
is never caught answering "on". Checks at +10, +20 and +30 s, then it gives up."""
import xml.etree.ElementTree as ET

import pytest

from conftest import ROOT

SWITCHED = "start-up switch: TV is on, input unknown -> switching it to Kodi (active source)"
MUTES_AFTER_A_HELD_MARKER_WITH_THE_TV_ON = 2  # the start-up mute fix toggles twice


def start(env, **settings):
    settings.setdefault("startup_switch_if_on", True)
    return env.start(**settings)


def run_to(env, mon, seconds):
    """Watchdog passes, one a second, until `seconds` after the add-on started."""
    while env.clock.monotonic() - mon._started_at < seconds - 1e-9:
        env.step(1.0)


def active_sources(env):
    return [cmd for cmd in env.sub.popens if "--active-source" in cmd]


def wakes(env):
    return [cmd for cmd in env.sub.popens if "--image-view-on" in cmd]


def switches(env):
    return env.log_text().count(SWITCHED)


def test_tv_on_is_switched_to_kodi_after_10_s(env):
    mon = start(env)
    run_to(env, mon, 9)
    assert active_sources(env) == []
    run_to(env, mon, 11)
    assert active_sources(env) == [
        ["/usr/bin/cec-ctl", "-d", mon.cec_device, "--active-source", "phys-addr=1.0.0.0"]]
    assert wakes(env) == []                   # never <Image View On>
    assert mon._wake_sent_at is None          # no wake grace that would hold off an "off"
    assert mon._displayed_pa == "1.0.0.0"
    assert mon._claim_at is not None and mon._bus_pa_at is None  # our own claim, not the bus
    assert not mon._startup_switch_pending
    assert switches(env) == 1


def test_a_tv_still_going_off_is_left_off(env):
    env.tv.script = ["on"]   # the first check still finds it on (Kodi's stop hook) ...
    env.tv.power = "silent"  # ... then it is off
    mon = start(env)
    run_to(env, mon, 35)
    assert active_sources(env) == [] and wakes(env) == []
    assert "start-up switch: TV is off -> leaving it off" in env.log_text()


@pytest.mark.parametrize("answer", ["silent", "to-standby"])
def test_an_off_tv_is_left_off_even_if_it_comes_on_later(env, answer):
    env.tv.power = answer
    mon = start(env)
    run_to(env, mon, 15)
    env.tv.power = "on"  # turned on later, without a message (nothing announced)
    run_to(env, mon, 60)
    assert active_sources(env) == []
    assert "start-up switch: TV is off -> leaving it off" in env.log_text()


def test_unknown_power_gives_up_after_30_s(env):
    env.tv.power = "enonet"
    mon = start(env)
    run_to(env, mon, 31)
    assert 'start-up switch: no fresh "on" answer in 30 s -> giving up' in env.log_text()
    env.tv.power = "on"
    run_to(env, mon, 60)
    assert active_sources(env) == []


@pytest.mark.parametrize("message", ["console", "tv_key"])
def test_a_known_input_is_left_alone(env, message):
    mon = start(env)
    run_to(env, mon, 5)
    if message == "console":
        env.bus(4, 15, 0x82, 0x20, 0x00)     # a console says it is on screen: 2.0.0.0
        shown = "2.0.0.0"
    else:
        env.bus(0, 4, 0x44, 0x01)            # a TV remote key: Kodi is on screen
        shown = "1.0.0.0"
    run_to(env, mon, 35)
    assert active_sources(env) == []
    assert "start-up switch: not needed, the TV shows " + shown in env.log_text()


def test_an_input_arriving_during_the_check_wins(env):
    mon = start(env)
    run_to(env, mon, 9)

    def console_then_on():
        env.bus(4, 15, 0x82, 0x20, 0x00)
        return "on"

    env.tv.script = [console_then_on]
    run_to(env, mon, 11)
    assert active_sources(env) == []
    assert mon._displayed_pa == "2.0.0.0"
    assert "start-up switch: not needed, the TV shows 2.0.0.0" in env.log_text()


@pytest.mark.parametrize("when", ["at_start", "at_5_s"])
def test_gaming_mode_stops_it_for_good(env, when):
    if when == "at_start":
        env.kodi.settings["gaming_mode"] = True
    mon = start(env)
    if when == "at_5_s":
        run_to(env, mon, 5)
        mon._write_gaming_property(True)
    run_to(env, mon, 7)
    assert "start-up switch: skipped (gaming mode)" in env.log_text()
    mon._write_gaming_property(False)  # off again before the checks at 10, 20 and 30 s
    run_to(env, mon, 60)
    assert active_sources(env) == []


def test_setting_off_at_start_arms_nothing(env):
    mon = start(env, startup_switch_if_on=False)
    assert not mon._startup_switch_pending
    assert env.kodi.window_props.get("service.cec.power.started") == "1"
    run_to(env, mon, 35)
    assert active_sources(env) == []
    assert "start-up switch" not in env.log_text()


def test_setting_switched_off_while_pending(env):
    mon = start(env)
    run_to(env, mon, 5)
    env.kodi.settings["startup_switch_if_on"] = False
    mon.onSettingsChanged()
    run_to(env, mon, 35)
    assert active_sources(env) == []
    assert "start-up switch: skipped (switched off in the settings)" in env.log_text()


def test_a_missing_setting_counts_as_on(env):
    mon = start(env)
    del env.kodi.settings["startup_switch_if_on"]  # an older settings definition still loaded
    mon._read_settings()
    assert mon.startup_switch_if_on is True


def test_it_checks_by_itself_when_nothing_else_watches_the_tv(env):
    mon = start(env, mute_on_tv_off=False, tv_off_video=0, tv_off_livetv=0,
                switch_source_on_resume=False)
    run_to(env, mon, 11)
    assert switches(env) == 1
    probes = len(env.tv.probes)
    run_to(env, mon, 45)
    assert len(env.tv.probes) == probes  # no more checks once it is done


def test_once_per_kodi_start(env):
    mon = start(env)
    run_to(env, mon, 11)
    env.tv.power = "silent"
    run_to(env, mon, 30)
    env.tv.power = "on"
    env.tv_on_routing()
    run_to(env, mon, 60)
    assert switches(env) == 1


def test_shared_mode_skips_it(env):
    mon = start(env)
    mon._follower_mode = env.svc._CEC_MODE
    run_to(env, mon, 35)
    assert active_sources(env) == []
    assert "start-up switch: skipped (another CEC stack holds the device)" in env.log_text()


def test_a_follower_never_ready_gives_up(env):
    mon = start(env, follower=False)
    run_to(env, mon, 31)
    assert active_sources(env) == []
    assert 'start-up switch: no fresh "on" answer in 30 s -> giving up' in env.log_text()


@pytest.mark.parametrize("flag", ["_stopping", "_quitting"])
@pytest.mark.parametrize("when", ["before", "during_the_check"])
def test_stopping_or_quitting_ends_it_quietly(env, flag, when):
    mon = start(env)
    run_to(env, mon, 5)
    if when == "before":
        setattr(mon, flag, True)
    else:
        def stop_then_on():
            setattr(mon, flag, True)
            return "on"
        run_to(env, mon, 9)
        env.tv.script = [stop_then_on]
    run_to(env, mon, 35)
    assert active_sources(env) == []
    assert not mon._startup_switch_pending
    assert "start-up switch" not in env.log_text()


def test_a_paused_video_is_left_alone(env):
    env.play_video(paused=True)
    mon = start(env)
    run_to(env, mon, 11)
    env.join_pause_timer()
    assert switches(env) == 1
    assert env.kodi.pauses == 0
    assert not [m for m, _ in env.kodi.jsonrpc_calls if m == "Player.Open"]


@pytest.mark.parametrize("switch_on", [True, False])
def test_the_switch_touches_no_mute(env, switch_on):
    # A marker left by the last session, the TV on: the start-up mute check toggles the same
    # way with the switch on or off, and the switch itself adds no mute change.
    env.write_marker("held\n")
    mon = start(env, startup_switch_if_on=switch_on)
    run_to(env, mon, 9)
    mutes = env.mute_builtins()
    run_to(env, mon, 35)
    assert switches(env) == (1 if switch_on else 0)
    assert env.mute_builtins() == mutes == MUTES_AFTER_A_HELD_MARKER_WITH_THE_TV_ON


def test_a_skipped_check_waits_for_the_next(env):
    mon = start(env)
    run_to(env, mon, 9)
    env.clock.advance(0.5)
    env.bus(0, 4, 0x90, 0x00)  # the TV reports "on" by itself: the 10 s check is skipped
    env.step(0.5)
    assert switches(env) == 0
    run_to(env, mon, 21)
    assert switches(env) == 1


def test_an_off_tv_after_the_switch_is_seen_at_once(env):
    mon = start(env)
    run_to(env, mon, 11)
    env.tv.power = "silent"
    mon._request_probe()
    env.step(1.0)
    assert mon._tv_power is False  # no wake grace holds the "off" verdict back


def test_an_add_on_restart_is_not_a_kodi_start(env):
    env.kodi.window_props["service.cec.power.started"] = "1"
    mon = start(env)
    assert not mon._startup_switch_pending
    assert "start-up switch: not a Kodi start (add-on restarted) -> skipped" in env.log_text()
    run_to(env, mon, 35)
    assert active_sources(env) == []


def test_settings_file_has_the_setting():
    root = ET.parse(ROOT / "resources" / "settings.xml").getroot()
    group = next(g for g in root.iter("group") if g.get("id") == "9")
    assert group.get("label") == "30090"
    setting = group.find("setting")
    assert setting.get("id") == "startup_switch_if_on"
    assert setting.get("label") == "30091"
    assert setting.findtext("default") == "true"
    po = (ROOT / "resources" / "language" / "resource.language.en_gb" / "strings.po").read_text()
    assert 'msgctxt "#30090"\nmsgid "When Kodi starts"' in po
    assert 'msgctxt "#30091"\nmsgid "Switch the TV to Kodi if it is on"' in po


# --- review of 0.9.2
def test_a_booting_tv_read_as_off_early_is_switched_later(env):
    # A TV still booting at Kodi start doesn't answer for a few seconds: the early "off"
    # waits, and the check at 10 s finds it on.
    env.tv.script = ["silent", "silent"]
    mon = start(env)
    run_to(env, mon, 3)
    assert mon._tv_power is False
    run_to(env, mon, 11)
    assert switches(env) == 1
    assert "TV is off -> leaving it off" not in env.log_text()


def test_the_confirm_check_can_find_it_on(env):
    mon = start(env)
    run_to(env, mon, 9)
    env.tv.script = ["silent", "on"]  # the 10 s check: no answer, then the confirm answers
    run_to(env, mon, 11)
    assert switches(env) == 1


def test_it_waits_while_the_bus_reader_is_down(env):
    mon = start(env)
    run_to(env, mon, 9)
    mon._follower_mode = None  # the follower restarts after an error
    run_to(env, mon, 15)
    assert switches(env) == 0
    mon._follower_mode = env.svc._CEC_MODE_EXCL
    run_to(env, mon, 21)
    assert switches(env) == 1


def test_an_old_kodi_is_not_a_kodi_start(env):
    # The add-on installed, enabled or updated from <= 0.9.1 in a Kodi running for an hour.
    env.kodi_age = 3600.0
    mon = start(env)
    assert not mon._startup_switch_pending
    assert "start-up switch: not a Kodi start (add-on restarted) -> skipped" in env.log_text()
    assert env.kodi.window_props.get("service.cec.power.started") == "1"


@pytest.mark.parametrize("age, kodi_start", [(120.0, True), (180.0, True), (181.0, False)])
def test_a_slow_kodi_start_still_counts(env, age, kodi_start):
    # Kodi can wait most of a minute (for example for the system to mount disks) before it
    # starts its services; up to 3 minutes still counts as a Kodi start.
    env.kodi_age = age
    mon = start(env)
    assert mon._startup_switch_pending is kodi_start


def test_an_unknown_kodi_age_relies_on_the_property(env):
    env.kodi_age = None
    mon = start(env)
    assert mon._startup_switch_pending


def test_an_early_off_reading_waits_for_the_10_s_check(env):
    # Read "off" at about 1 s and still silent at the +3 s re-check: the switch waits, and the
    # 10 s check, finding the TV on (it came on without a message), switches it.
    env.tv.power = "silent"
    mon = start(env)
    run_to(env, mon, 6)
    assert mon._tv_power is False and mon._startup_switch_pending
    env.tv.power = "on"
    run_to(env, mon, 11)
    assert switches(env) == 1
    assert "TV is off -> leaving it off" not in env.log_text()
