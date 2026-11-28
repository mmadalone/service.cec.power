"""0.9.3: an add-on restart while Kodi runs on (an update, a reinstall, off and on). The stopping
copy hands what it knows to the next one through a Home window property: the input the TV shows
and a screensaver countdown still waiting. The next copy uses it only if nobody listened to the
bus for at most 5 s in total. The mute fix for Kodi 21's restored-mute flag runs once per Kodi
run, so an add-on restart no longer flicks the mute."""
import json
import threading

import pytest

KODI = "1.0.0.0"
TV_APPS = "0.0.0.0"
EXCL, SHARED = 0x21, 0x11
PROP = "service.cec.power.handover"


def known_input(env, **settings):
    """TV on and showing Kodi: it announced its input, as the tested TV does."""
    mon = env.start(**settings)
    env.tv_on_routing()
    env.join_pause_timer()
    env.step()
    assert mon._displayed_pa == KODI and mon._tv_power is True
    return mon


def tv_apps(env):
    """The TV announces its own apps or home screen."""
    env.bus(0, 15, 0x82, 0x00, 0x00)
    env.join_pause_timer()


def fire_check(env, mon):
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    return env.log_text()


# ------------------------------------------------------------------------- input
def test_the_input_is_handed_over_and_the_next_standby_fires(env):
    mon = known_input(env)
    mon2 = env.restart_addon(mon, gap=0.5)
    log = env.log_text()
    assert "handed over to the next start of this add-on: input 1.0.0.0" in log
    assert ("input handed over by the previous copy of this add-on: 1.0.0.0 "
            "(nothing listened for 0.5 s)") in log
    assert mon2._displayed_pa == KODI
    assert PROP not in env.kodi.window_props  # read once
    assert "standby decision: FIRE (displayed source confirms self" in fire_check(env, mon2)


def test_without_a_hand_over_the_standby_is_skipped_as_before(env):
    mon = known_input(env)
    mon2 = env.restart_addon(mon, gap=6.0)
    assert ("input 1.0.0.0 from the previous copy of this add-on not used: nothing listened "
            "for 6.0 s (limit 5 s)") in env.log_text()
    assert mon2._displayed_pa is None
    assert PROP not in env.kodi.window_props  # cleared although not used
    assert "SUPPRESS_UNKNOWN" in fire_check(env, mon2)


@pytest.mark.parametrize("gap, used", [(5.0, True), (5.25, False)])
def test_the_limit_is_5_s(env, gap, used):
    mon = known_input(env)
    mon2 = env.restart_addon(mon, gap=gap)
    assert (mon2._displayed_pa == KODI) is used


def test_the_limit_counts_quick_restarts_together(env):
    mon = known_input(env)
    mon2 = env.restart_addon(mon, gap=3.0)
    assert mon2._displayed_pa == KODI
    env.step()
    mon3 = env.restart_addon(mon2, gap=3.0)
    assert mon3._displayed_pa is None
    assert "nothing listened for 6.0 s (limit 5 s)" in env.log_text()


@pytest.mark.parametrize("confirm", ["bus", "key"])
def test_a_message_or_key_after_the_hand_over_resets_the_count(env, confirm):
    mon = known_input(env)
    mon2 = env.restart_addon(mon, gap=3.0)
    if confirm == "bus":
        env.bus(0, 15, 0x86, 0x10, 0x00)       # the TV repeats: Kodi's input
    else:
        env.bus(0, 4, 0x44, 0x01)              # a key on the TV remote (Up) ...
        env.bus(0, 4, 0x45)                    # ... released
    env.join_pause_timer()
    mon3 = env.restart_addon(mon2, gap=3.0)
    assert mon3._displayed_pa == KODI
    assert "(nothing listened for 3.0 s)" in env.log_text()


