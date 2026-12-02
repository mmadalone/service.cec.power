"""0.9.0 TV-off action: per-kind choices (videos / live TV), pause at the verdict, stop at the
re-checks, tune in again on return, the wrong-"off" undo, the screensaver token, and the
return path / leftover-"off" fixes."""
import threading
import time

import pytest

KEEP, PAUSE, STOP, STOP_RETUNE = 0, 1, 2, 3


def woke_tv(env):
    return sum(1 for cmd in env.sub.popens if "--image-view-on" in cmd)


def tv_on_showing_kodi(env, **settings):
    mon = env.start(**settings)
    mon._tv_power = True
    mon._displayed_pa = "1.0.0.0"
    return mon


def tv_turns_off(env):
    """The TV stops answering: one pass makes the verdict (fast path), then stage 1 runs."""
    env.tv.power = "silent"
    env.step()
    assert env.mon._tv_power is False
    env.join_pause_timer()


def recheck(env, seconds=3):
    env.run(seconds)
    env.join_pause_timer()


def tv_back_on_kodi(env):
    env.tv_on_routing()
    env.join_pause_timer()


# ------------------------------------------------------------------ choices x kinds
def test_video_pause_then_resume_on_return(env):
    mon = tv_on_showing_kodi(env)
    env.play_video()
    tv_turns_off(env)
    assert env.kodi.infobools["Player.Paused"] is True and mon._we_paused is True
    recheck(env)
    assert env.kodi.stops == 0                      # pause choice: never stopped
    tv_back_on_kodi(env)
    assert env.kodi.infobools["Player.Paused"] is False
    assert "input returned to Kodi -> resume playback" in env.log_text()


def test_video_keep_playing_does_nothing(env):
    tv_on_showing_kodi(env, tv_off_video=KEEP)
    env.play_video()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.pauses == 0 and env.kodi.stops == 0
    assert env.kodi.ae_muted is True                # the mute still applies


def test_video_stop_pauses_first_then_stops_at_the_recheck(env):
    tv_on_showing_kodi(env, tv_off_video=STOP)
    env.play_video()
    tv_turns_off(env)
    assert env.kodi.infobools["Player.Paused"] is True and env.kodi.stops == 0
    recheck(env)
    assert env.kodi.stops == 1 and env.mon._retune_channel is None
    tv_back_on_kodi(env)
    assert env.kodi.opens == [] and env.kodi.infobools["Player.HasMedia"] is False


def test_live_stop_and_tune_in_again(env):
    mon = tv_on_showing_kodi(env)                   # default live choice: stop + tune in
    env.play_live(channel=12)
    tv_turns_off(env)
    assert env.kodi.infobools["Player.Paused"] is True
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 12
    assert "it tunes in again when the TV is back on Kodi" in env.log_text()
    tv_back_on_kodi(env)
    assert env.kodi.opens == [12] and mon._retune_channel is None
    assert "tuning in live TV channel 12 again" in env.log_text()


def test_live_pause_resumes_on_return(env):
    tv_on_showing_kodi(env, tv_off_livetv=PAUSE)
    env.play_live()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 0 and env.kodi.infobools["Player.Paused"] is True
    tv_back_on_kodi(env)
    assert env.kodi.infobools["Player.Paused"] is False and env.kodi.opens == []


def test_live_plain_stop_stays_stopped(env):
    tv_on_showing_kodi(env, tv_off_livetv=STOP)
    env.play_live()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 1
    tv_back_on_kodi(env)
    assert env.kodi.opens == []


def test_keep_playing_with_the_mute_off_never_checks_the_tv(env):
    tv_on_showing_kodi(env, tv_off_video=KEEP, mute_on_tv_off=False)
    env.play_video()
    env.run(30)
    assert env.tv.probes == []


def test_live_keep_playing_does_nothing(env):
    tv_on_showing_kodi(env, tv_off_livetv=KEEP)
    env.play_live()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.pauses == 0 and env.kodi.stops == 0


def test_music_is_never_paused_or_stopped(env):
    tv_on_showing_kodi(env, tv_off_video=STOP, tv_off_livetv=STOP)
    env.play_music()
    env.tv.power = "silent"
    env.run(13)
    env.join_pause_timer()
    assert env.kodi.pauses == 0 and env.kodi.stops == 0


