"""Sequences found by the adversarial review of the first 0.8.0 draft (one test per fix)."""
import threading
import time


def tv_on(env, **settings):
    mon = env.start(**settings)
    env.step()
    assert mon._tv_power is True
    return mon


def tv_goes_off(env, **settings):
    mon = tv_on(env, **settings)
    env.tv.power = "silent"
    env.run(10)
    assert mon._tv_power is False
    return mon


def woke_tv(env):
    return sum(1 for cmd in env.sub.popens if "--image-view-on" in cmd)


# ------------------------------------------------ your unmute wins, also of your own mute
def test_unmuting_your_own_mute_while_off_is_not_undone(env):
    mon = tv_on(env)
    env.kodi.user_toggle_mute()          # user mutes with the TV on (a phone call)
    env.deliver()
    env.tv.power = "silent"
    env.run(10)
    assert mon._mute_owned is False and env.kodi.ae_muted is True
    builtins = env.mute_builtins()
    env.kodi.user_toggle_mute()          # ... and unmutes with the TV still off
    env.step(0.1)
    env.run(60)
    assert env.mute_builtins() == builtins and env.kodi.ae_muted is False
    env.tv_on_routing()                  # next TV-off period: muted again
    env.step(0.1)
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is True and mon._mute_owned is True


def test_a_json_rpc_unmute_from_an_app_counts_too(env):
    mon = tv_goes_off(env)
    import json
    env.kodi.jsonrpc(json.dumps({"method": "Application.SetMute", "params": {"mute": False}}))
    env.step(0.1)
    env.run(30)
    assert env.kodi.ae_muted is False and mon._mute_owned is False


# ------------------------------------------------ marker: held / released / override
def test_marker_says_held_then_released(env):
    tv_goes_off(env)
    assert env.marker() == "held\n"
    env.tv_on_routing()
    env.step(0.1)
    assert env.marker() == "released\n"


def test_your_unmute_as_the_tv_comes_on_releases_the_marker(env):
    mon = tv_goes_off(env)
    env.tv_on_routing()                   # TV on ...
    env.kodi.user_toggle_mute()           # ... and you unmute before the add-on reacts
    env.step(0.1)
    assert mon._mute_owned is False
    assert env.marker() == "released\n"   # a later restart must not adopt a mute as ours


def test_add_on_restart_does_not_adopt_your_mute(env):
    mon = tv_goes_off(env)
    env.tv_on_routing()
    env.step(0.1)                         # add-on mute given back: marker "released"
    env.kodi.user_toggle_mute()           # now YOUR mute
    env.deliver()
    env.tv.power = "silent"
    env.run(12)
    mon.shutdown()                        # add-on updated / disabled+enabled, Kodi runs on
    mon2 = env.start()
    env.run(5)
    assert mon2._mute_owned is False
    env.tv_on_routing()
    env.run(3)
    assert env.kodi.ae_muted is True      # still your mute


def test_override_survives_a_kodi_restart_while_the_tv_stays_off(env):
    mon = tv_goes_off(env)
    env.kodi.user_toggle_mute()           # you unmute with the TV off
    env.step(0.1)
    assert env.marker() == "released\noverride\n"
    mon.onNotification("xbmc", "System.OnQuit", "{}")
    mon.shutdown()                        # Kodi saved "unmuted" (your choice) and restarts
    env.kodi.restart()
    mon2 = env.start()
    env.run(6)
    assert mon2._tv_power is False
    assert env.kodi.ae_muted is False     # your choice still holds
    env.tv_on_routing()
    env.step(0.1)
    assert env.marker() == "released\n"   # the override ended with the TV-on


def test_unreadable_marker_never_adopts_a_mute(env):
    env.kodi.profile_dir.mkdir(parents=True, exist_ok=True)
    env.marker_path().write_bytes(b"\xff\xfe\x00garbage")
    env.kodi.m_muted = env.kodi.ae_muted = True
    env.tv.power = "silent"
    mon = env.start()
    env.run(5)
    assert mon._mute_owned is False and env.kodi.ae_muted is True