def test_another_input_handed_over_suppresses_the_standby_and_pauses_nothing(env):
    mon = known_input(env)
    env.play_video()
    tv_apps(env)
    assert env.kodi.pauses == 1                 # the old copy paused for the switch
    env.kodi.infobools["Player.Paused"] = False  # you resumed it while the TV shows its apps
    mon2 = env.restart_addon(mon)
    env.join_pause_timer()
    env.run(3)
    assert mon2._displayed_pa == TV_APPS
    assert env.kodi.pauses == 1                 # not paused again by the new copy
    assert "SUPPRESS_OTHER_ACTIVE (displayed source is 0.0.0.0" in fire_check(env, mon2)


def test_an_input_handed_over_counts_as_already_acted_on(env):
    # The TV flicks to Kodi and straight back to its apps (one evaluation after the switch
    # delay): the old copy had already paused for the apps, so the new one doesn't pause again.
    mon = known_input(env)
    env.play_video()
    tv_apps(env)
    env.kodi.infobools["Player.Paused"] = False  # you resumed it
    env.restart_addon(mon)
    env.bus(0, 15, 0x86, 0x10, 0x00)
    env.bus(0, 15, 0x82, 0x00, 0x00)
    env.join_pause_timer()
    assert env.kodi.pauses == 1


def test_with_kodis_input_handed_over_a_tv_off_still_pauses_once(env):
    mon = known_input(env)
    env.play_video()
    mon2 = env.restart_addon(mon)
    env.step()
    env.tv.power = "silent"
    env.run(10)
    env.join_pause_timer()
    assert mon2._tv_power is False
    assert env.kodi.pauses == 1


def test_unknown_or_off_is_not_handed_over(env):
    mon = env.start()
    env.restart_addon(mon)
    assert "handed over" not in env.log_text()
    env.kodi.logs.clear()
    mon = known_input(env)
    env.play_video()
    env.tv.power = "silent"
    env.run(10)
    env.join_pause_timer()
    assert env.mon._displayed_pa == "off"
    env.restart_addon(env.mon)
    assert "handed over" not in env.log_text()
    assert PROP not in env.kodi.window_props


def test_nothing_is_written_while_the_follower_still_runs(env):
    mon = known_input(env)
    env.svc._SHUTDOWN_BUDGET_S = 0.2
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, args=(5,), daemon=True)
    stuck.start()
    mon._follower_thread = stuck              # the follower outlives the join
    mon._quiet_at = env.clock.monotonic()
    mon.shutdown()
    release.set()
    stuck.join(2)
    assert PROP not in env.kodi.window_props


def test_nothing_is_written_when_kodi_quits(env):
    mon = known_input(env)
    mon.onNotification("xbmc", "System.OnQuit", "{}")
    mon._quiet_at = env.clock.monotonic()
    mon.shutdown()
    assert PROP not in env.kodi.window_props


def test_nothing_is_written_without_a_listening_follower(env):
    mon = known_input(env)
    env.restart_addon(mon, listened=False)
    assert "handed over" not in env.log_text()


@pytest.mark.parametrize("first", ["bus", "self-claim"])
def test_what_the_new_copy_learns_first_wins(env, first):
    mon = known_input(env)
    tv_apps(env)                              # handed over: the TV's apps
    mon._quiet_at = env.clock.monotonic()
    mon.shutdown()
    env.clock.advance(0.5)
    mon2 = env.start()
    if first == "bus":
        env.bus(0, 15, 0x86, 0x10, 0x00)      # heard first: Kodi
    else:
        mon2._update_displayed(KODI, "self-claim", from_bus=False)  # e.g. a TV wake
    mon2._adopt_handover(EXCL)
    assert mon2._displayed_pa == KODI
    assert "input handed over by the previous copy" not in env.log_text()


def test_a_message_after_the_hand_over_replaces_it(env):
    mon = known_input(env)
    mon2 = env.restart_addon(mon)
    tv_apps(env)
    assert mon2._displayed_pa == TV_APPS
    assert mon2._input_unheard == 0.0