# ------------------------------------------------------------------ paused + stop
def test_paused_live_is_stopped_and_tunes_in_on_return(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(paused=True, channel=4)          # you paused it
    env.tv.power = "silent"
    env.run(10)                                    # slow cadence finds the TV off
    assert mon._tv_power is False and mon._displayed_pa == "off"
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 4
    tv_back_on_kodi(env)
    assert env.kodi.opens == [4]


def test_paused_on_another_input_is_stopped_with_the_mute_setting_off(env):
    mon = env.start(mute_on_tv_off=False)
    mon._tv_power = True
    mon._displayed_pa = "1.0.0.0"
    mon._acted_pa = "1.0.0.0"
    env.play_live(channel=5)
    env.bus(4, 15, 0x82, 0x20, 0x00)               # console takes over: input-switch pause
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is True and mon._we_paused is True
    env.tv.power = "silent"
    env.run(10)                                    # stop_watch: the 10 s check, mute off
    assert mon._tv_power is False
    recheck(env)
    assert env.kodi.stops == 1 and mon._we_paused is False
    env.tv_on_routing()                            # back on, straight to Kodi
    env.join_pause_timer()
    assert env.kodi.opens == [5]


def test_paused_video_with_the_pause_choice_is_left_alone(env):
    tv_on_showing_kodi(env)
    env.play_video(paused=True)
    env.tv.power = "silent"
    env.run(10)
    recheck(env)
    assert env.kodi.pauses == 0 and env.kodi.stops == 0


# ------------------------------------------------------------------ can't pause
def test_live_that_cannot_pause_is_stopped_and_tunes_in(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=8, pausable=False)        # a direct web stream
    tv_turns_off(env)
    assert env.kodi.pauses == 0 and env.kodi.infobools["Player.Paused"] is False
    assert "can't be paused -> stopping it if the TV is still off" in env.log_text()
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 8
    tv_back_on_kodi(env)
    assert env.kodi.opens == [8]


def test_live_pause_choice_that_cannot_pause_is_stopped_and_tunes_in(env):
    mon = tv_on_showing_kodi(env, tv_off_livetv=PAUSE)
    env.play_live(channel=8, pausable=False)
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 8


def test_video_that_cannot_pause_is_stopped_without_tune_in(env):
    mon = tv_on_showing_kodi(env)
    env.play_video(pausable=False)
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel is None


def test_playback_gone_before_the_action_does_nothing(env):
    mon = tv_on_showing_kodi(env)
    env.play_live()
    env.tv.power = "silent"
    env.step()                                      # verdict: stage 1 scheduled
    env.stop_playback()                             # ... but the stream ended meanwhile
    env.join_pause_timer()
    recheck(env)
    assert env.kodi.pauses == 0 and env.kodi.stops == 0 and mon._retune_channel is None


# ------------------------------------------------------------------ wrong "off"
@pytest.mark.parametrize("mute,live", [(True, True), (False, True), (False, False)])
def test_wrong_off_is_undone_by_the_3s_recheck(env, mute, live):
    mon = tv_on_showing_kodi(env, mute_on_tv_off=mute)
    env.play_video(live=live)
    env.tv.script = ["silent", "silent"]            # two missed replies, then "on" again
    env.step()
    env.join_pause_timer()
    assert mon._tv_power is False and env.kodi.infobools["Player.Paused"] is True
    recheck(env)
    assert mon._tv_power is True and mon._displayed_pa == "1.0.0.0"
    assert env.kodi.infobools["Player.Paused"] is False and env.kodi.stops == 0
    assert "it never went off" in env.log_text()


def test_wrong_off_on_another_input_goes_back_to_that_input(env):
    mon = env.start(pause_on_input_switch=False)
    mon._tv_power = True
    mon._displayed_pa = "2.0.0.0"                   # Kodi plays on while you use the console
    env.play_video()
    env.tv.script = ["silent", "silent"]
    env.step()                                      # stop_watch: the slow check, due at once
    env.join_pause_timer()
    assert mon._displayed_pa == "off" and env.kodi.infobools["Player.Paused"] is True
    recheck(env)
    assert mon._displayed_pa == "2.0.0.0" and env.kodi.infobools["Player.Paused"] is True
    env.bus(0, 15, 0x80, 0x20, 0x00, 0x10, 0x00)    # later: TV routes back to Kodi
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is False


def test_no_undo_when_the_previous_input_was_unknown(env):
    mon = env.start()
    mon._tv_power = True                            # input never reported
    env.play_video()
    env.tv.script = ["silent", "silent"]
    env.step()                                      # the verdict (slow check, due at once)
    env.join_pause_timer()                          # stage 1: paused
    assert mon._displayed_pa == "off" and env.kodi.infobools["Player.Paused"] is True
    recheck(env)                                    # +3 s: the TV answers
    assert mon._tv_power is True and mon._displayed_pa == "off"
    assert env.kodi.infobools["Player.Paused"] is True


def test_on_at_the_10s_recheck_is_left_to_the_tv(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=3)
    env.tv.script = ["silent", "silent", "silent"]  # verdict + the +3 s re-check
    env.step()
    env.join_pause_timer()
    recheck(env)
    assert env.kodi.stops == 1                      # stopped at +3 s
    recheck(env, 7)                                 # +10 s: the TV answers
    assert mon._tv_power is True and mon._displayed_pa == "off" and env.kodi.opens == []
    tv_back_on_kodi(env)                            # its own routing decides
    assert env.kodi.opens == [3]


# ------------------------------------------------------------------ catch-up window
def test_next_programme_right_after_the_tv_went_off_is_caught(env):
    mon = env.start()
    env.step()                                      # TV on (idle)
    mon._displayed_pa = "1.0.0.0"
    env.tv.power = "silent"
    env.run(10)                                     # idle: TV off, nothing to act on
    assert mon._tv_power is False and mon._displayed_pa == "1.0.0.0"
    env.play_live(channel=21)                       # PseudoTV's next programme starts
    mon._on_playback_started()
    env.step(0.5)
    env.join_pause_timer()
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 21
    tv_back_on_kodi(env)
    assert env.kodi.opens == [21]


def test_video_started_later_with_the_tv_off_is_only_paused(env):
    mon = env.start()
    env.step()
    mon._displayed_pa = "1.0.0.0"
    env.tv.power = "silent"
    env.run(10)
    env.run(30)                                     # long after the TV went off
    env.play_live()
    mon._on_playback_started()
    env.step(0.5)
    env.join_pause_timer()
    recheck(env)
    recheck(env, 7)
    assert env.kodi.infobools["Player.Paused"] is True and env.kodi.stops == 0


# ------------------------------------------------------------------ return path
def test_no_tune_in_while_the_tv_shows_another_input(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)
    env.tv.power = "on"
    env.bus(0, 15, 0x80, 0x00, 0x00, 0x20, 0x00)    # TV comes on to the console
    env.join_pause_timer()
    assert env.kodi.opens == [] and mon._retune_channel == 6
    env.bus(0, 15, 0x80, 0x20, 0x00, 0x10, 0x00)    # later: to Kodi
    env.join_pause_timer()
    assert env.kodi.opens == [6]


def test_no_tune_in_after_other_playback_started(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)
    env.play_video()                                # you start something else
    env.player.onAVStarted()
    assert mon._retune_channel is None
    tv_back_on_kodi(env)
    assert env.kodi.opens == []


def test_tune_in_of_a_channel_that_is_gone_is_logged_once(env):
    tv_on_showing_kodi(env)
    env.kodi.channels = {1, 2}
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)
    tv_back_on_kodi(env)
    assert env.kodi.opens == [] and "tuning in channel 6 again failed" in env.log_text()
    env.mon._displayed_pa = "off"
    tv_back_on_kodi(env)
    assert env.log_text().count("tuning in channel 6 again failed") == 1