# ------------------------------------------------ screensaver closed while something opens
def opening(env, busy=False, media=True):
    env.kodi.infobools.update({"Player.HasMedia": media, "Player.HasVideo": False,
                               "Player.HasAudio": False, "Player.Paused": False,
                               "Window.IsActive(busydialog)": busy})


def test_radio_plugin_opening_then_music_keeps_the_tv_off(env):
    mon = tv_goes_off(env)
    opening(env, busy=True, media=False)  # plugin resolving behind the busy dialog
    mon.onScreensaverDeactivated()
    env.run(2)
    assert woke_tv(env) == 0
    env.kodi.infobools["Window.IsActive(busydialog)"] = False
    env.play_music()                      # VideoPlayer radio stream opened
    env.step()
    assert woke_tv(env) == 0
    assert "it is music -> leaving the TV off" in env.log_text()
    assert mon._wake_pending_since is None


def test_something_opening_that_turns_out_video_wakes_the_tv(env):
    mon = tv_goes_off(env)
    opening(env)
    mon.onScreensaverDeactivated()
    env.step()
    assert woke_tv(env) == 0
    env.play_video()
    env.step()
    assert woke_tv(env) == 1
    assert "screensaver dismissed (video started) -> TV wake" in env.log_text()


def test_nothing_starting_wakes_the_tv_after_a_while(env):
    mon = tv_goes_off(env)
    opening(env, busy=True, media=False)
    mon.onScreensaverDeactivated()
    env.run(14)
    assert woke_tv(env) == 0
    env.run(1)
    assert woke_tv(env) == 1


def test_cancelled_opening_wakes_the_tv(env):
    mon = tv_goes_off(env)
    opening(env, busy=True, media=False)
    mon.onScreensaverDeactivated()
    env.step()
    env.kodi.infobools["Window.IsActive(busydialog)"] = False   # cancelled / failed
    env.run(3)
    assert woke_tv(env) == 1


def test_tv_switched_on_meanwhile_is_not_pulled_to_kodi_when_nothing_starts(env):
    mon = tv_goes_off(env)
    opening(env, busy=True, media=False)
    mon.onScreensaverDeactivated()
    env.step()
    env.bus(0, 15, 0x82, 0x00, 0x00)      # you switch the TV on (to its own apps)
    env.kodi.infobools["Window.IsActive(busydialog)"] = False
    env.run(15)
    assert woke_tv(env) == 0 and mon._wake_pending_since is None


def test_key_press_with_nothing_playing_wakes_after_a_second(env):
    mon = tv_goes_off(env)
    env.stop_playback()
    mon.onScreensaverDeactivated()
    assert woke_tv(env) == 0
    env.step(0.1)
    assert woke_tv(env) == 0                 # still looking for music
    env.step(1.0)
    assert woke_tv(env) == 1
    assert "screensaver dismissed (nothing is playing) -> TV wake" in env.log_text()


# ------------------------------------------------ second review: two-message starts, quit
def test_airplay_stop_then_play_keeps_the_tv_off(env):
    mon = tv_goes_off(env)
    env.stop_playback()                      # STOP closed the screensaver; PLAY comes next
    mon.onScreensaverDeactivated()
    env.step(0.1)
    env.play_music()                         # PAPlayer from the PLAY message
    env.step(1.0)
    assert woke_tv(env) == 0
    assert "it is music -> leaving the TV off" in env.log_text()