def test_a_wrong_off_undone_keeps_the_time_nobody_listened(env):
    mon = known_input(env)
    env.play_video()
    mon2 = env.restart_addon(mon, gap=3.0)
    env.tv.power = "silent"
    for _ in range(20):
        env.step()
        if mon2._displayed_pa == "off":
            break
    assert mon2._displayed_pa == "off"           # a wrong "off" verdict acted (paused)
    env.tv.power = "on"
    env.run(4)                                   # the +3 s re-check finds it on: undone
    assert "it never went off, back to 1.0.0.0" in env.log_text()
    assert mon2._displayed_pa == KODI and mon2._input_unheard == pytest.approx(3.0)
    mon3 = env.restart_addon(mon2, gap=3.0)
    assert mon3._displayed_pa is None            # 6 s in all: not used


def test_not_used_when_the_new_copy_cant_hear_the_bus(env):
    mon = known_input(env)
    mon._quiet_at = env.clock.monotonic()
    mon.shutdown()
    env.clock.advance(0.5)
    mon2 = env.start()
    mon2._adopt_handover(EXCL, can_hear=False)
    assert mon2._displayed_pa is None
    assert PROP not in env.kodi.window_props
    assert "not used: the CEC adapter isn't set up" in env.log_text()


def test_shared_mode_doesnt_use_it(env):
    mon = known_input(env)
    mon._quiet_at = env.clock.monotonic()
    mon.shutdown()
    env.clock.advance(0.5)
    mon2 = env.start()
    mon2._adopt_handover(SHARED)
    assert mon2._displayed_pa is None
    assert PROP not in env.kodi.window_props
    assert "not used: another CEC stack holds the device" in env.log_text()


@pytest.mark.parametrize("raw", [
    "not json",
    json.dumps([1, 2]),
    json.dumps({"v": 2, "until": 1000.0, "pa": KODI}),
    json.dumps({"v": 1, "until": "soon", "pa": KODI}),
    json.dumps({"v": 1, "until": True, "pa": KODI}),
    json.dumps({"v": 1, "until": 1000.0, "unheard": -1, "pa": KODI}),
    json.dumps({"v": 1, "until": 1000.0, "pa": "1.0.0"}),
    json.dumps({"v": 1, "until": 1000.0, "pa": KODI, "standby_due": "later"}),
    json.dumps({"v": 1, "until": 1000.0}),
    '{"v": 1, "until": NaN, "pa": "1.0.0.0"}',
])
def test_a_damaged_hand_over_is_ignored(env, raw):
    assert env.svc._parse_handover(raw) is None
    mon = env.start()
    env.kodi.window_props[PROP] = raw
    mon._adopt_handover(EXCL)
    assert mon._displayed_pa is None
    assert PROP not in env.kodi.window_props


# --------------------------------------------------------------------- countdown
def test_a_running_countdown_continues_with_the_time_it_had_left(env):
    mon = known_input(env)
    env.screensaver(True)
    assert env.standby_schedules == [600]
    env.clock.advance(99.5)
    env.restart_addon(mon, gap=0.5)
    assert env.standby_schedules == [600, pytest.approx(500.0)]
    log = env.log_text()
    assert "handed over to the next start of this add-on: input 1.0.0.0, standby countdown " \
           "500 s left" in log
    assert "screensaver countdown handed over: TV standby in 500 s" in log


def test_a_countdown_is_handed_over_with_the_input_unknown(env):
    mon = env.start()
    env.screensaver(True)
    env.restart_addon(mon)
    assert len(env.standby_schedules) == 2
    assert "input" not in env.log_text().split("handed over to the next start")[1].split("\n")[0]


def test_a_countdown_that_already_decided_is_not_handed_over(env):
    mon = known_input(env)
    env.screensaver(True)
    mon._standby_worker(0)                    # the countdown ran out: the standby was decided
    assert "standby decision: FIRE" in env.log_text()
    env.restart_addon(mon)
    assert env.standby_schedules == [600]     # no second standby in this screensaver session
    assert "screensaver countdown handed over" not in env.log_text()