@pytest.mark.parametrize("kind", ["video", "live"])
def test_return_works_with_input_switch_pause_off(env, kind):
    tv_on_showing_kodi(env, pause_on_input_switch=False)
    if kind == "live":
        env.play_live(channel=2)
    else:
        env.play_video()
    tv_turns_off(env)
    recheck(env)
    tv_back_on_kodi(env)
    if kind == "live":
        assert env.kodi.opens == [2]
    else:
        assert env.kodi.infobools["Player.Paused"] is False


def test_changing_the_live_choice_forgets_the_channel(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)
    env.kodi.settings["tv_off_livetv"] = STOP
    mon.onSettingsChanged()
    tv_back_on_kodi(env)
    assert env.kodi.opens == []


# ------------------------------------------------------------------ leftover "off"
def test_tv_back_without_an_input_message_rearms_the_tv_off_action(env):
    mon = tv_on_showing_kodi(env, tv_off_video=STOP)
    env.play_video()
    tv_turns_off(env)
    recheck(env)                                    # stopped
    env.tv.power = "on"                             # back on, but says nothing about inputs
    env.run(30)                                     # the 30 s probe finds it on
    assert mon._tv_power is True
    env.run(10)
    assert mon._displayed_pa is None and mon._acted_pa is None
    assert "hasn't said which input it shows" in env.log_text()
    env.play_video()                                # watched again ...
    env.tv.power = "silent"                         # ... and the TV goes off again
    env.run(10)
    env.join_pause_timer()
    assert env.kodi.stops == 2                      # the second TV-off was acted on
    assert env.log_text().count("TV is off while Kodi plays a video -> stop") == 2