def test_music_found_between_the_checks_keeps_the_tv_off(env, monkeypatch):
    mon = tv_goes_off(env)
    env.stop_playback()
    mon.onScreensaverDeactivated()
    original = mon._playback_opening

    def music_appears():                     # a plugin finishes between two reads
        env.play_music()
        return original()

    monkeypatch.setattr(mon, "_playback_opening", music_appears)
    env.kodi.infobools["Player.HasMedia"] = False
    env.clock.advance(1.0)
    with mon._bus_lock:
        since = mon._wake_pending_since
    mon._settle_pending_wake(env.clock.monotonic() - since, False, False, False, False)
    assert woke_tv(env) == 0


def test_kodi_quitting_with_the_screensaver_up_does_not_turn_the_tv_on(env):
    mon = tv_goes_off(env)
    mon.onNotification("xbmc", "System.OnQuit", '{"exitcode":0}')
    mon.onScreensaverDeactivated()           # Kodi closes the screensaver while quitting
    env.run(20)
    assert woke_tv(env) == 0


def test_kodi_quitting_during_a_video_does_not_turn_the_tv_on(env):
    mon = tv_goes_off(env)
    env.play_video(paused=True)
    mon.onNotification("xbmc", "System.OnQuit", '{"exitcode":0}')
    mon.onScreensaverDeactivated()           # immediate-wake path (video): still no wake
    assert woke_tv(env) == 0


# ------------------------------------------------ second review: re-mute ends the override
def test_remute_after_your_unmute_survives_a_kodi_restart(env):
    mon = tv_goes_off(env)
    env.kodi.user_toggle_mute()              # you unmute ...
    env.step(0.1)
    env.kodi.user_toggle_mute()              # ... and mute again, TV still off
    env.step(0.1)
    assert env.marker() == "released\n"      # the override no longer stands
    mon.onNotification("xbmc", "System.OnQuit", "{}")
    mon.shutdown()
    env.kodi.restart_with_saved_mute()       # Kodi saved your mute, starts audible inside-muted
    env.start()
    env.run(126)
    assert env.kodi.ae_muted is True


# ------------------------------------------------ second review: track changes in VideoPlayer
def test_next_music_item_opening_keeps_the_sound(env):
    mon = tv_goes_off(env)
    env.play_music()
    mon._on_playback_started()
    env.run(5)
    assert env.kodi.ae_muted is False
    builtins = env.mute_builtins()
    mon._kick_watch()                        # onPlayBackEnded: the next item opens
    env.kodi.infobools.update({"Player.HasMedia": True, "Player.HasAudio": False,
                               "Player.HasVideo": False})
    env.run(2)
    env.play_music()
    mon._on_playback_started()
    env.step(0.1)
    assert env.mute_builtins() == builtins and env.kodi.ae_muted is False


# ------------------------------------------------ second review: unconfirmed toggles
def failing_reads_after_next_toggle(env, monkeypatch, count=1):
    real = env.kodi.jsonrpc
    state = {"armed": False, "left": count}
    real_builtin = env.kodi.builtin

    def builtin(command, wait=False):
        real_builtin(command, wait)
        state["armed"] = True

    def jsonrpc(request):
        if state["armed"] and state["left"] and "GetProperties" in request:
            state["left"] -= 1
            raise RuntimeError("read failed")
        return real(request)

    monkeypatch.setattr(env.kodi, "builtin", builtin)
    monkeypatch.setattr(env.kodi, "jsonrpc", jsonrpc)
    env.svc.xbmc.executebuiltin = builtin


def test_unconfirmed_mute_is_owned_and_confirmed_on_the_next_pass(env, monkeypatch):
    mon = tv_on(env)
    failing_reads_after_next_toggle(env, monkeypatch)
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    env.run(2)
    assert mon._seen_muted is True and mon._mute_owned is True
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is False      # still recognised as the add-on's own mute


def test_unconfirmed_mute_that_did_not_take_is_retried(env, monkeypatch):
    mon = tv_on(env)
    failing_reads_after_next_toggle(env, monkeypatch)
    env.kodi.messenger_running = False       # the toggle is lost AND its read-back fails
    env.tv.power = "silent"
    env.run(10)
    assert env.kodi.ae_muted is False and mon._mute_owned is True   # tentative
    env.kodi.messenger_running = True
    env.run(50)                              # given up after 30 s; the failed read retries later
    assert env.kodi.ae_muted is True and mon._mute_owned is True