def test_a_countdown_running_out_during_the_stop_is_not_handed_over(env):
    mon = known_input(env)
    env.screensaver(True)

    class Deciding:
        """The countdown passed its last check just before the stop: while shutdown waits for
        it, it clears its deadline and decides (fires) instead of stopping."""
        def is_alive(self):
            return True

        def join(self, timeout=None):
            with mon._lock:
                mon._standby_due = None

    mon._standby_thread = Deciding()
    env.restart_addon(mon)
    assert env.standby_schedules == [600]       # no second standby
    assert "standby countdown" not in env.log_text()


def test_with_no_delay_there_is_nothing_to_hand_over(env):
    mon = known_input(env, standby_delay_minutes=0)
    env.screensaver(True)                     # decided at once
    env.restart_addon(mon)
    assert env.standby_schedules == []


def test_a_cancelled_countdown_is_not_handed_over(env):
    mon = known_input(env)
    env.screensaver(True)
    env.screensaver(False)
    env.restart_addon(mon)
    assert env.standby_schedules == [600]
    assert "standby countdown" not in env.log_text()   # not even offered


@pytest.mark.parametrize("why", ["screensaver closed", "standby off"])
def test_no_countdown_when_it_no_longer_applies(env, why):
    mon = known_input(env)
    env.screensaver(True)
    if why == "screensaver closed":
        env.kodi.infobools["System.ScreenSaverActive"] = False
        env.restart_addon(mon)
    else:
        env.restart_addon(mon, standby_on_screensaver=False)
    assert env.standby_schedules == [600]


# -------------------------------------------------------------------------- mute
def tv_off_muted(env):
    mon = known_input(env)
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    return mon


def test_an_add_on_restart_doesnt_flick_the_mute(env):
    mon = tv_off_muted(env)
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is False and env.marker() == "released\n"
    builtins = env.mute_builtins()
    env.restart_addon(mon)
    env.run(5)
    assert env.mute_builtins() == builtins
    assert "startup: add-on restarted while Kodi runs -> nothing to clear" in env.log_text()
    assert env.marker() is None


def test_an_add_on_restart_keeps_your_unmute_while_the_tv_is_off(env):
    mon = tv_off_muted(env)
    env.kodi.user_toggle_mute()               # you unmute with the TV off
    env.step(0.1)
    assert env.marker() == "released\noverride\n"
    builtins = env.mute_builtins()
    mon2 = env.restart_addon(mon)
    env.run(35)
    assert mon2._tv_power is False
    assert env.kodi.ae_muted is False         # your choice still holds
    assert mon2._mute_override_epoch is not None
    assert env.mute_builtins() == builtins


def test_a_restart_before_the_first_mute_check_still_fixes_kodis_flag(env):
    env.write_marker("released\n")
    env.kodi.restart_with_saved_mute()        # Kodi starts audible but "muted" inside
    mon = env.start()
    mon2 = env.restart_addon(mon)             # e.g. an update right after Kodi's start
    env.run(5)
    assert env.mute_builtins() >= 1
    assert "cleared any mute Kodi saved from the last session" in env.log_text()
    assert env.kodi.m_muted is False
    assert mon2._mute_fix_done is False


def test_after_the_first_mute_check_a_restart_doesnt_toggle_again(env):
    env.write_marker("released\n")
    env.kodi.restart_with_saved_mute()
    mon = env.start()
    env.run(5)                                # the start check ran and fixed Kodi's flag
    assert "cleared any mute Kodi saved from the last session" in env.log_text()
    env.write_marker("released\n")            # e.g. the add-on muted and unmuted since
    builtins = env.mute_builtins()
    env.restart_addon(mon)
    env.run(5)
    assert env.mute_builtins() == builtins
    assert "startup: add-on restarted while Kodi runs -> nothing to clear" in env.log_text()