def test_tv_remote_key_puts_kodis_input_back(env):
    mon = tv_on_showing_kodi(env)
    env.play_video()
    tv_turns_off(env)
    env.tv.power = "on"
    env.bus(0, 4, 0x44, 0x01)                       # key "up": only sent to the shown input
    env.join_pause_timer()
    assert mon._displayed_pa == "1.0.0.0"
    assert env.kodi.infobools["Player.Paused"] is False


# ------------------------------------------------------------------ _we_paused
def test_our_old_pause_is_not_resumed_for_your_new_video(env):
    mon = tv_on_showing_kodi(env, tv_off_livetv=STOP)
    mon._acted_pa = "1.0.0.0"
    env.play_live()
    env.bus(4, 15, 0x82, 0x20, 0x00)                # console: input-switch pause
    env.join_pause_timer()
    env.tv.power = "silent"
    env.run(10)
    recheck(env)
    assert env.kodi.stops == 1 and mon._we_paused is False
    env.play_video()                                # you start and pause a video
    env.player.onAVStarted()
    env.kodi.infobools["Player.Paused"] = True
    tv_back_on_kodi(env)
    assert env.kodi.infobools["Player.Paused"] is True


# ------------------------------------------------------------------ screensaver token
def night_path(env, **settings):
    """Paused live TV -> screensaver -> our standby -> TV off -> stop under the screensaver."""
    mon = tv_on_showing_kodi(env, standby_probe_active_source=False, **settings)
    env.play_live(paused=True, channel=9)
    env.screensaver(True)
    mon._evaluate_and_fire_standby()               # the countdown ran out: our standby
    env.tv.power = "silent"
    env.run(5)                                     # standby confirm probe -> off
    assert mon._tv_power is False
    recheck(env)                                   # +3 s: stop, which closes the screensaver
    return mon


@pytest.mark.parametrize("keep_music", [True, False])
def test_night_path_leaves_the_tv_off(env, keep_music):
    night_path(env, mute_keep_music=keep_music)
    assert env.kodi.stops == 1
    assert env.kodi.infobools["System.ScreenSaverActive"] is False
    env.run(20)                                    # past any deferred wake
    assert woke_tv(env) == 0
    assert "screensaver closed by our own stop" in env.log_text()


def test_late_screensaver_close_within_30s_is_still_ours(env, monkeypatch):
    mon = tv_on_showing_kodi(env, standby_probe_active_source=False)
    env.play_live(paused=True, channel=9)
    env.screensaver(True)
    held = []

    def close_now_tell_later():                    # Kodi's callback queue is slow today
        if env.kodi.infobools.get("System.ScreenSaverActive"):
            env.kodi.infobools["System.ScreenSaverActive"] = False
            held.append("onScreensaverDeactivated")

    monkeypatch.setattr(env.kodi, "_wake_screensaver", close_now_tell_later)
    mon._evaluate_and_fire_standby()
    env.tv.power = "silent"
    env.run(5)
    recheck(env)
    assert env.kodi.stops == 1 and held
    env.clock.advance(12)
    mon.onScreensaverDeactivated()                 # 12 s after our stop
    env.run(20)
    assert woke_tv(env) == 0