def test_unconfirmed_unmute_is_not_taken_for_your_override(env, monkeypatch):
    mon = tv_goes_off(env)
    failing_reads_after_next_toggle(env, monkeypatch)
    env.play_music()
    mon._on_playback_started()
    env.step(0.1)                            # unmute for music, read-back fails
    env.run(3)
    assert env.kodi.ae_muted is False and mon._mute_owned is False
    assert mon._mute_override_epoch is None
    env.stop_playback()
    mon._kick_watch()
    env.run(12)
    assert env.kodi.ae_muted is True         # music over, TV still off: muted again


def test_startup_log_names_whose_mute_it_was(env):
    env.write_marker("released\n")
    env.kodi.restart_with_saved_mute()
    env.start()
    env.run(5)
    assert "cleared any mute Kodi saved from the last session" in env.log_text()


def test_without_disable_screensaver_for_audio_music_does_not_keep_the_tv_off(env):
    mon = tv_goes_off(env)
    env.kodi.kodi_settings["screensaver.disableforaudio"] = False
    env.play_music()                      # screensaver can run during music: a key closed it
    mon.onScreensaverDeactivated()
    assert woke_tv(env) == 1


# ------------------------------------------------ held key: boost off the follower thread
def test_held_wake_key_with_kodi_muted_boosts_off_the_follower(env):
    mon = tv_on(env)
    env.kodi.user_toggle_mute()
    env.deliver()
    for _ in range(8):                    # held red key: press/release pairs ~0.18 s apart
        env.bus(0, 4, 0x44, 0x72)
        env.bus(0, 4, 0x45)
        env.clock.advance(0.18)
    deadline = time.monotonic() + 3        # real time: the boost runs on its own threads
    while "speaker wake (held red key)" not in env.log_text() and time.monotonic() < deadline:
        time.sleep(0.01)
    while mon._wake_thread is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ("Application.SetVolume", {"volume": 100}) in env.kodi.jsonrpc_calls
    assert env.kodi.ae_muted is True      # your mute restored after the boost


# ------------------------------------------------ shutdown with a probe in flight
def test_a_probe_finishing_after_shutdown_neither_mutes_nor_pauses(env):
    mon = tv_on(env)
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    gate = threading.Event()
    entered = threading.Event()

    def slow_silent():
        entered.set()
        gate.wait(5)
        return "silent"

    env.tv.script = [slow_silent, "silent"]
    env.svc._SHUTDOWN_BUDGET_S = 0.2
    env.clock.advance(2)                  # the next pass is due to probe
    thread = threading.Thread(target=mon._power_watch_loop, daemon=True)
    mon._power_watch_thread = thread
    mon._watch_kick.set()
    thread.start()
    assert entered.wait(3)
    mon.shutdown()
    assert thread.is_alive()              # the stuck probe outlived the join
    gate.set()
    thread.join(3)
    assert not thread.is_alive()
    assert env.kodi.ae_muted is False and mon._mute_owned is False
    assert mon._pause_timer is None and env.kodi.pauses == 0


# ------------------------------------------------ startup check waits for a boost
def test_startup_check_waits_while_a_boost_runs(env):
    env.write_marker("held\n")
    env.kodi.restart_with_saved_mute()
    env.tv.power = "silent"
    mon = env.start()
    with mon._wake_lock:
        mon._wake_prior = (53, False)
        mon._wake_thread = object()
    env.run(5)
    assert mon._mute_startup_pending is True and env.mute_builtins() == 0
    with mon._wake_lock:
        mon._finish_speaker_wake()
    env.step(0.1)
    assert mon._mute_startup_pending is False and env.kodi.ae_muted is True