def test_token_is_one_shot_and_cleared_by_the_next_screensaver(env):
    mon = night_path(env)
    assert mon._own_stop_token is None             # used up by the close
    with mon._state_lock:
        mon._own_stop_token = env.clock.monotonic() + 30
    env.screensaver(True)                          # Kodi idles into the screensaver again
    assert mon._own_stop_token is None
    env.screensaver(False)                         # you come back
    env.run(2)
    assert woke_tv(env) == 1


def test_stop_without_a_screensaver_arms_no_token(env):
    mon = tv_on_showing_kodi(env)
    env.play_live()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 1 and mon._own_stop_token is None


def test_your_own_dismissal_still_wakes_the_tv(env):
    mon = tv_on_showing_kodi(env, mute_keep_music=False)
    mon._tv_power = False
    env.kodi.infobools["System.ScreenSaverActive"] = True
    env.screensaver(False)
    assert woke_tv(env) == 1


# ------------------------------------------------------------------ blocked
def test_gaming_mode_blocks_every_action(env):
    env.kodi.window_props["service.cec.power.gaming"] = "1"
    env.kodi.settings["gaming_mode"] = True
    tv_on_showing_kodi(env)
    env.play_live()
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.pauses == 0 and env.kodi.stops == 0


def test_quitting_blocks_the_stop(env):
    mon = tv_on_showing_kodi(env)
    env.play_live()
    tv_turns_off(env)
    mon.onNotification("xbmc", "System.OnQuit", "{}")
    recheck(env)
    assert env.kodi.stops == 0


def test_stopping_blocks_the_tune_in(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)
    mon._stopping = True
    with mon._pause_lock:
        mon._retune_channel = 6
    mon._maybe_resume()
    assert env.kodi.opens == []


def test_new_playback_forgets_our_pause(env):
    mon = tv_on_showing_kodi(env)
    mon._acted_pa = "1.0.0.0"
    env.play_video()
    env.bus(4, 15, 0x82, 0x20, 0x00)                # console: input-switch pause
    env.join_pause_timer()
    assert mon._we_paused is True
    env.play_video()                                # you start another video from your phone
    env.player.onAVStarted()
    env.kodi.infobools["Player.Paused"] = True      # ... and pause it
    env.bus(0, 15, 0x80, 0x20, 0x00, 0x10, 0x00)    # TV back to Kodi
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is True


def test_no_tune_in_over_something_that_plays(env):
    mon = tv_on_showing_kodi(env)
    with mon._pause_lock:
        mon._retune_channel = 6
    env.play_music()
    mon._maybe_resume()
    assert env.kodi.opens == [] and "something else plays" in env.log_text()


# ------------------------------------------------------------------ review fixes (0.9.0)
def routing_during_the_probe(env):
    def outcome():
        env.tv_on_routing()        # the TV boots: it routes to Kodi but doesn't answer yet
        return "silent"
    return outcome


@pytest.mark.parametrize("kind", ["live", "video-stop"])
def test_tv_back_during_the_recheck_probe_is_not_stopped(env, kind):
    mon = tv_on_showing_kodi(env, tv_off_video=STOP)
    if kind == "live":
        env.play_live(channel=12)
    else:
        env.play_video()
    env.tv.script = ["silent", "silent", routing_during_the_probe(env)]
    env.step()                                      # the verdict: paused
    env.join_pause_timer()
    recheck(env)                                    # +3 s: the TV routes during the probe
    assert env.kodi.stops == 0
    assert mon._tv_power is True and mon._displayed_pa == "1.0.0.0"
    assert env.kodi.infobools["Player.Paused"] is False        # resumed
    assert "leaving playback alone" in env.log_text()


def test_own_wake_during_the_window_stops_nothing(env):
    mon = tv_on_showing_kodi(env, standby_probe_active_source=False)
    env.play_live(paused=True, channel=9)
    env.screensaver(True)
    mon._evaluate_and_fire_standby()
    env.tv.power = "silent"
    env.step()                                      # the verdict
    assert mon._tv_power is False
    env.screensaver(False)                          # you come back: our wake, the TV boots
    recheck(env)                                    # +3 s: still silent
    assert env.kodi.stops == 0
    assert "the TV is waking up" in env.log_text()


def test_console_input_after_the_tv_went_off_stops_nothing(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=5)
    tv_turns_off(env)                               # paused, input "off"
    env.clock.advance(1)
    env.bus(4, 15, 0x82, 0x20, 0x00)                # the console claims the TV (One Touch Play)
    env.join_pause_timer()
    recheck(env)
    assert env.kodi.stops == 0 and mon._displayed_pa == "2.0.0.0"
    assert "an input was reported after the TV went off" in env.log_text()


def test_no_tune_in_while_something_is_opening(env):
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=6)
    tv_turns_off(env)
    recheck(env)                                    # stopped, channel 6 remembered
    env.kodi.infobools["Window.IsActive(busydialog)"] = True   # you asked for something
    tv_back_on_kodi(env)
    assert env.kodi.opens == [] and mon._retune_channel is None
    assert "something else plays or is starting" in env.log_text()


def test_a_stream_that_ended_before_the_stop_leaves_nothing_behind(env, monkeypatch):
    mon = tv_on_showing_kodi(env, tv_off_livetv=PAUSE)
    env.play_live(channel=9, pausable=False)
    tv_turns_off(env)                               # can't pause: left for stage 2

    def ended_meanwhile(item):
        env.stop_playback()                         # the programme ends right now
        return False

    monkeypatch.setattr(mon, "_pause_player", ended_meanwhile)
    recheck(env)
    assert env.kodi.stop_calls == 0 and mon._retune_channel is None
    assert mon._own_stop_token is None


# ------------------------------------------------------------------ audit fixes (0.9.0)
def test_late_power_report_before_the_pause_means_no_pause(env):
    mon = tv_on_showing_kodi(env)
    env.play_live()
    env.tv.power = "silent"
    env.step()                                      # the verdict: stage 1 scheduled
    assert mon._tv_power is False
    env.tv.power = "on"
    env.bus(0, 4, 0x90, 0x00)                       # the TV's late answer to a probe
    env.step(0.1)                                   # the next watchdog pass
    env.join_pause_timer()
    assert env.kodi.pauses == 0 and env.kodi.infobools["Player.Paused"] is False
    assert mon._displayed_pa == "1.0.0.0" and "it never went off" in env.log_text()


def test_late_power_report_after_the_pause_resumes(env):
    mon = tv_on_showing_kodi(env)
    env.play_video()
    tv_turns_off(env)                               # paused
    assert env.kodi.infobools["Player.Paused"] is True
    env.tv.power = "on"
    env.bus(0, 4, 0x90, 0x00)                       # late answer, 1 s before the re-check
    env.step(0.1)
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is False
    assert mon._displayed_pa == "1.0.0.0" and "it never went off" in env.log_text()


def test_check_asked_by_another_tv_message_undoes_the_wrong_off(env):
    tv_on_showing_kodi(env)
    env.play_video()
    tv_turns_off(env)                               # paused
    env.tv.power = "on"
    env.bus(0, 15, 0x85)                            # <Request Active Source> from the TV
    env.step(0.5)                                   # the check it asked for finds the TV on
    env.step(0.5)                                   # ... and the next pass undoes the "off"
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is False and env.kodi.stops == 0
    assert "it never went off" in env.log_text()


def test_tv_on_after_the_3s_recheck_is_left_to_the_tv(env):
    mon = tv_on_showing_kodi(env)
    env.play_video()
    tv_turns_off(env)
    recheck(env)                                    # +3 s: still off (pause stays)
    env.tv.power = "on"
    env.bus(0, 4, 0x90, 0x00)                       # on again later: not a wrong "off"
    env.step(0.1)
    env.join_pause_timer()
    assert env.kodi.infobools["Player.Paused"] is True and mon._displayed_pa == "off"