# ------------------------------------------------ music starts: unmute before any probe
def test_music_start_unmutes_without_waiting_for_a_probe(env):
    mon = tv_goes_off(env)
    count = len(env.tv.probes)
    env.play_music()
    mon._on_playback_started()
    env.step(0.1)
    assert env.kodi.ae_muted is False
    assert len(env.tv.probes) == count


# ------------------------------------------------ video right after music: muted at once
def test_video_right_after_music_is_muted_at_once(env):
    mon = tv_goes_off(env, tv_off_video=0, tv_off_livetv=0)
    env.play_music()
    mon._on_playback_started()
    env.run(3)
    assert env.kodi.ae_muted is False
    env.play_video()
    mon._on_playback_started()
    env.step(0.1)
    assert env.kodi.ae_muted is True


# ------------------------------------------------ One-Touch-Play after own standby, mute off
def test_resume_after_own_standby_wakes_the_tv_with_mute_off(env):
    mon = env.start(mute_on_tv_off=False, standby_probe_active_source=False)
    mon._tv_power = True
    mon._displayed_pa = "1.0.0.0"
    env.play_video(paused=True)
    env.kodi.infobools["System.ScreenSaverActive"] = True
    mon._evaluate_and_fire_standby()
    env.tv.power = "silent"
    env.run(6)
    assert mon._tv_power is False
    mon._on_playback_resumed()
    assert woke_tv(env) == 1


# ------------------------------------------------ delayed requests are not merged away
def test_a_delayed_request_survives_an_earlier_one(env):
    mon = tv_on(env)
    env.bus(0, 4, 0x90, 0x03)             # TV says "going to standby": check in 3 s
    mon._request_probe()                  # and something asks right now
    env.tv.script = ["on"]
    env.tv.power = "silent"
    env.step(0.1)
    count = len(env.tv.probes)
    env.run(3.5, step=0.5)
    assert len(env.tv.probes) > count


# ------------------------------------------------ no duplicate wake during our own wake
def test_our_own_resume_while_the_tv_boots_sends_no_second_wake(env):
    mon = tv_on(env)
    mon._displayed_pa = "1.0.0.0"
    env.play_video()
    env.tv.power = "silent"
    env.step()                            # TV-off pause
    mon._pause_timer.join(2)
    assert env.kodi.pauses == 1
    mon.onScreensaverDeactivated()        # wake #1 + self-claim -> our resume
    mon._pause_timer.join(2)
    env.deliver()                         # Kodi fires onPlayBackResumed for that resume
    assert woke_tv(env) == 1


# ------------------------------------------------ failures are retried
def test_failed_unmute_is_retried(env):
    mon = tv_goes_off(env)
    env.kodi.messenger_running = False    # the TV-on unmute is lost once
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is True and mon._mute_owned is True
    env.kodi.messenger_running = True
    env.run(40)                           # the lost toggle is given up after 30 s, then retried
    assert env.kodi.ae_muted is False and mon._mute_owned is False


def test_failed_state_read_is_retried(env, monkeypatch):
    tv_goes_off(env)
    real = env.kodi.jsonrpc
    calls = {"n": 0}

    def flaky(request):
        if "GetProperties" in request and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("transient")
        return real(request)

    monkeypatch.setattr(env.kodi, "jsonrpc", flaky)
    env.tv_on_routing()
    env.step(0.1)
    assert env.kodi.ae_muted is True
    env.run(11)
    assert env.kodi.ae_muted is False


# ------------------------------------------------ no mute changes once Kodi quits
def test_no_mute_builtin_after_kodi_started_quitting(env):
    mon = tv_goes_off(env)
    mon.onNotification("xbmc", "System.OnQuit", "{}")
    builtins = env.mute_builtins()
    with mon._wake_lock:
        assert mon._set_mute(False) is False
    assert env.mute_builtins() == builtins