def test_stage1_never_pauses_once_the_tv_is_known_on(env):
    mon = tv_on_showing_kodi(env)
    env.play_live()
    env.tv.power = "silent"
    env.step()                                      # the verdict: stage 1 scheduled (0.4 s)
    mon._stop_pause_timer()                         # hold it back ...
    env.bus(0, 4, 0x90, 0x00)                       # ... while the TV's late answer arrives
    assert mon._tv_power is True
    mon._pause_eval()                               # stage 1 runs before the next watchdog pass
    assert env.kodi.pauses == 0 and env.kodi.infobools["Player.Paused"] is False


def test_a_return_never_overtakes_a_pause_in_progress(env, monkeypatch):
    mon = tv_on_showing_kodi(env, input_switch_debounce_ms=0)
    env.play_video()
    real = env.kodi.jsonrpc
    injected = []

    def late_answer_during_the_pause(request):
        # The TV's late answer and one watchdog pass happen while Kodi is still pausing.
        if '"Player.PlayPause"' in request and '"play": false' in request and not injected:
            injected.append(threading.current_thread())       # stage 1's timer thread
            env.bus(0, 4, 0x90, 0x00)
            env.step(0.1)                           # undo -> "back to Kodi" evaluation starts
            # Give that evaluation every chance to overtake the pause (bounded: with the
            # one-at-a-time rule it waits for this pause and the join times out).
            mon._pause_timer.join(0.5)
        return real(request)

    monkeypatch.setattr(env.kodi, "jsonrpc", late_answer_during_the_pause)
    env.tv.power = "silent"
    env.step()                                      # the verdict: stage 1 starts at once
    deadline = time.monotonic() + 3
    while not injected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert injected
    injected[0].join(3)                             # stage 1 (the pause) has finished ...
    env.join_pause_timer()                          # ... and so has the return evaluation
    assert mon._tv_power is True and mon._displayed_pa == "1.0.0.0"
    assert env.kodi.infobools["Player.Paused"] is False      # paused, then resumed


# ------------------------------------------- 0.9.4: a tune-in that doesn't start is logged
NOT_STARTED = "tune-in of live TV channel 12 didn't start within 15 s"


def tuned_in_again(env, starts=True):
    """Live channel 12 stopped at a TV-off, then tuned in again when the TV is back. With
    starts=False, Kodi accepts Player.Open but nothing plays (a failing stream add-on)."""
    mon = tv_on_showing_kodi(env)
    env.play_live(channel=12)
    tv_turns_off(env)
    recheck(env)
    assert env.kodi.stops == 1 and mon._retune_channel == 12
    env.kodi.open_starts = starts
    tv_back_on_kodi(env)
    assert env.kodi.opens == [12]
    return mon


def test_a_tune_in_that_plays_logs_nothing_more(env):
    tuned_in_again(env)
    env.run(20)
    assert NOT_STARTED not in env.log_text()


def test_a_tune_in_that_never_starts_is_logged_once_after_15_s(env):
    mon = tuned_in_again(env, starts=False)
    env.run(10)
    assert NOT_STARTED not in env.log_text()
    env.run(10)
    assert env.log_text().count(NOT_STARTED) == 1
    env.run(30)
    assert env.log_text().count(NOT_STARTED) == 1
    assert mon._retune_check is None
    assert env.kodi.opens == [12]                  # logged only: no second tune-in


def test_live_tv_playing_without_the_callback_counts_as_started(env):
    tuned_in_again(env, starts=False)
    env.play_live(channel=12)                       # plays, but onAVStarted got lost
    env.run(20)
    assert NOT_STARTED not in env.log_text()


def test_other_playback_starting_first_cancels_the_check(env):
    tuned_in_again(env, starts=False)
    env.play_video()
    env.kodi.player_events.append("onAVStarted")    # you started something else
    env.run(5)
    env.stop_playback()
    env.run(20)
    assert NOT_STARTED not in env.log_text()


def test_no_tune_in_warning_once_kodi_stops_the_add_on(env):
    tuned_in_again(env, starts=False)
    env.kodi.abort.set()
    env.run(20)
    assert NOT_STARTED not in env.log_text()
